#include "FSAppBridge.h"
#ifdef FSR_NATIVE_ENGINE
#include <errno.h>
#include <limits.h>
#include <math.h>
#include <stdio.h>
#include <string.h>
#include <libavcodec/avcodec.h>
#include <libavformat/avformat.h>
#include <libavutil/cpu.h>
#include <libavutil/intreadwrite.h>
#include <libavutil/mastering_display_metadata.h>
#include <libavutil/opt.h>
#include <libavutil/pixdesc.h>
#ifdef __APPLE__
#include <TargetConditionals.h>
#endif

/* Local MOV/MP4, including MP4 staged by fs_extract. Encode just the video.
 * The original container and every unedited track stay in the Swift remuxer. */
typedef struct {
    AVFormatContext *source, *output;
    AVCodecContext *decoder, *encoder;
    AVFrame *frame;
    AVPacket *packet;
    AVStream *input, *track;
    FSEngineProgress report;
    void *context;
    int bit_rate, submitted, written, hevc, profile;
    int64_t first_pts, last_pts;
    double movie_fps, movie_seconds;
    uint8_t *hdr;
    const char *step;
} Engine;

#define CALL(op) do { int rc = (op); if (rc < 0) return rc; } while (0)
#define CHECK(cond) do { if (!(cond)) return AVERROR_INVALIDDATA; } while (0)

static int cancelled(Engine *s) {
    return s->report && s->report(s->context, s->written, s->last_pts * av_q2d(s->input->time_base));
}

// MP4 can carry HDR10 only in frame SEI, with no matching entry in hvcC.
// Preserve exact ST 2086/CLL fields in addition to the container-level tags.
static int hdr_number(uint8_t *dst, AVRational value, int scale, int wide) {
    CHECK(value.num >= 0 && value.den > 0);
    int64_t n = (int64_t)value.num * scale;
    CHECK(n % value.den == 0);
    n /= value.den;
    CHECK(n <= (wide ? UINT32_MAX : UINT16_MAX));
    if (wide) AV_WB32(dst, n);
    else AV_WB16(dst, n);
    return 0;
}

static int frame_hdr(Engine *s, const AVFrame *f) {
    s->step = "检查动态 HDR 或杜比视界附加层（暂不支持重编码）";
    CHECK(!av_frame_get_side_data(f, AV_FRAME_DATA_DYNAMIC_HDR_PLUS) &&
          !av_frame_get_side_data(f, AV_FRAME_DATA_DYNAMIC_HDR_VIVID) &&
          !av_frame_get_side_data(f, AV_FRAME_DATA_DOVI_RPU_BUFFER) &&
          !av_frame_get_side_data(f, AV_FRAME_DATA_DOVI_METADATA));
    s->step = "核对 HDR10 静态元数据";
    AVFrameSideData *master = av_frame_get_side_data(f, AV_FRAME_DATA_MASTERING_DISPLAY_METADATA);
    AVFrameSideData *light = av_frame_get_side_data(f, AV_FRAME_DATA_CONTENT_LIGHT_LEVEL);
    if (master) {
        CHECK(s->hevc && master->size >= sizeof(AVMasteringDisplayMetadata));
        const AVMasteringDisplayMetadata *m = (const AVMasteringDisplayMetadata *)master->data;
        CHECK(m->has_primaries && m->has_luminance);
        uint8_t payload[24];
        for (int i = 0; i < 6; i++)
            CALL(hdr_number(payload + i * 2, m->display_primaries[(i / 2 + 1) % 3][i % 2], 50000, 0));
        CALL(hdr_number(payload + 12, m->white_point[0], 50000, 0));
        CALL(hdr_number(payload + 14, m->white_point[1], 50000, 0));
        CALL(hdr_number(payload + 16, m->max_luminance, 10000, 1));
        CALL(hdr_number(payload + 20, m->min_luminance, 10000, 1));
        CHECK(!s->submitted || ((s->hdr[0] & 1) && !memcmp(s->hdr + 1, payload, 24)));
        s->hdr[0] |= 1;
        memcpy(s->hdr + 1, payload, 24);
    }
    if (light) {
        CHECK(s->hevc && light->size >= sizeof(AVContentLightMetadata));
        const AVContentLightMetadata *m = (const AVContentLightMetadata *)light->data;
        CHECK(m->MaxCLL <= UINT16_MAX && m->MaxFALL <= UINT16_MAX);
        uint8_t payload[4];
        AV_WB16(payload, m->MaxCLL);
        AV_WB16(payload + 2, m->MaxFALL);
        CHECK(!s->submitted || ((s->hdr[0] & 2) && !memcmp(s->hdr + 25, payload, 4)));
        s->hdr[0] |= 2;
        memcpy(s->hdr + 25, payload, 4);
    }
    return 0;
}

