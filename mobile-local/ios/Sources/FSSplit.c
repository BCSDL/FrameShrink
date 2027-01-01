/* Seekable local files only. Two sequential passes over the original:
 * plan closed random-access boundaries, then copy packets without a decoder.
 * Keep delayed audio/B frames on their actual presentation timeline. */
#if !defined(_WIN32) && !defined(__APPLE__)
#ifndef _FILE_OFFSET_BITS
#define _FILE_OFFSET_BITS 64
#endif
#ifndef _POSIX_C_SOURCE
#define _POSIX_C_SOURCE 200809L
#endif
#endif
#include "FSSplit.h"
#ifdef FSR_NATIVE_ENGINE
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#ifdef _WIN32
#include <io.h>
#include <windows.h>
#define fs_link(a,b) (CreateHardLinkA(b, a, NULL) ? 0 : -1)
#define fs_unlink _unlink
#define fs_write _write
#define fs_close _close
#define fs_seek _lseeki64
#define fs_new(path) _open(path, _O_CREAT|_O_EXCL|_O_BINARY|_O_RDWR, _S_IREAD|_S_IWRITE)
#else
#include <unistd.h>
#define fs_link link
#define fs_unlink unlink
#include <strings.h>
#define fs_write write
#define fs_close close
#define fs_seek lseek
#define fs_new(path) open(path, O_CREAT|O_EXCL|O_RDWR, 0600)
#endif
#include <libavcodec/avcodec.h>
#include <libavformat/avformat.h>
#include <libavutil/avstring.h>
#include <libavutil/intreadwrite.h>
#include <libavutil/sha.h>
#include <libavutil/mem.h>

enum { TRACKS = 64, PARTS = 10000, MAX_KEYS = 1000000, MAX_SUBS = 500000,
       MAX_OPEN = 16, BUFFER = 128 * 1024 };
#define MAX_TIME (INT64_MAX / 8)
typedef struct { int64_t time, bytes; int unsafe; int64_t high_before; } Key;
typedef struct { int64_t start, end; } Span;
typedef struct {
    int begin, end, fd, created, published, ready, checked, visited;
    AVFormatContext *mux;
    int64_t written;
    unsigned chapter_count;
} Part;
typedef struct {
    const char *source, *folder, *ext, *format, *demux, *checkpoint;
    char identity[65];
    struct AVSHA *identity_sha;
    uint8_t expected[TRACKS][32];
    int rejected, round, cancelled;
    int64_t pending, copied;
    int64_t cap, us, file_size, bytes, skew, finish;
    int video, count, tracks, keys, subs, opened, percent;
    int map[TRACKS];
    Key *key;
    Span *sub;
    Part *parts;
    struct AVSHA *before[TRACKS], *after[TRACKS];
    AVPacket *pkt;
    FSSplitProgress callback;
    void *context;
    char *error;
    int capacity;
} Split;

static int problem(Split *s, const char *message) {
    if (!s->error[0]) snprintf(s->error, s->capacity, "%s", message);
    return -1;
}
static int tick(Split *s, int p) {
    if (p > s->percent) s->percent = p;
    if (s->callback && s->callback(s->context, s->percent)) {
        s->cancelled = 1;
        return problem(s, "拆分已取消");
    }
    return 0;
}
static int64_t micros(int64_t stamp, AVRational base) {
    return av_rescale_q(stamp, base, AV_TIME_BASE_Q);
}
static int open_movie(Split *s, AVFormatContext **ctx, const char *path) {
    const AVInputFormat *format = av_find_input_format(s->demux);
    AVFormatContext *in = avformat_alloc_context();
    if (!in || !format) {
        avformat_free_context(in);
        return problem(s, "无法初始化原生拆分组件");
    }
    in->max_streams = TRACKS;
    AVDictionary *opts = NULL;
    av_dict_set(&opts, "protocol_whitelist", "file", 0);
    av_dict_set(&opts, "enable_drefs", "0", 0);
    int code = avformat_open_input(&in, path, format, &opts);
    av_dict_free(&opts);
    if (code < 0 || !in || !in->pb || !in->nb_streams || in->nb_streams > TRACKS ||
        avformat_find_stream_info(in, NULL) < 0 || in->nb_streams > TRACKS) {
        avformat_close_input(&in);
        return problem(s, "无法读取封装或轨道信息");
    }
    *ctx = in;
    return 0;
}

/* movenc generates timing-only empty subtitle samples at segment starts
 * and in gaps. They are container glue, not subtitle cues. Preserve every
 * nonempty cue verbatim and let the new sample table describe local gaps. */
static int blank_cue(const AVStream *st, const AVPacket *p) {
    return st->codecpar->codec_id == AV_CODEC_ID_MOV_TEXT && p->size == 2 &&
           p->data && !p->data[0] && !p->data[1];
}

static int digest(struct AVSHA *sha, const AVPacket *pkt) {
    if (!sha || pkt->size < 0 || (pkt->flags & AV_PKT_FLAG_CORRUPT)) return -1;
    av_sha_update(sha, (const uint8_t *)&pkt->size, sizeof(pkt->size));
    av_sha_update(sha, pkt->data, pkt->size);
    return 0;
}

