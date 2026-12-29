#include "FSNativeAudio.h"
#ifdef FSR_NATIVE_ENGINE
#include <errno.h>
#include <stdio.h>
#include <string.h>
#include <libavcodec/avcodec.h>
#include <libavformat/avformat.h>
#include <libavutil/audio_fifo.h>
#include <libavutil/channel_layout.h>
#include <libavutil/opt.h>
#include <libswresample/swresample.h>

// Only invoked for tracks the user has explicitly allowed us to convert.
// Stream one track at a time. Neither a full PCM intermediate, a resampler
// that changes the sample clock, nor a channel mixer is needed.
typedef struct {
    AVFormatContext *src, *out;
    AVCodecContext *decoder, *encoder;
    AVFrame *decoded, *converted, *block;
    AVPacket *packet;
    SwrContext *convert;
    AVAudioFifo *fifo;
    AVStream *input, *track;
    int rate, channels, bitrate, inputFormat, mkv, lossless;
    int64_t samples, submitted, written, origin;
    const char *encoding, *step;
    int (*cancelled)(void);
} Audio;

#define TRY(op) do { int status = (op); if (status < 0) return status; } while (0)
#define CHECK(expr) do { if (!(expr)) return AVERROR_INVALIDDATA; } while (0)

static int pollAudio(Audio *a) {
    return a->cancelled && a->cancelled() ? AVERROR_EXIT : 0;
}

static int audioBuffer(AVFrame *f, const AVCodecContext *enc, int count) {
    av_frame_unref(f);
    f->format = enc->sample_fmt;
    f->sample_rate = enc->sample_rate;
    f->nb_samples = count;
    TRY(av_channel_layout_copy(&f->ch_layout, &enc->ch_layout));
    return av_frame_get_buffer(f, 0);
}

static int startAudio(Audio *a) {
    AVFrame *f = a->decoded;
    a->step = "创建指定的音频软编码器";
    const AVCodec *codec = avcodec_find_encoder_by_name(a->encoding);
    if (!codec) return AVERROR_ENCODER_NOT_FOUND;
    AVCodecContext *e = a->encoder = avcodec_alloc_context3(codec);
    if (!e) return AVERROR(ENOMEM);
    a->lossless = codec->id == AV_CODEC_ID_ALAC || codec->id == AV_CODEC_ID_FLAC;
    if (a->lossless) {
        // Never present a float-to-integer or a 32-to-24 conversion as lossless.
        a->step = "无损音频要求 16 或 24 位整数输入";
        enum AVSampleFormat packed = av_get_packed_sample_fmt(f->format);
        int bits = a->decoder->bits_per_raw_sample;
        if (!bits) bits = a->input->codecpar->bits_per_raw_sample;
        if (!bits) bits = a->input->codecpar->bits_per_coded_sample;
        CHECK((packed == AV_SAMPLE_FMT_S16 && bits == 16) || (packed == AV_SAMPLE_FMT_S32 && bits == 24));
        e->sample_fmt = codec->id == AV_CODEC_ID_ALAC ? av_get_planar_sample_fmt(packed) : packed;
        e->bits_per_raw_sample = bits;
        if (codec->id == AV_CODEC_ID_FLAC) a->out->strict_std_compliance = FF_COMPLIANCE_EXPERIMENTAL;
        a->step = "无损音频编码器初始化";
    } else {
        e->bit_rate = a->bitrate;
        e->sample_fmt = AV_SAMPLE_FMT_FLTP;
    }
    e->sample_rate = a->rate;
    e->time_base = (AVRational){1, a->rate};
    e->flags |= AV_CODEC_FLAG_GLOBAL_HEADER;
    TRY(av_channel_layout_copy(&e->ch_layout, &f->ch_layout));
    TRY(avcodec_open2(e, codec, NULL));
    const int aac = e->codec_id == AV_CODEC_ID_AAC;
    CHECK(e->sample_rate == a->rate && !av_channel_layout_compare(&f->ch_layout, &e->ch_layout) &&
          (a->lossless ? (e->initial_padding == 0 && e->frame_size > 0 && e->frame_size <= 65536 &&
                          (e->codec->capabilities & AV_CODEC_CAP_SMALL_LAST_FRAME)) :
                         (e->initial_padding > 0 && e->initial_padding <= 8192 && e->frame_size == (aac ? 1024 : 1536))));
    if (a->mkv && aac) {
        // Copy the encoder's actual AudioSpecificConfig when remuxing.
        // Layouts such as 5.1(side) need a program config element.
        a->step = "检查 AAC-LC 声道布局";
        CHECK(e->extradata_size >= 2 && (e->extradata[0] >> 3) == 2);
    }
    a->step = "准备音频采样格式";
    a->inputFormat = f->format;
    TRY(swr_alloc_set_opts2(&a->convert, &e->ch_layout, e->sample_fmt, e->sample_rate,
                            &f->ch_layout, f->format, f->sample_rate, 0, NULL));
    TRY(swr_init(a->convert));
    a->fifo = av_audio_fifo_alloc(e->sample_fmt, e->ch_layout.nb_channels, e->frame_size);
    if (!a->fifo) return AVERROR(ENOMEM);
    a->step = "开始写入临时音轨";
    a->track = avformat_new_stream(a->out, NULL);
    if (!a->track) return AVERROR(ENOMEM);
    a->track->time_base = e->time_base;
    TRY(avcodec_parameters_from_context(a->track->codecpar, e));
    TRY(av_opt_set_int(a->out->priv_data, "movie_timescale", a->rate, 0));
    TRY(avio_open(&a->out->pb, a->out->url, AVIO_FLAG_WRITE));
    return avformat_write_header(a->out, NULL);
}