static int open_encoder(Engine *s) {
    const AVCodec *codec = avcodec_find_encoder_by_name(s->hevc ? "libx265" : "libx264");
    const AVFrame *f = s->frame;
    s->step = "创建原格式视频软编码器";
    if (!codec) return AVERROR_ENCODER_NOT_FOUND;
    AVCodecContext *enc = s->encoder = avcodec_alloc_context3(codec);
    if (!enc) return AVERROR(ENOMEM);
    enc->width = f->width;
    enc->height = f->height;
    enc->pix_fmt = f->format;
    enc->profile = s->profile;
    enc->sample_aspect_ratio = f->sample_aspect_ratio;
    enc->color_range = f->color_range;
    enc->color_primaries = f->color_primaries;
    enc->color_trc = f->color_trc;
    enc->colorspace = f->colorspace;
    enc->chroma_sample_location = f->chroma_location;
    enc->bit_rate = s->bit_rate;
    enc->max_b_frames = 0;
    enc->time_base = s->input->time_base;
    // Budget against the complete sample table, including variable durations.
    // Presentation timestamps are still passed through unmodified.
    // Millisecond Matroska timestamps can give the last slice a slightly
    // different average. Keep the VPS/SPS and VBV settings common to the job.
    enc->framerate = s->movie_fps > 0 ? av_d2q(s->movie_fps, 1000000) : s->input->avg_frame_rate;
    if (enc->framerate.num <= 0 || enc->framerate.den <= 0)
        enc->framerate = av_guess_frame_rate(s->source, s->input, NULL);
    CHECK(enc->framerate.num > 0 && enc->framerate.den > 0);
    enc->flags |= AV_CODEC_FLAG_GLOBAL_HEADER;
    // Copy only verified static HDR fields, never unrelated side data.
    for (int i = 0; i < f->nb_side_data; i++) {
        AVFrameSideData *sd = f->side_data[i];
        if (sd->type == AV_FRAME_DATA_MASTERING_DISPLAY_METADATA || sd->type == AV_FRAME_DATA_CONTENT_LIGHT_LEVEL)
            CALL(av_frame_side_data_clone(&enc->decoded_side_data, &enc->nb_decoded_side_data, sd, 0));
    }
    CALL(av_opt_set(enc->priv_data, "preset", "veryfast", 0));
    const char *profile = s->hevc ? (s->profile == AV_PROFILE_HEVC_MAIN_10 ? "main10" : "main")
        : (s->profile == AV_PROFILE_H264_HIGH ? "high" : s->profile == AV_PROFILE_H264_MAIN ? "main" : "baseline");
    CALL(av_opt_set(enc->priv_data, "profile", profile, 0));
    // Give wavefront workers more cores on larger phones. Leave capacity
    // for the two decoder threads and keep frame buffering unchanged.
    int workers = 2;
#if defined(__APPLE__) && TARGET_OS_IOS && !TARGET_OS_SIMULATOR
    const int cores = av_cpu_count();
    if (cores > 4) workers = cores >= 6 ? 4 : 3;
#endif
    char params[192];
    int used = snprintf(params, sizeof(params),
        s->hevc ? "bframes=0:pools=%d:frame-threads=2:rc-lookahead=8:log-level=error"
                : "bframes=0:threads=%d:rc-lookahead=8:force-cfr=0", workers);
    CHECK(used > 0 && (size_t)used < sizeof(params));
    // ABR alone can forget its earlier overshoot after a scene change.
    // Let the encoder carry a two-second VBV across scenes without filler.
    // Start with at most one second or 0.84% of the clip, whichever is less.
    // This limits drift, but only the final byte check can prove compliance.
    double seconds = s->movie_seconds > 0 ? s->movie_seconds :
                     s->input->nb_frames * av_q2d(av_inv_q(enc->framerate));
    const int kbps = s->bit_rate / 1000;
    if (seconds >= 30 && kbps > 0) {
        int initial = seconds >= 120 ? 500 : (int)(seconds * (500.0 / 120.0));
        int added = snprintf(params + used, sizeof(params) - used,
            ":vbv-maxrate=%d:vbv-bufsize=%d:vbv-init=0.%03d", kbps, kbps * 2, initial);
        CHECK(added > 0 && (size_t)added < sizeof(params) - used);
    }
    CALL(av_opt_set(enc->priv_data, s->hevc ? "x265-params" : "x264-params", params, 0));
    CALL(avcodec_open2(enc, codec, NULL));
    s->step = "写入临时视频头";
    s->track = avformat_new_stream(s->output, NULL);
    if (!s->track) return AVERROR(ENOMEM);
    s->track->time_base = enc->time_base;
    s->track->avg_frame_rate = enc->framerate;
    s->track->sample_aspect_ratio = enc->sample_aspect_ratio;
    CALL(avcodec_parameters_from_context(s->track->codecpar, enc));
    s->track->codecpar->codec_tag = s->hevc ? MKTAG('h','v','c','1') : MKTAG('a','v','c','1');
    CALL(av_opt_set_int(s->output->priv_data, "video_track_timescale", enc->time_base.den, 0));
    CALL(avio_open(&s->output->pb, s->output->url, AVIO_FLAG_WRITE));
    return avformat_write_header(s->output, NULL);
}