static int setup_tracks(Split *s, AVFormatContext *in) {
    s->video = -1;
    s->tracks = (int)in->nb_streams;
    int mapped = 0;
    for (int i = 0; i < s->tracks; ++i) {
        AVStream *st = in->streams[i];
        AVCodecParameters *par = st->codecpar;
        if (st->time_base.num <= 0 || st->time_base.den <= 0 ||
            (st->disposition & AV_DISPOSITION_ATTACHED_PIC))
            return problem(s, "无法原样保留视频封面或轨道时间基准");
        if (par->codec_type == AVMEDIA_TYPE_VIDEO) {
            if (s->video >= 0) return problem(s, "多视频轨需要同时具有独立切点，请使用桌面版");
            s->video = i;
        } else if (par->codec_type == AVMEDIA_TYPE_DATA && in->nb_chapters &&
                   par->codec_tag == MKTAG('t','e','x','t') && !strcmp(s->demux, "mov")) {
            // The MOV muxer rewrites this private chapter track from AVChapter.
            s->map[i] = -1;
            continue;
        } else if (par->codec_type != AVMEDIA_TYPE_AUDIO && par->codec_type != AVMEDIA_TYPE_SUBTITLE &&
                   par->codec_type != AVMEDIA_TYPE_ATTACHMENT) {
            return problem(s, "源文件含无法原样拆分的数据轨");
        }
        s->map[i] = mapped++;
        s->before[i] = av_sha_alloc();
        s->after[i] = av_sha_alloc();
        if (!s->before[i] || !s->after[i]) return problem(s, "拆分校验内存不足");
        av_sha_init(s->before[i], 256);
    }
    return s->video < 0 ? problem(s, "没有可拆分的视频轨") : 0;
}

static int by_start(const void *a, const void *b) {
    const Span *x = a, *y = b;
    return (x->start > y->start) - (x->start < y->start);
}
static int add_key(Split *s, int64_t time) {
    if (s->keys >= MAX_KEYS) return problem(s, "关键帧索引过大");
    if (!(s->keys % 1024)) {
        Key *p = av_realloc_array(s->key, s->keys + 1024, sizeof(Key));
        if (!p) return problem(s, "无法分配关键帧索引");
        s->key = p;
    }
    s->key[s->keys++] = (Key){ .time=time, .bytes=s->bytes };
    return 0;
}
static int add_caption(Split *s, int64_t pts, int64_t duration) {
    if (duration <= 0 || s->subs >= MAX_SUBS) return problem(s, "字幕缺少可靠时长或数量过多");
    if (!(s->subs % 256)) {
        Span *p = av_realloc_array(s->sub, s->subs + 256, sizeof(Span));
        if (!p) return problem(s, "无法分配字幕索引");
        s->sub = p;
    }
    s->sub[s->subs++] = (Span){ pts, pts + duration };
    return 0;
}

static int scan(Split *s, AVFormatContext *in) {
    int code;
    int64_t high = -MAX_TIME, video_high = -MAX_TIME;
    AVPacket *p = s->pkt;
    unsigned seq = 0;
    while ((code = av_read_frame(in, p)) >= 0) {
        if (p->stream_index < 0 || p->stream_index >= s->tracks) return problem(s, "轨道编号异常");
        int id = p->stream_index;
        AVStream *st = in->streams[id];
        if (s->map[id] < 0 || blank_cue(st, p)) { av_packet_unref(p); continue; }
        int64_t pts = micros(p->pts, st->time_base), dur = micros(p->duration, st->time_base);
        if (p->pts == AV_NOPTS_VALUE || pts <= -MAX_TIME || pts >= MAX_TIME || dur < 0 ||
            dur >= MAX_TIME || (!p->size && id == s->video) || digest(s->before[id], p) ||
            s->bytes > INT64_MAX - p->size || av_packet_get_side_data(p, AV_PKT_DATA_ENCRYPTION_INFO, NULL))
            return problem(s, "拆分需要可读、未加密且时间戳完整的媒体包");
        if (id == s->video) {
            if (p->flags & AV_PKT_FLAG_KEY) {
                if (pts <= video_high) return problem(s, "关键帧顺序异常");
                if (add_key(s, pts)) return -1;
                s->key[s->keys - 1].high_before = high;
            }
            if (!s->keys) return problem(s, "首个视频包不是关键帧");
            // An open GOP can contain leading pictures belonging to the old
            // GOP in presentation order. It cannot be an independent cut.
            if (pts < s->key[s->keys - 1].time) s->key[s->keys - 1].unsafe = 1;
            video_high = FFMAX(video_high, pts);
        } else if (st->codecpar->codec_type == AVMEDIA_TYPE_SUBTITLE) {
            if (add_caption(s, pts, dur)) return -1;
        }
        if (s->identity_sha) {
            int64_t stamps[] = { id, p->pts, p->dts, p->duration, p->flags };
            av_sha_update(s->identity_sha, (const uint8_t *)stamps, sizeof(stamps));
        }
        s->finish = FFMAX(s->finish, pts + dur);
        s->skew = FFMAX(s->skew, high - pts);
        high = FFMAX(high, pts);
        s->bytes += p->size;
        av_packet_unref(p);
        if (!(++seq % 64) && tick(s, (int)(av_rescale(FFMIN(s->bytes, s->file_size), 30, s->file_size)))) return -1;
    }
    if (code != AVERROR_EOF || in->pb->error < 0 || !s->keys || s->key[0].unsafe || !s->bytes)
        return problem(s, "无法确定完整视频或起始关键帧");
    if (s->subs) qsort(s->sub, (size_t)s->subs, sizeof(Span), by_start);
    int idx = 0, valid = 1;
    int64_t block = -MAX_TIME;
    for (int i = 1; i < s->keys; ++i) {
        while (idx < s->subs && s->sub[idx].start < s->key[i].time) {
            block = FFMAX(block, s->sub[idx].end);
            ++idx;
        }
        if (!s->key[i].unsafe && block <= s->key[i].time) s->key[valid++] = s->key[i];
    }
    s->keys = valid;
    s->key[0].bytes = 0;
    if (s->finish <= video_high) {
        AVRational rate = in->streams[s->video]->avg_frame_rate;
        if (rate.num <= 0 || rate.den <= 0) return problem(s, "缺少末帧的时长");
        s->finish = video_high + micros(1, av_inv_q(rate));
    }
    if (add_key(s, s->finish)) return -1;
    for (int i = 0; i < s->tracks; ++i) {
        if (s->map[i] < 0) continue;
        av_sha_final(s->before[i], s->expected[i]);
        if (s->identity_sha) av_sha_update(s->identity_sha, s->expected[i], 32);
    }
    if (s->identity_sha) {
        uint8_t hash[32];
        av_sha_final(s->identity_sha, hash);
        for (int i = 0; i < 32; ++i) snprintf(s->identity + 2 * i, 3, "%02x", hash[i]);
    } else {
        // The non-resumable API only stages in the caller's new private folder.
        strcpy(s->identity, "tmp");
    }
    return tick(s, 30);
}