static int sendAudio(Audio *a, AVFrame *f) {
    a->step = "音频软件编码";
    AVCodecContext *e = a->encoder;
    TRY(avcodec_send_frame(e, f));
    for (;;) {
        TRY(pollAudio(a));
        AVPacket *p = a->packet;
        int rc = avcodec_receive_packet(e, p);
        if ((rc == AVERROR(EAGAIN) && f) || (rc == AVERROR_EOF && !f)) return 0;
        if (rc < 0) return rc;
        if (!p->size && a->lossless && !f) { av_packet_unref(p); continue; }
        CHECK(p->size > 0 && p->pts == a->written - e->initial_padding && p->pts == p->dts);
        if (a->lossless) CHECK(p->duration > 0 && p->duration <= e->frame_size);
        a->written += a->lossless ? p->duration : e->frame_size;
        av_packet_rescale_ts(p, e->time_base, a->track->time_base);
        p->stream_index = a->track->index;
        TRY(av_interleaved_write_frame(a->out, p));
    }
}

static int drainAudio(Audio *a, int final) {
    AVCodecContext *e = a->encoder;
    // AC-3 encoders do not flush the final 256 overlapping samples. Encode
    // another padded block when necessary, then trim it in the MKV bridge.
    int flush = e->codec_id == AV_CODEC_ID_AAC ? 0 : e->initial_padding;
    while (final ? a->submitted < a->samples + flush : av_audio_fifo_size(a->fifo) >= e->frame_size) {
        int take = FFMIN(av_audio_fifo_size(a->fifo), e->frame_size);
        int count = (e->codec->capabilities & AV_CODEC_CAP_SMALL_LAST_FRAME) ? take : e->frame_size;
        AVFrame *b = a->block;
        TRY(audioBuffer(b, e, count));
        if (take) CHECK(av_audio_fifo_read(a->fifo, (void **)b->extended_data, take) == take);
        if (take < count)
            TRY(av_samples_set_silence(b->extended_data, take, count - take, a->channels, e->sample_fmt));
        b->pts = a->submitted;
        a->submitted += count;
        TRY(sendAudio(a, b));
    }
    return 0;
}