static int encode_frame(Engine *s, AVFrame *f) {
    if (f) {
        s->step = "检查逐行 4:2:0 画面和播放时间";
        if (!s->submitted) s->first_pts = f->pts;
        CHECK(f->pts >= s->first_pts && f->pts < INT64_MAX / 2 && s->first_pts > INT64_MIN / 2);
        f->pts -= s->first_pts;
        int ten = s->hevc && s->profile == AV_PROFILE_HEVC_MAIN_10;
        CHECK((ten ? f->format == AV_PIX_FMT_YUV420P10LE :
                f->format == AV_PIX_FMT_YUV420P || f->format == AV_PIX_FMT_YUVJ420P) &&
              f->width == s->input->codecpar->width &&
              f->height == s->input->codecpar->height && !f->decode_error_flags &&
              !(f->flags & (AV_FRAME_FLAG_CORRUPT | AV_FRAME_FLAG_INTERLACED)) &&
              f->pts != AV_NOPTS_VALUE && (s->submitted ? f->pts > s->last_pts : f->pts == 0));
        CALL(frame_hdr(s, f));
        if (!s->encoder) CALL(open_encoder(s));
        AVCodecContext *e = s->encoder;
        s->step = "检查视频中途变更的色彩与像素比例";
        CHECK(e->pix_fmt == f->format && e->color_range == f->color_range &&
              e->color_primaries == f->color_primaries &&
              e->color_trc == f->color_trc && e->colorspace == f->colorspace &&
              e->chroma_sample_location == f->chroma_location &&
              e->sample_aspect_ratio.num == f->sample_aspect_ratio.num &&
              e->sample_aspect_ratio.den == f->sample_aspect_ratio.den);
        f->pict_type = AV_PICTURE_TYPE_NONE;
        s->last_pts = f->pts;
        s->submitted++;
    }
    s->step = "视频软件编码";
    CHECK(s->encoder);
    CALL(avcodec_send_frame(s->encoder, f));
    for (;;) {
        int rc = avcodec_receive_packet(s->encoder, s->packet);
        if (rc == AVERROR_EOF && !f) return 0;
        if (rc == AVERROR(EAGAIN) && f) return 0;
        if (rc < 0) return rc;
        CHECK(s->packet->pts != AV_NOPTS_VALUE && s->packet->dts == s->packet->pts);
        av_packet_rescale_ts(s->packet, s->encoder->time_base, s->track->time_base);
        s->packet->stream_index = s->track->index;
        CALL(av_interleaved_write_frame(s->output, s->packet));
        s->written++;
        if (cancelled(s)) return AVERROR_EXIT;
    }
}

static int decode_packet(Engine *s, AVPacket *packet) {
    s->step = "视频软件解码";
    int rc = avcodec_send_packet(s->decoder, packet);
    av_packet_unref(s->packet);
    if (rc < 0) return rc;
    for (;;) {
        s->step = "读取视频解码画面";
        rc = avcodec_receive_frame(s->decoder, s->frame);
        if (rc == AVERROR_EOF && !packet) return 0;
        if (rc == AVERROR(EAGAIN) && packet) return 0;
        if (rc < 0) return rc;
        if (cancelled(s)) return AVERROR_EXIT;
        CALL(encode_frame(s, s->frame));
        av_frame_unref(s->frame);
    }
}