static int choose(Split *s) {
    int start = 0;
    int64_t allowance = s->cap > 0 ? s->cap - s->cap / 250 : INT64_MAX;
    while (start < s->keys - 1) {
        int end = start + 1;
        while (end < s->keys - 1) {
            if ((s->us && s->key[end + 1].time - s->key[start].time > s->us) ||
                s->key[end + 1].bytes - s->key[start].bytes >= allowance) break;
            ++end;
        }
        if (s->count == PARTS) return problem(s, "分段超过 10000 个，请提高上限");
        s->parts[s->count++] = (Part){ .begin=start, .end=end, .fd=-1 };
        start = end;
    }
    return 0;
}

static char *filename(const Split *s, int index) {
    return av_asprintf("%s/part-%05d.%s", s->folder, index + 1, s->ext);
}
/* Key-range names survive later renumbering. Only a closed segment is
 * promoted to .ready. A process death leaves a disposable .work file. */
static char *stage_name(const Split *s, const Part *t, const char *state) {
    return av_asprintf("%s/.fs-split-v1-%s-%d-%d.%s.%s",
        s->checkpoint ? s->checkpoint : s->folder, s->identity, t->begin, t->end, s->ext, state);
}
static int forget_stage(Split *s, Part *t) {
    char *path = stage_name(s, t, t->ready ? "ready" : "work");
    int failed = !path || fs_unlink(path);
    av_free(path);
    if (failed) return problem(s, "无法清理拆分临时文件");
    t->created = t->ready = 0;
    return 0;
}
static int put_bytes(void *ctx, const uint8_t *buf, int size) {
    Part *part = ctx;
    int total = 0;
    while (total < size) {
        int n = (int)fs_write(part->fd, buf + total, size - total);
        if (n < 0 && errno == EINTR) continue;
        if (n <= 0) return AVERROR(errno ? errno : EIO);
        total += n;
    }
    return total;
}
static int64_t seek_bytes(void *ctx, int64_t pos, int mode) {
    Part *part = ctx;
    if (mode & AVSEEK_SIZE) return AVERROR(ENOSYS);
    int64_t n = fs_seek(part->fd, pos, mode & ~AVSEEK_FORCE);
    return n < 0 ? AVERROR(errno) : n;
}
static void release_writer(Part *t) {
    if (t->mux) {
        if (t->mux->pb) {
            av_freep(&t->mux->pb->buffer);
            avio_context_free(&t->mux->pb);
        }
        avformat_free_context(t->mux);
        t->mux = NULL;
    }
    if (t->fd >= 0) fs_close(t->fd);
    t->fd = -1;
}
static int close_part(Split *s, Part *t) {
    int r = av_write_trailer(t->mux);
    avio_flush(t->mux->pb);
    if (t->mux->pb->error < 0) r = t->mux->pb->error;
    t->written = fs_seek(t->fd, 0, SEEK_END);
    if (fs_close(t->fd) < 0) r = -1;
    t->fd = -1;
    release_writer(t);
    --s->opened;
    if (r < 0 || t->written <= 0) return problem(s, "分段写入未完成，请检查设备存储空间");
    if (s->checkpoint) {
        char *path = stage_name(s, t, "work"), *ready = stage_name(s, t, "ready");
        int failed = !path || !ready || rename(path, ready);
        av_free(path);
        av_free(ready);
        if (failed) return problem(s, "拆分断点提交失败");
        t->ready = 1;
    }
    return 0;
}
static int clean_parts(Split *s, int rollback) {
    int failed = 0;
    for (int i = 0; i < s->count; ++i) {
        Part *t = &s->parts[i];
        release_writer(t);
        if (t->published && rollback) {
            char *path = filename(s, i);
            if (!path || fs_unlink(path)) failed = 1;
            av_free(path);
        }
        if (t->created && (!t->ready || s->rejected) && forget_stage(s, t)) failed = 1;
    }
    s->opened = 0;
    return failed ? problem(s, "临时分段清理失败") : 0;
}