static int convertAudio(Audio *a) {
    AVFrame *f = a->decoded;
    a->step = "检查音频采样率、声道与时间连续性";
    CHECK(f->sample_rate == a->rate && f->ch_layout.nb_channels == a->channels &&
          !f->decode_error_flags && !(f->flags & AV_FRAME_FLAG_CORRUPT) &&
          f->nb_samples > 0 && f->nb_samples <= 1 << 20 && f->pts != AV_NOPTS_VALUE);
    if (!a->samples) a->origin = f->pts;
    AVRational tb = a->input->time_base, clock = {1, a->rate};
    CHECK(f->pts >= a->origin && f->pts < INT64_MAX / 2 && a->origin > INT64_MIN / 2);
    int64_t stamp = av_rescale_q(f->pts - a->origin, tb, clock);
    int64_t tolerance = 2 + av_rescale_q(2, tb, clock);
    CHECK(stamp >= a->samples - tolerance && stamp <= a->samples + tolerance);
    if (f->ch_layout.order == AV_CHANNEL_ORDER_UNSPEC)
        av_channel_layout_default(&f->ch_layout, a->channels);
    if (!a->encoder) TRY(startAudio(a));
    a->step = "转换音频样本格式";
    CHECK(f->format == a->inputFormat && !av_channel_layout_compare(&f->ch_layout, &a->encoder->ch_layout));
    TRY(audioBuffer(a->converted, a->encoder, f->nb_samples));
    int n = swr_convert(a->convert, a->converted->extended_data, f->nb_samples,
                        (const uint8_t *const *)f->extended_data, f->nb_samples);
    CHECK(n == f->nb_samples && swr_get_delay(a->convert, a->rate) == 0);
    CHECK(av_audio_fifo_write(a->fifo, (void **)a->converted->extended_data, n) == n);
    a->samples += n;
    return drainAudio(a, 0);
}

static int receiveAudio(Audio *a, AVPacket *packet) {
    a->step = "音频软件解码";
    int rc = avcodec_send_packet(a->decoder, packet);
    av_packet_unref(a->packet);
    if (rc < 0) return rc;
    for (;;) {
        TRY(pollAudio(a));
        a->step = "读取解码音频";
        rc = avcodec_receive_frame(a->decoder, a->decoded);
        if ((rc == AVERROR(EAGAIN) && packet) || (rc == AVERROR_EOF && !packet)) return 0;
        if (rc < 0) return rc;
        TRY(convertAudio(a));
        av_frame_unref(a->decoded);
    }
}

