#include "FSVideoParts.h"
#ifdef FSR_NATIVE_ENGINE
#include <libavcodec/avcodec.h>
#include <libavformat/avformat.h>
#include <libavutil/opt.h>
#include <libavutil/intreadwrite.h>
#include <string.h>

// Keep exactly one GOP-aligned input slice on disk, even for hour-long movies.
// Only the re-encoded, strictly ordered elementary stream is joined. The Swift
// remuxer checks all its PTS against the original before publishing any output.
struct FSParts {
    AVFormatContext *in, *out;
    AVStream *video;
    AVPacket *p;
    char *dest;
    int (*cancelled)(void);
    int eof, frames, total, seconds;
    int64_t start, end;
};

static int stopped(FSParts *s) { return s->cancelled && s->cancelled(); }
static void release_mux(AVFormatContext **p) {
    if (!*p) return;
    avio_closep(&(*p)->pb);
    avformat_free_context(*p);
    *p = NULL;
}

void fs_parts_close(FSParts *s) {
    if (!s) return;
    release_mux(&s->out);
    avformat_close_input(&s->in);
    av_packet_free(&s->p);
    av_free(s->dest);
    av_free(s);
}

static int open_local(AVFormatContext **ctx, const char *file) {
    const AVInputFormat *mov = av_find_input_format("mov");
    if (!mov) return -1;
    AVDictionary *opts = NULL;
    av_dict_set(&opts, "protocol_whitelist", "file", 0);
    av_dict_set(&opts, "enable_drefs", "0", 0);
    int rc = avformat_open_input(ctx, file, mov, &opts);
    av_dict_free(&opts);
    return rc;
}

FSParts *fs_parts_open(const char *input, const char *output, int seconds, int (*cancelled)(void)) {
    if (!input || !output || !strcmp(input, output) || seconds < 1 || seconds > 3600) return NULL;
    FSParts *s = av_mallocz(sizeof(*s));
    if (!s) return NULL;
    s->seconds = seconds;
    s->cancelled = cancelled;
    s->p = av_packet_alloc();
    s->dest = av_strdup(output);
    if (!s->p || !s->dest || open_local(&s->in, input) < 0) goto fail;
    for (unsigned i = 0; i < s->in->nb_streams; ++i) {
        AVStream *v = s->in->streams[i];
        if (v->codecpar->codec_type != AVMEDIA_TYPE_VIDEO || (v->disposition & AV_DISPOSITION_ATTACHED_PIC)) {
            v->discard = AVDISCARD_ALL;
            continue;
        }
        if (s->video || v->time_base.num != 1 || v->time_base.den <= 0 ||
            v->duration <= 0 || v->duration > INT64_MAX / 4 || v->nb_frames <= 0 || v->nb_frames > 2000000 ||
            (v->codecpar->codec_id != AV_CODEC_ID_HEVC && v->codecpar->codec_id != AV_CODEC_ID_H264)) goto fail;
        s->video = v;
    }
    if (s->video) return s;
fail:
    fs_parts_close(s);
    return NULL;
}

double fs_parts_fps(FSParts *s) {
    if (!s || !s->video) return 0;
    AVStream *v = s->video;
    return (double)v->nb_frames * v->time_base.den / v->duration;
}

static int begin_mux(AVFormatContext **ctx, AVStream *src, const char *path) {
    if (avformat_alloc_output_context2(ctx, NULL, "mp4", path) < 0) return -1;
    AVFormatContext *mux = *ctx;
    AVStream *v = avformat_new_stream(mux, NULL);
    if (!v || avcodec_parameters_copy(v->codecpar, src->codecpar) < 0) return -1;
    v->time_base = src->time_base;
    v->avg_frame_rate = src->avg_frame_rate;
    v->sample_aspect_ratio = src->sample_aspect_ratio;
    if (av_opt_set_int(mux->priv_data, "video_track_timescale", v->time_base.den, 0) < 0 ||
        av_opt_set_int(mux->priv_data, "movie_timescale", v->time_base.den, 0) < 0 ||
        avio_open(&mux->pb, path, AVIO_FLAG_WRITE) < 0 ||
        avformat_write_header(mux, NULL) < 0 || av_cmp_q(v->time_base, src->time_base)) return -1;
    return 0;
}

// Never seek to HEVC CRA or an open GOP. A long GOP can increase the amount
// of work lost on cancellation, but may not drop leading B pictures.
static int idr(AVCodecParameters *par, AVPacket *pkt) {
    int hevc = par->codec_id == AV_CODEC_ID_HEVC, field = hevc ? 21 : 4;
    if (!(pkt->flags & AV_PKT_FLAG_KEY) || par->extradata_size <= field ||
        (par->extradata[field] & 3) != 3) return 0;
    for (int i = 0; i + 4LL < pkt->size; ) {
        uint32_t n = AV_RB32(pkt->data + i);
        i += 4;
        if (!n || n > (uint32_t)(pkt->size - i)) return 0;
        int type = hevc ? ((pkt->data[i] >> 1) & 63) : (pkt->data[i] & 31);
        if (hevc ? type == 19 || type == 20 : type == 5) return 1;
        i += (int)n;
    }
    return 0;
}