#ifdef __ANDROID__
/* Some Android app sandboxes deny hard links even inside private storage.
 * The app supplies an empty, private directory. Reserve each name exclusively
 * and only move non-resumable inputs. Keep resumable checkpoints intact. */
static int android_publish(Split *s, const char *path, const char *dest, Part *t) {
    int dst = fs_new(dest);
    if (dst < 0) return -1;
    if (!t->ready) {
        if (!close(dst) && !rename(path, dest)) {
            t->created = 0;
            return 0;
        }
        unlink(dest);
        return -1;
    }
    int src = open(path, O_RDONLY | O_NOFOLLOW);
    unsigned char *buf = av_malloc(BUFFER * 2);
    int ok = src >= 0 && buf != NULL;
    int64_t offset = 0;
    while (ok && offset < t->written) {
        int size = (int)FFMIN(t->written - offset, BUFFER);
        ok = !tick(s, 99) && read(src, buf, size) == size &&
             write(dst, buf, size) == size &&
             pread(dst, buf + BUFFER, size, offset) == size && !memcmp(buf, buf + BUFFER, size);
        offset += size;
    }
    av_free(buf);
    if (src >= 0) close(src);
    if (close(dst)) ok = 0;
    if (!ok) unlink(dest);
    return ok ? 0 : -1;
}
#endif

static int publish(Split *s) {
    for (int i = 0; i < s->count; ++i) {
        Part *t = &s->parts[i];
        char *path = stage_name(s, t, t->ready ? "ready" : "work"), *dest = filename(s, i);
        // link is atomic, does not replace any existing destination, and
        // shares blocks with the private checkpoint until the caller clears it.
        int failed = !path || !dest || fs_link(path, dest);
#ifdef __ANDROID__
        if (failed && path && dest && (errno == EPERM || errno == EACCES || errno == EXDEV ||
                                        errno == ENOTSUP || errno == EMLINK))
            failed = android_publish(s, path, dest, t);
#endif
        av_free(path);
        av_free(dest);
        if (failed) return problem(s, "无法独占交付分段，请使用同一设备中的新本地目录");
        t->published = 1;
        if (tick(s, 99)) return -1;
    }
    return tick(s, 100);
}

static int chapters(Split *s, AVFormatContext *in, Part *part) {
    AVFormatContext *out = part->mux;
    if (!in->nb_chapters) return 0;
    if (in->nb_chapters > 100000) return -1;
    out->chapters = av_calloc(in->nb_chapters, sizeof(*out->chapters));
    if (!out->chapters) return -1;
    int64_t start = s->key[part->begin].time, end = s->key[part->end].time;
    for (unsigned i = 0; i < in->nb_chapters; ++i) {
        AVChapter *src = in->chapters[i];
        int64_t a = micros(src->start, src->time_base), b = micros(src->end, src->time_base);
        if (b <= a) return -1;
        if (a >= end || b <= start) continue;
        AVChapter *dest = av_mallocz(sizeof(*dest));
        if (!dest) return -1;
        out->chapters[out->nb_chapters++] = dest;
        ++part->chapter_count;
        dest->id = src->id;
        dest->time_base = AV_TIME_BASE_Q;
        dest->start = FFMAX(start, a) - start;
        dest->end = FFMIN(end, b) - start;
        if (av_dict_copy(&dest->metadata, src->metadata, 0) < 0) return -1;
    }
    return 0;
}
static int start_part(Split *s, AVFormatContext *in, int index) {
    Part *t = &s->parts[index];
    if (t->created || ++s->opened > MAX_OPEN)
        return problem(s, "源轨道交错跨度过大，无法安全拆分");
    char *path = stage_name(s, t, "work");
    if (!path) return problem(s, "分段文件名分配失败");
    t->fd = fs_new(path);
    av_free(path);
    if (t->fd < 0) return problem(s, "无法独占创建分段，请使用新的空文件夹");
    t->created = 1;
    if (avformat_alloc_output_context2(&t->mux, NULL, s->format, NULL) < 0)
        return problem(s, "此版本不支持原封装写入");
    AVFormatContext *out = t->mux;
    uint8_t *buf = av_malloc(BUFFER);
    if (!buf || !(out->pb = avio_alloc_context(buf, BUFFER, 1, t, NULL, put_bytes, seek_bytes))) {
        av_free(buf);
        return problem(s, "无法创建分段缓冲区");
    }
    out->flags |= AVFMT_FLAG_CUSTOM_IO;
    out->avoid_negative_ts = AVFMT_AVOID_NEG_TS_DISABLED;
    out->max_interleave_delta = AV_TIME_BASE;
    if (av_dict_copy(&out->metadata, in->metadata, 0) < 0 || chapters(s, in, t))
        return problem(s, "无法复制封装元数据和章节");
    for (int i = 0; i < s->tracks; ++i) {
        if (s->map[i] < 0) continue;
        AVStream *src = in->streams[i], *st = avformat_new_stream(out, NULL);
        if (!st || avcodec_parameters_copy(st->codecpar, src->codecpar) < 0 ||
            av_dict_copy(&st->metadata, src->metadata, 0) < 0)
            return problem(s, "无法原样复制轨道参数");
        st->time_base = src->time_base;
        st->avg_frame_rate = src->avg_frame_rate;
        st->sample_aspect_ratio = src->sample_aspect_ratio;
        st->disposition = src->disposition;
        st->id = src->id;
        av_dict_set(&st->metadata, "DURATION", NULL, 0);
    }
    if (avformat_write_header(out, NULL) < 0) return problem(s, "原封装不接受所选轨道组合");
    return 0;
}
static int locate(Split *s, int64_t pts) {
    int i = 0, j = s->count;
    while (i + 1 < j) {
        int k = i + (j - i) / 2;
        if (s->key[s->parts[k].begin].time <= pts) i = k;
        else j = k;
    }
    return i;
}
/* Only scan source ranges for missing parts. Seek to an earlier key whose
 * predecessor packets all predate the desired boundary. Start at the head
 * if no such anchor exists. Every completed set still undergoes the full
 * per-stream content check, including parts recovered after interruption. */