static int runAudio(Audio *a, const char *input, int index, const char *dest) {
    a->step = "读取本地音轨";
    const AVInputFormat *fmt = av_find_input_format(a->mkv ? "matroska" : "mov");
    CHECK(fmt);
    TRY(avformat_open_input(&a->src, input, fmt, NULL));
    int ordinal = 0;
    for (unsigned i = 0; i < a->src->nb_streams; i++) {
        AVStream *stream = a->src->streams[i];
        if (stream->codecpar->codec_type == AVMEDIA_TYPE_AUDIO &&
            (a->mkv ? ordinal++ : stream->id) == index) {
            CHECK(!a->input);
            a->input = stream;
        } else {
            stream->discard = AVDISCARD_ALL;
        }
    }
    CHECK(a->input && a->input->time_base.num > 0 && a->input->time_base.den > 0);
    const AVCodecParameters *par = a->input->codecpar;
    a->step = "创建对应的音频软解码器";
    const AVCodec *codec = avcodec_find_decoder(par->codec_id);
    if (!codec) return AVERROR_DECODER_NOT_FOUND;
    a->decoder = avcodec_alloc_context3(codec);
    a->decoded = av_frame_alloc();
    a->converted = av_frame_alloc();
    a->block = av_frame_alloc();
    a->packet = av_packet_alloc();
    if (!a->decoder || !a->decoded || !a->converted || !a->block || !a->packet) return AVERROR(ENOMEM);
    TRY(avcodec_parameters_to_context(a->decoder, par));
    a->decoder->pkt_timebase = a->input->time_base;
    a->decoder->err_recognition = AV_EF_EXPLODE;
    TRY(avcodec_open2(a->decoder, codec, NULL));
    TRY(avformat_alloc_output_context2(&a->out, NULL, "mp4", dest));
    for (;;) {
        TRY(pollAudio(a));
        a->step = "读取音频包";
        int rc = av_read_frame(a->src, a->packet);
        if (rc == AVERROR_EOF) break;
        if (rc < 0) return rc;
        if (a->packet->stream_index == a->input->index) {
            CHECK(!(a->packet->flags & AV_PKT_FLAG_CORRUPT));
            TRY(receiveAudio(a, a->packet));
        } else {
            av_packet_unref(a->packet);
        }
    }
    TRY(receiveAudio(a, NULL));
    CHECK(a->encoder && a->samples > 0);
    TRY(drainAudio(a, 1));
    TRY(sendAudio(a, NULL));
    a->step = "核对音轨长度及编码延迟";
    int64_t tail = a->written - a->samples - a->encoder->initial_padding;
    CHECK(tail >= 0 && tail < a->encoder->frame_size && !av_audio_fifo_size(a->fifo));
    if (a->lossless) CHECK(!tail && a->submitted == a->samples);
    TRY(av_write_trailer(a->out));
    TRY(avio_closep(&a->out->pb));
    if (a->lossless) {
        // Some MOV/MP4 combinations imply side rather than rear surround.
        // Check the actual demuxed layout, not just the encoder's input.
        a->step = "无损音轨封装后的声道位置或采样率校验";
        AVFormatContext *verify = NULL;
        TRY(avformat_open_input(&verify, dest, av_find_input_format("mov"), NULL));
        int valid = 0;
        if (avformat_find_stream_info(verify, NULL) >= 0 && verify->nb_streams == 1) {
            AVCodecParameters *audio = verify->streams[0]->codecpar;
            valid = audio->codec_id == a->encoder->codec_id && audio->sample_rate == a->rate &&
                    !av_channel_layout_compare(&audio->ch_layout, &a->encoder->ch_layout);
        }
        avformat_close_input(&verify);
        CHECK(valid);
    }
    return 0;
}

int fs_native_audio(const char *input, int mkv, int index, const char *output, const char *encoder,
                    int rate, int channels, int bitrate, int64_t *samples, int *priming,
                    int (*cancelled)(void), char *error, int capacity) {
    if (!input || !output || !encoder || !samples || !priming || !error || capacity < 1 ||
        !strcmp(input, output) || rate < 8000 || rate > 96000 || channels < 1 || index < 0 ||
        channels > 8 || channels == 7 || bitrate <= 0 ||
        (strcmp(encoder, "aac") &&
         (channels > 6 || (strcmp(encoder, "ac3") && strcmp(encoder, "eac3"))) &&
         (mkv || (strcmp(encoder, "alac") && strcmp(encoder, "flac"))))) return -1;
    Audio a = {.rate = rate, .channels = channels, .bitrate = bitrate, .encoding = encoder,
               .mkv = mkv, .cancelled = cancelled};
    int rc = runAudio(&a, input, index, output);
    if (rc < 0) {
        char detail[AV_ERROR_MAX_STRING_SIZE] = {0};
        av_strerror(rc, detail, sizeof(detail));
        snprintf(error, capacity, "FFmpeg · %s失败（%s），可改为原样复制音轨", a.step, detail);
    } else {
        *samples = a.samples;
        *priming = a.encoder->initial_padding;
    }
    if (a.fifo) av_audio_fifo_free(a.fifo);
    swr_free(&a.convert);
    av_packet_free(&a.packet);
    av_frame_free(&a.block);
    av_frame_free(&a.converted);
    av_frame_free(&a.decoded);
    avcodec_free_context(&a.encoder);
    avcodec_free_context(&a.decoder);
    avformat_close_input(&a.src);
    if (a.out) {
        avio_closep(&a.out->pb);
        avformat_free_context(a.out);
    }
    return rc;
}
#endif