static int run(Engine *s, const char *source, const char *dest) {
    s->step = "打开本地视频";
    const AVInputFormat *mov = av_find_input_format("mov");
    CHECK(mov);
    CALL(avformat_open_input(&s->source, source, mov, NULL));
    // The sample table supplies timing and frame count. No preliminary pass
    // through a potentially multi-hour recording or any audio decoding.
    s->step = "检查视频轨";
    for (unsigned i = 0; i < s->source->nb_streams; i++) {
        AVStream *t = s->source->streams[i];
        if (t->codecpar->codec_type == AVMEDIA_TYPE_VIDEO && !(t->disposition & AV_DISPOSITION_ATTACHED_PIC)) {
            CHECK(!s->input);
            s->input = t;
        } else {
            t->discard = AVDISCARD_ALL;
        }
    }
    CHECK(s->input);
    const AVCodecParameters *p = s->input->codecpar;
    s->hevc = p->codec_id == AV_CODEC_ID_HEVC;
    CHECK((s->hevc || p->codec_id == AV_CODEC_ID_H264) && p->extradata_size >= (s->hevc ? 23 : 7) &&
          p->extradata[0] == 1);
    s->profile = p->extradata[1] & (s->hevc ? 31 : 255);
    CHECK(s->hevc ? s->profile == AV_PROFILE_HEVC_MAIN || s->profile == AV_PROFILE_HEVC_MAIN_10 :
          s->profile == AV_PROFILE_H264_BASELINE || s->profile == AV_PROFILE_H264_MAIN ||
          s->profile == AV_PROFILE_H264_HIGH);
    const AVCodec *decoder = avcodec_find_decoder_by_name(s->hevc ? "hevc" : "h264");
    CHECK(decoder && p->width > 0 && p->height > 0 && s->input->nb_frames > 0 && s->input->nb_frames <= INT_MAX &&
          s->input->time_base.num > 0 && s->input->time_base.den > 0);
    s->decoder = avcodec_alloc_context3(decoder);
    s->frame = av_frame_alloc();
    s->packet = av_packet_alloc();
    if (!s->decoder || !s->packet || !s->frame) return AVERROR(ENOMEM);
    CALL(avcodec_parameters_to_context(s->decoder, p));
    s->decoder->pkt_timebase = s->input->time_base;
    s->decoder->thread_count = 2;
    s->decoder->err_recognition = AV_EF_EXPLODE;
    CALL(avcodec_open2(s->decoder, decoder, NULL));
    CALL(avformat_alloc_output_context2(&s->output, NULL, "mp4", dest));
    for (;;) {
        if (cancelled(s)) return AVERROR_EXIT;
        s->step = "读取临时视频包";
        int rc = av_read_frame(s->source, s->packet);
        if (rc == AVERROR_EOF) break;
        if (rc < 0) return rc;
        if (s->packet->stream_index == s->input->index) {
            CHECK(!(s->packet->flags & AV_PKT_FLAG_CORRUPT));
            CALL(decode_packet(s, s->packet));
        } else {
            av_packet_unref(s->packet);
        }
    }
    CALL(decode_packet(s, NULL));
    CALL(encode_frame(s, NULL));
    s->step = "核对输入和输出帧数";
    CHECK(s->written == s->submitted && s->written == s->input->nb_frames);
    s->step = "完成临时 MP4 封装";
    CALL(av_write_trailer(s->output));
    return avio_closep(&s->output->pb);
}

int fs_native_encode(const char *source, const char *destination, int bit_rate,
                     FSEngineProgress report, void *context, uint8_t hdr[29], char *error, int capacity) {
    return fs_native_encode_part(source, destination, bit_rate, report, context, hdr, error, capacity, 0, 0);
}

int fs_native_encode_part(const char *source, const char *destination, int bit_rate,
                          FSEngineProgress report, void *context, uint8_t hdr[29], char *error, int capacity,
                          double movie_fps, double movie_seconds) {
    if (!isfinite(movie_fps) || !isfinite(movie_seconds) || movie_fps < 0 || movie_seconds < 0)
        return -1;
    if (!source || !destination || !strcmp(source, destination) || bit_rate <= 0 || !error || !hdr || capacity < 1)
        return -1;
    memset(hdr, 0, 29);
    Engine s = {.report = report, .context = context, .bit_rate = bit_rate, .hdr = hdr,
                .movie_fps = movie_fps, .movie_seconds = movie_seconds};
    int rc = run(&s, source, destination);
    if (rc < 0) {
        char detail[AV_ERROR_MAX_STRING_SIZE] = {0};
        av_strerror(rc, detail, sizeof(detail));
        snprintf(error, capacity, "FFmpeg · %s失败（%s）", s.step, detail);
    }
    av_packet_free(&s.packet);
    av_frame_free(&s.frame);
    avcodec_free_context(&s.encoder);
    avcodec_free_context(&s.decoder);
    avformat_close_input(&s.source);
    if (s.output) {
        avio_closep(&s.output->pb);
        avformat_free_context(s.output);
    }
    return rc;
}
#endif