static int write_range(Split *s, AVFormatContext *in, int first, int limit, int use_seek) {
    if ((int)in->nb_streams != s->tracks) return problem(s, "源视频轨道发生变化");
    AVPacket *p = s->pkt;
    int close_index = first, code;
    int anchor = s->parts[first].begin;
    int64_t begin = s->key[anchor].time;
    while (anchor > 0 && (s->key[anchor].time >= begin - s->skew ||
                          s->key[anchor].high_before >= begin)) --anchor;
    if (use_seek && anchor > 0) {
        int64_t timestamp = av_rescale_q(s->key[anchor].time, AV_TIME_BASE_Q, in->streams[s->video]->time_base);
        if (av_seek_frame(in, s->video, timestamp, AVSEEK_FLAG_BACKWARD) < 0) return 1;
    }
    int64_t bytes = 0, high = -MAX_TIME;
    unsigned seq = 0;
    while ((code = av_read_frame(in, p)) >= 0) {
        int id = p->stream_index;
        if (id < 0 || id >= s->tracks || p->size < 0 || bytes > INT64_MAX - p->size)
            return problem(s, "源文件发生变化");
        if (s->map[id] < 0 || blank_cue(in->streams[id], p)) { av_packet_unref(p); continue; }
        AVRational base = in->streams[id]->time_base;
        int64_t pts = micros(p->pts, base);
        if (p->pts == AV_NOPTS_VALUE || pts <= -MAX_TIME || pts >= MAX_TIME)
            return problem(s, "源文件时间轴发生变化");
        high = FFMAX(high, pts);
        if (!(++seq % 64) && tick(s, s->percent)) return -1;
        int ix = locate(s, pts);
        if (ix < first || ix >= limit) {
            av_packet_unref(p);
            if (limit < s->count && s->key[s->parts[limit].begin].time <= high - s->skew) break;
            continue;
        }
        Part *t = &s->parts[ix];
        // The complete first pass measured the worst reorder/interleave.
        // A packet from an earlier part cannot turn up beyond that point.
        while (close_index < ix && s->key[s->parts[close_index].end].time <= high - s->skew) {
            Part *old = &s->parts[close_index++];
            if (!old->mux) return problem(s, "分段缺少视频");
            if (close_part(s, old)) return -1;
        }
        if (!t->mux && start_part(s, in, ix)) return -1;
        int64_t shift = av_rescale_q(s->key[t->begin].time, AV_TIME_BASE_Q, base);
        if (shift < -MAX_TIME || shift > MAX_TIME || p->pts < -MAX_TIME || p->pts > MAX_TIME ||
            (p->dts != AV_NOPTS_VALUE && (p->dts < -MAX_TIME || p->dts > MAX_TIME)))
            return problem(s, "时间戳超出安全范围");
        p->pts -= shift;
        if (p->dts != AV_NOPTS_VALUE) p->dts -= shift;
        p->stream_index = s->map[id];
        av_packet_rescale_ts(p, base, t->mux->streams[p->stream_index]->time_base);
        p->pos = -1;
        bytes += p->size;
        if (av_interleaved_write_frame(t->mux, p) < 0 || t->mux->pb->error < 0)
            return problem(s, "分段写入失败，请检查存储空间与时间戳");
        if (!(seq % 64)) {
            int fraction = s->round ? 3 : 35;
            int base_progress = s->round ? FFMIN(75, 65 + 3 * (s->round - 1)) : 30;
            if (tick(s, base_progress + (int)av_rescale(FFMIN(s->copied + bytes, s->pending),
                                                        fraction, s->pending))) return -1;
        }
    }
    if ((code < 0 && code != AVERROR_EOF) || in->pb->error < 0 ||
        (!first && limit == s->count && bytes != s->bytes))
        return problem(s, "原片读取不完整，已停止拆分");
    for (; close_index < limit; ++close_index) {
        Part *t = &s->parts[close_index];
        if (!t->mux) return problem(s, "分段缺少视频");
        if (close_part(s, t)) return -1;
    }
    s->copied += bytes;
    return tick(s, s->round ? FFMIN(78, 65 + 3 * s->round) : s->percent);
}