int fs_parts_read(FSParts *s, const char *slice, int64_t *start, int64_t *duration) {
    if (!s || !slice || !start || !duration || s->frames) return -1;
    if (s->eof) return 0;
    AVFormatContext *mux = NULL;
    AVPacket *pkt = s->p;
    s->start = s->end;
    int rc = -1;
    while (!stopped(s)) {
        if (!pkt->size) {
            int r = av_read_frame(s->in, pkt);
            if (r == AVERROR_EOF) { s->eof = 1; s->end = s->video->duration; break; }
            if (r < 0) goto done;
        }
        if (pkt->stream_index != s->video->index) { av_packet_unref(pkt); continue; }
        if (pkt->size <= 0 || pkt->pts < s->start || pkt->pts >= s->video->duration ||
            pkt->dts < INT64_MIN / 2 || pkt->dts > pkt->pts || pkt->flags & AV_PKT_FLAG_CORRUPT ||
            av_packet_get_side_data(pkt, AV_PKT_DATA_NEW_EXTRADATA, NULL)) goto done;
        if (!s->frames) {
            if (!(pkt->flags & AV_PKT_FLAG_KEY) || pkt->pts != s->start || begin_mux(&mux, s->video, slice)) goto done;
        } else if (pkt->pts - s->start >= (int64_t)s->seconds * s->video->time_base.den &&
                   idr(s->video->codecpar, pkt)) {
            s->end = pkt->pts;
            break;
        }
        pkt->stream_index = 0;
        pkt->pts -= s->start;
        pkt->dts -= s->start;
        pkt->pos = -1;
        if (av_interleaved_write_frame(mux, pkt) < 0 || ++s->frames > s->video->nb_frames - s->total) goto done;
    }
    if (!mux || stopped(s) || s->end <= s->start || av_write_trailer(mux) < 0 || avio_closep(&mux->pb) < 0)
        goto done;
    *start = s->start;
    *duration = s->end - s->start;
    rc = s->frames;
done:
    release_mux(&mux);
    return rc;
}

int fs_parts_append(FSParts *s, const char *encoded) {
    if (!s || !encoded || !s->frames) return -1;
    AVFormatContext *in = NULL;
    AVPacket *pkt = av_packet_alloc();
    int rc = -1;
    if (!pkt || open_local(&in, encoded) < 0 || in->nb_streams != 1) goto done;
    AVStream *v = in->streams[0];
    AVCodecParameters *p = v->codecpar, *src = s->video->codecpar;
    if (v->nb_frames != s->frames || av_cmp_q(v->time_base, s->video->time_base) ||
        p->codec_id != src->codec_id || p->width != src->width || p->height != src->height ||
        p->extradata_size < 1) goto done;
    if (!s->out) {
        if (begin_mux(&s->out, v, s->dest)) goto done;
    } else {
        AVCodecParameters *q = s->out->streams[0]->codecpar;
        if (q->extradata_size != p->extradata_size || memcmp(q->extradata, p->extradata, p->extradata_size))
            goto done;
    }
    for (int i = 0; i < s->frames; ++i) {
        if (stopped(s) || av_read_frame(in, pkt) < 0 || pkt->pts < 0 || pkt->pts >= s->end - s->start ||
            pkt->dts != pkt->pts || (pkt->flags & AV_PKT_FLAG_CORRUPT) || pkt->size <= 0 ||
            (!i && (pkt->pts || !(pkt->flags & AV_PKT_FLAG_KEY)))) goto done;
        pkt->stream_index = 0;
        pkt->pts += s->start;
        pkt->dts = pkt->pts;
        pkt->pos = -1;
        if (i + 1 == s->frames) pkt->duration = s->end - pkt->pts;
        if (av_interleaved_write_frame(s->out, pkt) < 0) goto done;
    }
    if (av_read_frame(in, pkt) != AVERROR_EOF) goto done;
    s->total += s->frames;
    s->frames = 0;
    rc = 0;
done:
    av_packet_free(&pkt);
    avformat_close_input(&in);
    return rc;
}

int fs_parts_finish(FSParts *s) {
    if (!s || !s->eof || s->frames || s->total != s->video->nb_frames || !s->out ||
        av_write_trailer(s->out) < 0 || avio_closep(&s->out->pb) < 0) return -1;
    return s->total;
}
#endif