static int write_parts(Split *s, AVFormatContext **in) {
    // Keep one source open per sequential run of adjacent missing ranges.
    s->pending = s->copied = 0;
    for (int i = 0; i < s->count; ++i) {
        Part *t = &s->parts[i];
        if (!t->created) s->pending += s->key[t->end].bytes - s->key[t->begin].bytes;
    }
    s->pending = FFMAX(s->pending, 1);
    int i = 0;
    while (i < s->count) {
        if (s->parts[i].created) { ++i; continue; }
        int first = i;
        while (i < s->count && !s->parts[i].created) ++i;
        avformat_close_input(in);
        if (open_movie(s, in, s->source)) return -1;
        int result = write_range(s, *in, first, i, 1);
        if (result == 1) {
            // Seeking is optional. A failed seek may leave the demuxer in
            // an undefined state; reopen it before sequential fallback.
            avformat_close_input(in);
            if (open_movie(s, in, s->source)) return -1;
            result = write_range(s, *in, first, i, 0);
        }
        if (result) return -1;
    }
    if (!*in && open_movie(s, in, s->source)) return -1;
    return tick(s, 65);
}


static int preserve_display_data(const AVCodecParameters *a, const AVCodecParameters *b) {
    const enum AVPacketSideDataType types[] = {AV_PKT_DATA_DISPLAYMATRIX,
        AV_PKT_DATA_MASTERING_DISPLAY_METADATA, AV_PKT_DATA_CONTENT_LIGHT_LEVEL,
        AV_PKT_DATA_DOVI_CONF, AV_PKT_DATA_STEREO3D};
    for (size_t n = 0; n < sizeof(types) / sizeof(*types); ++n) {
        const AVPacketSideData *x = av_packet_side_data_get(a->coded_side_data, a->nb_coded_side_data, types[n]);
        if (!x) continue;
        const AVPacketSideData *y = av_packet_side_data_get(b->coded_side_data, b->nb_coded_side_data, types[n]);
        if (!y || x->size != y->size || (x->size && memcmp(x->data, y->data, x->size))) return -1;
    }
    return 0;
}

static int validate_tracks(Split *s, AVFormatContext *src, AVFormatContext *out) {
    for (int i = 0; i < s->tracks; ++i) {
        int j = s->map[i];
        if (j < 0) continue;
        if (j >= (int)out->nb_streams) return problem(s, "分段缺少原轨道");
        AVCodecParameters *a = src->streams[i]->codecpar, *b = out->streams[j]->codecpar;
        if (a->codec_type != b->codec_type || a->codec_id != b->codec_id ||
            a->width != b->width || a->height != b->height || a->format != b->format ||
            (a->codec_type == AVMEDIA_TYPE_VIDEO && preserve_display_data(a, b)) ||
            a->ch_layout.nb_channels != b->ch_layout.nb_channels || a->sample_rate != b->sample_rate ||
            a->color_primaries != b->color_primaries || a->color_trc != b->color_trc ||
            a->color_space != b->color_space || a->color_range != b->color_range ||
            (a->codec_type == AVMEDIA_TYPE_ATTACHMENT && (a->extradata_size != b->extradata_size ||
             (a->extradata_size && memcmp(a->extradata, b->extradata, a->extradata_size)))))
            return problem(s, "分段轨道、色彩或附件发生变化");
    }
    return 0;
}

static int confirm(Split *s, AVFormatContext *src, AVFormatContext *out, int *inverse,
                   int64_t *bytes) {
    int code, started = 0;
    unsigned n = 0;
    AVPacket *p = s->pkt;
    while ((code = av_read_frame(out, p)) >= 0) {
        if (p->stream_index < 0 || p->stream_index >= TRACKS)
            return problem(s, "分段包含意外轨道");
        int id = inverse[p->stream_index];
        if (id >= 0 && !blank_cue(out->streams[p->stream_index], p)) {
            if (id == s->video && !started) {
                if (!(p->flags & AV_PKT_FLAG_KEY)) return problem(s, "分段未从关键帧开始");
                started = 1;
            }
            if (digest(s->after[id], p) || *bytes > INT64_MAX - p->size)
                return problem(s, "拆分后出现损坏的媒体包");
            *bytes += p->size;
        }
        av_packet_unref(p);
        if (!(++n % 64) && tick(s, 78 + (int)av_rescale(FFMIN(*bytes, s->bytes), 21, s->bytes))) return -1;
    }
    if (!started || code != AVERROR_EOF || out->pb->error < 0)
        return problem(s, "分段读取或首帧校验失败");
    return validate_tracks(s, src, out);
}

/* Check all cut limits before reading back the complete result. Recheck only
 * new ranges during subdivision; do not keep hashing an unchanged prefix. */
static int inspect_parts(Split *s) {
    int retry = 0;
    for (int i = 0; i < s->count; ++i) {
        Part *t = &s->parts[i];
        if (t->checked) continue;
        char *path = stage_name(s, t, t->ready ? "ready" : "work");
        if (!path) return problem(s, "文件名分配失败");
        AVFormatContext *out = NULL;
        int code = open_movie(s, &out, path);
        av_free(path);
        if (code) { s->rejected = 1; return -1; }
        int64_t size = avio_size(out->pb), duration = out->duration;
        if (out->nb_chapters != t->chapter_count) code = problem(s, "分段章节数不匹配");
        else if (size != t->written || duration <= 0) code = problem(s, "无法核对分段的实际体积及时长");
        else if ((s->cap && size >= s->cap) || (s->us && duration > s->us)) {
            if (t->end - t->begin <= 1) code = problem(s, "单个独立关键帧区间已超过限制，请提高大小或时长上限");
            t->written = -1;
            ++retry;
        } else t->checked = 1;
        avformat_close_input(&out);
        if (code) { s->rejected = 1; return -1; }
        if (tick(s, s->percent)) return -1;
    }
    return retry;
}

static int verify(Split *s, AVFormatContext *src) {
    int inverse[TRACKS];
    int64_t bytes = 0;
    for (int i = 0; i < TRACKS; ++i) inverse[i] = -1;
    for (int i = 0; i < s->tracks; ++i) {
        if (s->map[i] < 0) continue;
        inverse[s->map[i]] = i;
        av_sha_init(s->after[i], 256);
    }
    for (int i = 0; i < s->count; ++i) {
        Part *t = &s->parts[i];
        char *path = stage_name(s, t, t->ready ? "ready" : "work");
        if (!path) return problem(s, "文件名分配失败");
        AVFormatContext *out = NULL;
        int code = open_movie(s, &out, path);
        av_free(path);
        if (!code) {
            if (out->nb_chapters != t->chapter_count || avio_size(out->pb) != t->written ||
                out->duration <= 0 || (s->cap && t->written >= s->cap) ||
                (s->us && out->duration > s->us)) code = problem(s, "分段在校验时发生变化");
            else code = confirm(s, src, out, inverse, &bytes);
        }
        avformat_close_input(&out);
        if (code) { if (!s->cancelled) s->rejected = 1; return -1; }
        if (tick(s, s->percent)) return -1;
    }
    for (int i = 0; i < s->tracks; ++i) {
        if (s->map[i] < 0) continue;
        uint8_t b[32];
        av_sha_final(s->after[i], b);
        if (memcmp(s->expected[i], b, 32)) {
            s->rejected = 1;
            return problem(s, "分段的媒体包内容或顺序不符，已停止交付");
        }
    }
    return tick(s, 99);
}

static int refine(Split *s, int extra) {
    int n = s->count + extra;
    if (n > PARTS) return problem(s, "分段超过 10000 个，请提高上限");
    // Readers and muxers are all closed. First release oversized files, then
    // expand in place from the tail so that indexes may change without I/O.
    for (int i = 0; i < s->count; ++i) {
        Part *t = &s->parts[i];
        if (t->written >= 0 || !t->created) continue;
        if (s->checkpoint) {
            char *marker = stage_name(s, t, "divide");
            int fd = marker ? fs_new(marker) : -1;
            av_free(marker);
            if (fd < 0 || fs_close(fd)) return problem(s, "无法记录拆分切点");
        }
        if (forget_stage(s, t)) return -1;
    }
    int next = n;
    for (int i = s->count - 1; i >= 0; --i) {
        Part old = s->parts[i];
        if (old.written < 0) {
            int mid = old.begin + (old.end - old.begin) / 2;
            s->parts[--next] = (Part){ .begin=mid, .end=old.end, .fd=-1 };
            s->parts[--next] = (Part){ .begin=old.begin, .end=mid, .fd=-1 };
        } else s->parts[--next] = old;
    }
    s->count = n;
    return 0;
}

/* The app owns the private checkpoint directory. Do not follow links or
 * consume unrelated files. The range key incorporates the input packet
 * hashes and timing, metadata and exact split limits, not just a path. */
#ifdef _WIN32
static int64_t stage_size(const char *name) {
    struct _stat64 st;
    if (!name) return -2;
    if (_stat64(name, &st)) return errno == ENOENT ? -1 : -2;
    if (GetFileAttributesA(name) & FILE_ATTRIBUTE_REPARSE_POINT) return -2;
    return (st.st_mode & _S_IFMT) == _S_IFREG ? st.st_size : -2;
}
#else
static int64_t stage_size(const char *name) {
    struct stat st;
    if (!name) return -2;
    if (lstat(name, &st)) return errno == ENOENT ? -1 : -2;
    return S_ISREG(st.st_mode) ? st.st_size : -2;
}
#endif

static int restore(Split *s, AVFormatContext *in) {
    for (;;) {
        int splits = 0;
        for (int i = 0; i < s->count; ++i) {
            Part *t = &s->parts[i];
            if (t->created || t->visited) continue;
            t->visited = 1;
            char *part = stage_name(s, t, "ready");
            char *marker = stage_name(s, t, "divide");
            char *partial = stage_name(s, t, "work");
            int64_t size = stage_size(part), cut = stage_size(marker), stale = stage_size(partial);
            int invalid = size < -1 || cut < -1 || cut > 0 || stale < -1;
            if (!invalid && stale >= 0 && fs_unlink(partial)) invalid = 1;
            if (!invalid && size >= 0 && (cut == 0 || !size)) {
                if (fs_unlink(part)) invalid = 1;
                size = -1;
            }
            av_free(part);
            av_free(marker);
            av_free(partial);
            if (invalid) return problem(s, "拆分断点目录无效，请重新开始任务");
            if (cut == 0) {
                if (t->end - t->begin < 2) return problem(s, "拆分断点切点无效");
                t->written = -1;
                ++splits;
            } else if (size > 0) {
                t->created = t->ready = 1;
                t->written = size;
                int64_t start = s->key[t->begin].time, end = s->key[t->end].time;
                for (unsigned j = 0; j < in->nb_chapters; ++j) {
                    AVChapter *chapter = in->chapters[j];
                    if (micros(chapter->start, chapter->time_base) < end &&
                        micros(chapter->end, chapter->time_base) > start) ++t->chapter_count;
                }
            }
            if (tick(s, s->percent)) return -1;
        }
        if (!splits) return 0;
        if (refine(s, splits)) return -1;
    }
}

static int identify(Split *s, AVFormatContext *in) {
    struct AVSHA *sha = s->identity_sha = av_sha_alloc();
    if (!sha) return problem(s, "无法分配拆分断点摘要");
    av_sha_init(sha, 256);
    int64_t params[] = {s->file_size, s->tracks, s->us, s->cap, in->nb_chapters};
    av_sha_update(sha, (const uint8_t *)params, sizeof(params));
    for (int i = 0; i < s->tracks; ++i) {
        AVStream *st = in->streams[i];
        AVCodecParameters *par = st->codecpar;
        int64_t fields[] = {st->time_base.num, st->time_base.den, st->disposition, par->codec_type,
                            par->codec_id, par->width, par->height, par->sample_rate, par->extradata_size};
        av_sha_update(sha, (const uint8_t *)fields, sizeof(fields));
        if (par->extradata_size > 0) av_sha_update(sha, par->extradata, par->extradata_size);
    }
    for (unsigned i = 0; i < in->nb_chapters; ++i) {
        AVChapter *c = in->chapters[i];
        int64_t fields[] = {c->id, c->time_base.num, c->time_base.den, c->start, c->end};
        av_sha_update(sha, (const uint8_t *)fields, sizeof(fields));
    }
    for (int64_t i = -1; i < s->tracks + (int64_t)in->nb_chapters; ++i) {
        AVDictionary *meta = i < 0 ? in->metadata : i < s->tracks ? in->streams[i]->metadata :
                             in->chapters[i - s->tracks]->metadata;
        const AVDictionaryEntry *entry = NULL;
        while ((entry = av_dict_iterate(meta, entry))) {
            av_sha_update(sha, (const uint8_t *)entry->key, strlen(entry->key) + 1);
            av_sha_update(sha, (const uint8_t *)entry->value, strlen(entry->value) + 1);
        }
        av_sha_update(sha, (const uint8_t *)"", 1);
    }
    return 0;
}

static int perform(Split *s) {
    const char *dot = strrchr(s->source, '.');
    const char *types[] = {"mkv", "webm", "mp4", "mov", "m4v"};
    for (int i = 0; dot && i < 5; ++i) if (!av_strcasecmp(dot + 1, types[i])) {
        s->ext = types[i];
        s->format = i == 0 ? "matroska" : i == 1 ? "webm" : i == 3 ? "mov" : "mp4";
        s->demux = i < 2 ? "matroska" : "mov";
    }
    if (!s->ext) return problem(s, "拆分支持 MKV、WebM、MP4、MOV 和 M4V");
    if (s->cap < 0 || s->us < 0 || (!s->cap && !s->us)) return problem(s, "请填写有效上限");
    s->pkt = av_packet_alloc();
    s->parts = av_calloc(PARTS, sizeof(Part));
    if (!s->pkt || !s->parts) return problem(s, "分段缓冲区分配失败");
    AVFormatContext *in = NULL;
    if (tick(s, 0) || open_movie(s, &in, s->source)) return -1;
    s->file_size = avio_size(in->pb);
    int status = s->file_size <= 0 || s->cap >= s->file_size ?
                 problem(s, "每段大小上限必须严格小于原片大小") : setup_tracks(s, in);
    if (!status && s->checkpoint) status = identify(s, in);
    if (!status) status = scan(s, in);
    if (!status) status = choose(s);
    if (!status && s->checkpoint) status = restore(s, in);
    while (!status) {
        if (write_parts(s, &in)) { status = -1; break; }
        int extra = inspect_parts(s);
        if (!extra) {
            if (tick(s, 78) || verify(s, in) || publish(s)) status = -1;
            break;
        }
        ++s->round;
        if (extra < 0 || refine(s, extra)) status = -1;
    }
    avformat_close_input(&in);
    return status ? -1 : s->count;
}

int fs_split(const char *input, const char *folder, int64_t cap, int64_t us, FSSplitProgress progress,
             void *context, char *error, int capacity) {
    return fs_split_resume(input, folder, NULL, cap, us, progress, context, error, capacity);
}

int fs_split_resume(const char *input, const char *folder, const char *checkpoint, int64_t cap, int64_t us,
                    FSSplitProgress progress, void *context, char *error, int capacity) {
    if (!input || !*input || !folder || !*folder || !error || capacity < 1) return -1;
    *error = 0;
    if (checkpoint && (!*checkpoint || !strcmp(folder, checkpoint))) return -1;
    Split s = { .source=input, .folder=folder, .checkpoint=checkpoint, .cap=cap, .us=us, .callback=progress,
                .context=context, .error=error, .capacity=capacity };
    int result = perform(&s);
    if (clean_parts(&s, result < 0) && result > 0) {
        clean_parts(&s, 1);
        result = -1;
    }
    av_free(s.identity_sha);
    av_packet_free(&s.pkt);
    for (int i = 0; i < TRACKS; ++i) {
        av_free(s.before[i]);
        av_free(s.after[i]);
    }
    av_free(s.parts);
    av_free(s.key);
    av_free(s.sub);
    return result;
}
#endif
