/*
 * Native Matroska <-> hardware encoder bridge. No decoded pixels pass here.
 * All inputs are seekable local files. Only compressed video samples are
 * staged; untouched Matroska blocks are copied directly from the source.
 */
#ifndef _WIN32
#define _FILE_OFFSET_BITS 64
#define _POSIX_C_SOURCE 200809L
#endif
/* The Windows test host uses MinGW. This pure-C boundary has no C++
 * destructors or exception handlers to unwind. Avoid SEH frame recovery on
 * optimized MinGW x64 builds when rejecting an invalid file. */
#if defined(__MINGW64__) && defined(__x86_64__) && !defined(__USE_MINGW_SETJMP_NON_SEH)
#define __USE_MINGW_SETJMP_NON_SEH 1
#endif
#include "FSBridge.h"
#include <stdio.h>
#include <stdlib.h>
#include <stdint.h>
#include <string.h>
#include <setjmp.h>
#include <math.h>
#include <limits.h>
#include <errno.h>
#ifdef _WIN32
#define fseeko _fseeki64
#define ftello _ftelli64
#endif

typedef unsigned char Byte;
typedef int64_t I;
typedef uint32_t U;
typedef uint64_t W;
typedef struct {
    U id;
    I start, body, end;
} Box;
enum { NTRACKS = 64, NAUDIO = 32, MAX_SAMPLES = 2000000, SCALE = 90000 };
#define INFO 0x1549A966
#define TRACKS 0x1654AE6B
#define CLUSTER 0x1F43B675
#define CUES 0x1C53BB6B
#define TAGS 0x1254C367
#define SEEK 0x114D9B74
#define CHAPTERS 0x1043A770
#define ATTACH 0x1941A469
#define FOUR(s) ((U)(s)[0] << 24 | (U)(s)[1] << 16 | (U)(s)[2] << 8 | (U)(s)[3])
#define LEN(b) ((b).end - (b).body)
#define MAX_CONFIG (4 * 1024 * 1024)
typedef struct {
    FILE *fp;
    I end, base;
    size_t cached;
    Byte data[65536];
} Input;
typedef struct {
    I offset;
    U size, key;
} Sample;
typedef struct {
    Input in;
    Sample *samples;
    U count, index, skip, tail, scale;
    Box config, table;
    I bytes;
} Media;
typedef struct {
    Box entry, priv;
    I id, bytes, rate, channels, depth, def, first, defaultNS, delay;
    W uid;
    int type, pcm, audio, drop, hasFirst;
    U audioCodec, blockSamples;
    char codec[96];
    Media replacement;
} Track;
typedef struct {
    I time, pos, rel;
} Cue;
typedef struct {
    I time;
    U size, key;
} Frame;
typedef struct {
    jmp_buf stop;
    char *err;
    int errlen;
    const char *folder, *target;
    char path[4096];
    Input source;
    FILE *out;
    Box segment, tracks, info;
    Track lane[NTRACKS], *video, *audio[NAUDIO];
    int lanes, audios, mode, selected, hevc, nalu;
    I scale, clusterTime, duration, audioBytes, clusterBody, base, seq, width, height;
    U matrix, transfer, primaries, range;
    Byte mdcv[24], clli[4];
    int master, light;
    Frame *frames;
    I *pts;
    U count, alloc, reorder;
    Byte *tmp;
    Cue *cues;
    U ncues, cuecap;
    I seekPos[6], seekAt[6];
    size_t allocated;
} Job;
enum { EXTRACT, PCM, REMUX };

static _Noreturn void fail(Job *j, const char *message) {
    if (j->err && j->errlen > 0)
        snprintf(j->err, (size_t)j->errlen, "%s", message);
    longjmp(j->stop, 1);
}
#define require(x, m)                                                                                        \
    do {                                                                                                     \
        if (!(x))                                                                                            \
            fail(j, m);                                                                                      \
    } while (0)
#define valid(x) require(x, "MKV/MP4 文件结构、时间轴或样本索引无效")
static void *grow(Job *j, void *p, size_t old, size_t n) {
    valid(n >= old && n - old <= (size_t)(192 * 1024 * 1024) - j->allocated);
    void *result = realloc(p, n);
    require(result, "媒体索引内存不足");
    j->allocated += n - old;
    return result;
}
static W be(const Byte *src, int n) {
    W x = 0;
    while (n--)
        x = (x << 8) | *src++;
    return x;
}
static void put(Byte *dst, int n, W x) {
    while (n) {
        dst[--n] = (Byte)x;
        x >>= 8;
    }
}
static void openIn(Job *j, Input *r, const char *file) {
    r->fp = fopen(file, "rb");
    require(r->fp && !fseeko(r->fp, 0, SEEK_END) && (r->end = ftello(r->fp)) > 0 && r->end < ((I)1 << 52),
            "无法读取本地媒体文件");
}
static int exists(Job *j, const char *p) {
    FILE *f = fopen(p, "rb");
    if (f) {
        fclose(f);
        return 1;
    }
    require(errno == ENOENT, "无法检查临时音轨文件");
    return 0;
}
static const char *path(Job *j, int n, const char *name) {
    int k = n < 0 ? snprintf(j->path, sizeof(j->path), "%s/%s", j->folder, name)
                  : snprintf(j->path, sizeof(j->path), "%s/%d.%s", j->folder, n, name);
    valid(k > 0 && (size_t)k < sizeof(j->path));
    return j->path;
}
static void openOut(Job *j, const char *name) {
    j->out = fopen(name, "wbx");
    require(j->out, "无法创建新文件，请检查剩余空间和目标路径");
    j->target = name;
}
static void closeOut(Job *j) {
    int ret = fclose(j->out);
    j->out = NULL;
    require(ret == 0, "写入失败，请检查剩余空间");
    j->target = NULL;
}
static const Byte *data(Job *j, Input *r, I at, I n) {
    valid(at >= 0 && n > 0 && n <= (I)sizeof(r->data) && at <= r->end - n);
    if (at < r->base || at + n > r->base + (I)r->cached) {
        if (at != r->base + (I)r->cached || !r->cached)
            require(!fseeko(r->fp, at, SEEK_SET), "媒体文件定位失败");
        r->base = at;
        r->cached = fread(r->data, 1, sizeof(r->data), r->fp);
        require((I)r->cached >= n, "媒体文件读取失败");
    }
    return r->data + (at - r->base);
}
static W num(Job *j, Input *r, I at, int n) {
    valid(n > 0 && n <= 8);
    return be(data(j, r, at, n), n);
}
static I here(Job *j) {
    I p = ftello(j->out);
    require(p >= 0, "无法读取写入进度");
    return p;
}
static void jump(Job *j, I p) {
    require(!fseeko(j->out, p, SEEK_SET), "写入媒体索引失败");
}
static void writeBytes(Job *j, const void *b, I n) {
    valid(n >= 0 && n <= INT_MAX);
    require(fwrite(b, 1, (size_t)n, j->out) == (size_t)n, "写入失败，请检查剩余空间");
}
static void writeNum(Job *j, int n, W v) {
    Byte b[8];
    valid(n > 0 && n <= 8);
    put(b, n, v);
    writeBytes(j, b, n);
}
static void copy(Job *j, Input *r, I at, I n) {
    valid(at >= 0 && n >= 0 && at <= r->end - n);
    while (n) {
        const Byte *b = data(j, r, at, 1);
        I avail = r->base + (I)r->cached - at, k = n < avail ? n : avail;
        writeBytes(j, b, k);
        n -= k;
        at += k;
    }
}
static void cloneBox(Job *j, Box b) {
    copy(j, &j->source, b.start, b.end - b.start);
}
static W vint(Job *j, I *at, I end, int id) {
    valid(*at < end);
    U first = (U)num(j, &j->source, *at, 1), mask = 128;
    int n = 1;
    while (mask && !(first & mask)) {
        n++;
        mask >>= 1;
    }
    valid(n <= (id ? 4 : 8) && end - *at >= n);
    W value = num(j, &j->source, *at, n);
    *at += n;
    if (id)
        return value;
    W max = ((W)1 << (7 * n)) - 1;
    value &= max;
    return value == max ? UINT64_MAX : value;
}
static Box element(Job *j, I start, I end) {
    I p = start;
    U kind = (U)vint(j, &p, end, 1);
    W size = vint(j, &p, end, 0);
    if (size == UINT64_MAX) {
        require(kind == 0x18538067, "不支持未知长度的 MKV 分块");
        size = (W)(end - p);
    }
    valid(size <= (W)(end - p));
    return (Box){kind, start, p, p + (I)size};
}
#define FOR_CHILD(item, parent)                                                                              \
    for (Box item = {0, (parent).body, 0, 0};                                                                \
         item.start < (parent).end && ((item = element(j, item.start, (parent).end)), 1);                    \
         item.start = item.end)
static Box child(Job *j, Box parent, U id) {
    FOR_CHILD(b, parent) if (b.id == id) return b;
    return (Box){0};
}
static W uintBox(Job *j, Box b) {
    valid(LEN(b) > 0 && LEN(b) <= 8);
    return num(j, &j->source, b.body, (int)LEN(b));
}
static I scalar(Job *j, Box b) {
    W x = uintBox(j, b);
    valid(x <= INT64_MAX);
    return (I)x;
}
static double realBox(Job *j, Box b) {
    W bits = uintBox(j, b);
    double f;
    if (LEN(b) == 4) {
        U u = (U)bits;
        float v;
        memcpy(&v, &u, 4);
        f = v;
    } else {
        valid(LEN(b) == 8);
        memcpy(&f, &bits, 8);
    }
    valid(isfinite(f) && f >= 0 && f < 1e15);
    return f;
}
static int width(W v) {
    int n = 1;
    while (v > 255) {
        n++;
        v >>= 8;
    }
    return n;
}
static void ebHeader(Job *j, U kind, W len) {
    writeNum(j, width(kind), kind);
    int n = 1;
    while (n < 8 && len >= ((W)1 << (7 * n)) - 1)
        n++;
    valid(len < ((W)1 << 56) - 1);
    writeNum(j, n, len | ((W)1 << (7 * n)));
}
static void ebUint(Job *j, U kind, W v) {
    int n = width(v);
    ebHeader(j, kind, n);
    writeNum(j, n, v);
}
static I ebBegin(Job *j, U kind) {
    writeNum(j, width(kind), kind);
    I p = here(j);
    writeNum(j, 8, 0);
    return p;
}
static void ebEnd(Job *j, I at) {
    I p = here(j);
    valid(p >= at + 8 && p - at < ((I)1 << 56));
    jump(j, at);
    writeNum(j, 8, ((W)1 << 56) | (W)(p - at - 8));
    jump(j, p);
}
static I atom(Job *j, const char *tag) {
    I p = here(j);
    writeNum(j, 4, 0);
    writeBytes(j, tag, 4);
    return p;
}
static void seal(Job *j, I at) {
    I p = here(j);
    valid(p >= at && p - at <= UINT32_MAX);
    jump(j, at);
    writeNum(j, 4, p - at);
    jump(j, p);
}
static void zeros(Job *j, int n) {
    static const Byte z[64] = {0};
    valid(n <= 64);
    writeBytes(j, z, n);
}
static void word(Job *j, W n) {
    valid(n <= UINT32_MAX);
    writeNum(j, 4, n);
}
static I full(Job *j, const char *tag, U flags) {
    I p = atom(j, tag);
    word(j, flags);
    return p;
}
static void matrix(Job *j) {
    word(j, 65536);
    zeros(j, 12);
    word(j, 65536);
    zeros(j, 12);
    word(j, 0x40000000);
}

/* ST 2086 and Content Light Level carry identical fields in the HEVC
 * bitstream and in MP4 mdcv/clli. Reject inconsistent or changing metadata. */
static void hdrValue(Job *j, U kind, const Byte *b, size_t n) {
    int *present = kind == 137 ? &j->master : &j->light;
    Byte *dst = kind == 137 ? j->mdcv : j->clli;
    require(n == (kind == 137 ? 24 : 4) && (!*present || !memcmp(dst, b, n)),
            "HDR10 静态元数据损坏或发生变化");
    memcpy(dst, b, n);
    *present = 1;
}
static void colour(Job *j, Box parent) {
    Byte hdr[24] = {0}, clli[4] = {0};
    int mask = 0, lights = 0;
    FOR_CHILD(b, parent) {
        if (b.id == 0x55D0) {
            FOR_CHILD(c, b) if (c.id >= 0x55D1 && c.id <= 0x55DA) {
                int field = (int)c.id - 0x55D1;
                double value = realBox(j, c);
                /* Matroska R,G,B,W. HEVC G,B,R,W. */
                static const Byte off[] = {8, 10, 0, 2, 4, 6, 12, 14, 16, 20};
                valid(value <= (field < 8 ? 1 : 400000));
                put(hdr + off[field], field < 8 ? 2 : 4, (W)llround(value * (field < 8 ? 50000 : 10000)));
                mask |= 1 << field;
            }
        } else if (b.id == 0x55BC || b.id == 0x55BD) {
            I x = scalar(j, b);
            valid(x <= 65535);
            lights = 1;
            put(clli + (b.id == 0x55BC ? 0 : 2), 2, x);
        } else if (b.id == 0x55B1 || b.id == 0x55B9 || b.id == 0x55BA || b.id == 0x55BB) {
            W value = uintBox(j, b);
            valid(value <= 65535);
            if (b.id == 0x55B1)
                j->matrix = (U)value;
            if (b.id == 0x55B9)
                j->range = (U)value;
            if (b.id == 0x55BA)
                j->transfer = (U)value;
            if (b.id == 0x55BB)
                j->primaries = (U)value;
        }
    }
    if (mask == 1023)
        hdrValue(j, 137, hdr, 24);
    if (lights)
        hdrValue(j, 144, clli, 4);
}
static void sei(Job *j, Input *r, I pos, I n) {
    if (!j->hevc || n < 2)
        return;
    U type = ((U)num(j, r, pos, 1) >> 1) & 63;
    require(type != 62 && type != 63, "检测到额外 HEVC 增强层，无法安全重编码");
    if (type != 39 && type != 40)
        return;
    valid(n <= MAX_CONFIG);
    if (!j->tmp)
        j->tmp = grow(j, NULL, 0, MAX_CONFIG);
    Byte *s = j->tmp;
    size_t size = 0;
    int z = 0;
    for (I i = 2; i < n; i++) {
        Byte b = (Byte)num(j, r, pos + i, 1);
        if (z == 2 && b == 3) {
            z = 0;
            continue;
        }
        s[size++] = b;
        z = b == 0 ? z + 1 : 0;
    }
    size_t i = 0;
    while (i + 1 < size) {
        size_t id = 0, len = 0;
        do {
            valid(i < size);
            id += s[i];
        } while (s[i++] == 255);
        do {
            valid(i < size);
            len += s[i];
        } while (s[i++] == 255);
        valid(len <= size - i);
        if (id == 137 || id == 144)
            hdrValue(j, (U)id, s + i, len);
        if (id == 4 && len >= 6 && s[i] == 0xb5 && s[i + 1] == 0 && s[i + 2] == 0x3c)
            fail(j, "不支持 HDR10+ 动态元数据，原片已保留");
        i += len;
    }
}
static void hevcConfig(Job *j, Input *r, Box b) {
    valid(LEN(b) >= 23 && LEN(b) <= MAX_CONFIG);
    I p = b.body + 23;
    U arrays = (U)num(j, r, p - 1, 1);
    while (arrays--) {
        valid(b.end - p >= 3);
        U count = (U)num(j, r, p + 1, 2);
        p += 3;
        while (count--) {
            valid(b.end - p >= 2);
            I n = (I)num(j, r, p, 2);
            p += 2;
            valid(n >= 2 && n <= b.end - p);
            sei(j, r, p, n);
            p += n;
        }
    }
    valid(p == b.end);
}
static void videoSEI(Job *j, Input *r, I pos, I size, int nalWidth) {
    if (!j->hevc)
        return;
    I end = pos + size;
    while (pos < end) {
        valid(end - pos >= nalWidth);
        I n = (I)num(j, r, pos, nalWidth);
        pos += nalWidth;
        valid(n >= 2 && n <= end - pos);
        sei(j, r, pos, n);
        pos += n;
    }
}
static void parseTrack(Job *j, Box entry) {
    require(j->lanes < NTRACKS, "MKV 轨道过多");
    Track *t = &j->lane[j->lanes++];
    t->entry = entry;
    t->def = 1;
    t->audio = -1;
    t->channels = 1;
    t->rate = 8000;
    FOR_CHILD(b, entry) {
        switch (b.id) {
        case 0xD7:
            t->id = scalar(j, b);
            break;
        case 0x73C5:
            t->uid = uintBox(j, b);
            break;
        case 0x83:
            valid(LEN(b) == 1);
            t->type = (int)scalar(j, b);
            break;
        case 0x88:
            t->def = scalar(j, b);
            break;
        case 0x23E383:
            t->defaultNS = scalar(j, b);
            break;
        case 0x56AA:
            t->delay = scalar(j, b);
            break;
        case 0x63A2:
            t->priv = b;
            break;
        case 0x86:
            valid(LEN(b) > 0 && LEN(b) < (I)sizeof(t->codec));
            memcpy(t->codec, data(j, &j->source, b.body, LEN(b)), (size_t)LEN(b));
            break;
        case 0x6D80:
        case 0x23314F:
        case 0x537F:
        case 0x41E4:
            fail(j, "不支持加密、压缩或扩展时间轴的 MKV 轨道");
        case 0xE1:
            FOR_CHILD(c, b) {
                if (c.id == 0xB5)
                    t->rate = llround(realBox(j, c));
                if (c.id == 0x9F)
                    t->channels = scalar(j, c);
                if (c.id == 0x6264)
                    t->depth = scalar(j, c);
            }
            break;
        case 0xE0:
            FOR_CHILD(c, b) {
                if (c.id == 0xB0)
                    j->width = scalar(j, c);
                if (c.id == 0xBA)
                    j->height = scalar(j, c);
                if (c.id == 0x55B0)
                    colour(j, c);
                require(c.id != 0x53C0 || !scalar(j, c), "无法保留带透明通道的 MKV 视频");
            }
            break;
        }
    }
    valid(t->id > 0 && t->id < 16383 && t->type > 0 && t->codec[0] && t->def <= 1);
    for (int i = 0; i < j->lanes - 1; i++)
        valid(j->lane[i].id != t->id);
    if (t->type == 1) {
        require(!j->video, "MKV 压缩需要恰好一条视频轨");
        j->video = t;
        j->hevc = !strcmp(t->codec, "V_MPEGH/ISO/HEVC");
        require(j->hevc || !strcmp(t->codec, "V_MPEG4/ISO/AVC"), "MKV 暂时只支持 HEVC 或 H.264 视频");
        valid(j->width > 0 && j->width <= 65535 && j->height > 0 && j->height <= 65535 &&
              LEN(t->priv) >= (j->hevc ? 23 : 7) && LEN(t->priv) <= MAX_CONFIG &&
              num(j, &j->source, t->priv.body, 1) == 1 && t->defaultNS <= 100000000000LL && !t->delay);
        if (j->hevc)
            hevcConfig(j, &j->source, t->priv);
        j->nalu = 1 + (int)(num(j, &j->source, t->priv.body + (j->hevc ? 21 : 4), 1) & 3);
    } else if (t->type == 2) {
        require(j->audios < NAUDIO && t->channels > 0 && t->channels <= 128 && t->rate > 0 &&
                    t->rate <= 1536000,
                "MKV 音频轨道数、采样率或声道数超出支持范围");
        t->audio = j->audios;
        t->pcm = !strcmp(t->codec, "A_PCM/FLOAT/IEEE") && t->depth == 32 && !t->delay;
        j->audio[j->audios++] = t;
    }
}
static void readHeader(Job *j) {
    Box h = element(j, 0, j->source.end);
    require(h.id == 0x1A45DFA3, "无法识别 MKV 文件头");
    I start = h.end;
    for (;;) {
        j->segment = element(j, start, j->source.end);
        if (j->segment.id != 0xEC)
            break;
        start = j->segment.end;
    }
    require(j->segment.id == 0x18538067 && j->segment.end == j->source.end, "不支持多段链接的 MKV");
    j->scale = 1000000;
    j->matrix = j->primaries = j->transfer = 2;
    FOR_CHILD(b, j->segment) {
        if (b.id == INFO) {
            valid(!j->info.id);
            j->info = b;
            Box tick = child(j, b, 0x2AD7B1);
            if (tick.id)
                j->scale = scalar(j, tick);
            valid(j->scale > 0 && j->scale <= 1000000000);
            Box duration = child(j, b, 0x4489);
            if (duration.id) {
                double ms = realBox(j, duration) * j->scale / 1e6;
                valid(ms < 1e12);
                j->duration = llround(ms);
            }
        } else if (b.id == TRACKS) {
            valid(!j->tracks.id);
            j->tracks = b;
            FOR_CHILD(e, b) if (e.id == 0xAE) parseTrack(j, e);
        }
    }
    require(j->info.id && j->video, "未找到受支持的 MKV 视频轨");
}
static Track *findTrack(Job *j, W id) {
    for (int i = 0; i < j->lanes; i++)
        if ((W)j->lane[i].id == id)
            return &j->lane[i];
    fail(j, "MKV 分块引用未知轨道");
    return NULL;
}
static void addFrame(Job *j, I pts, I size, int key) {
    valid(pts >= 0 && size > 0 && size <= UINT32_MAX && j->count < MAX_SAMPLES);
    if (j->alloc == j->count) {
        U next = j->alloc ? j->alloc * 2 : 1024;
        j->frames = grow(j, j->frames, sizeof(Frame) * j->alloc, sizeof(Frame) * next);
        j->alloc = next;
    }
    j->frames[j->count++] = (Frame){pts, (U)size, (U)key};
}
static int cmpTime(const void *a, const void *b) {
    I x = *(const I *)a, y = *(const I *)b;
    return (x > y) - (x < y);
}
static I ticks(Job *j, I source, U rate) {
    double value = (double)source * j->scale * (double)rate / 1e9;
    valid(value >= 0 && value < 9e18);
    return llround(value);
}
static I dts(Job *j, U i) {
    return ticks(j, j->pts[i] - j->pts[0], SCALE);
}
static void orderFrames(Job *j) {
    require(j->count && j->frames[0].key, "MKV 视频缺少首个关键帧");
    j->pts = grow(j, NULL, 0, sizeof(I) * j->count);
    for (U i = 0; i < j->count; i++)
        j->pts[i] = j->frames[i].time;
    qsort(j->pts, j->count, sizeof(I), cmpTime);
    for (U i = 0; i < j->count; i++) {
        I p = dts(j, i), q = ticks(j, j->frames[i].time - j->pts[0], SCALE);
        require((i == 0 || p > dts(j, i - 1)) && llabs(p - q) < SCALE * 10,
                "视频含重复时间戳或过长的重排序延迟");
        if (p - q > j->reorder)
            j->reorder = (U)(p - q);
    }
    I last = j->video->defaultNS ? llround((double)j->video->defaultNS * SCALE / 1e9)
             : j->count > 1      ? dts(j, j->count - 1) - dts(j, j->count - 2)
                                 : SCALE / 30;
    valid(last > 0 && last <= UINT32_MAX);
    j->seq = dts(j, j->count - 1) + last;
    if (!j->duration)
        j->duration = llround((double)j->seq * 1000 / SCALE);
}

/* MP4 uses a single contiguous mdat chunk. DTS follows the sorted input
 * presentation timeline. Positive ctts and a matching edit remove the
 * decoder's reorder delay without inventing a fixed source frame rate. */
static void writeDescription(Job *j) {
    I desc = full(j, "stsd", 0);
    word(j, 1);
    I sample = atom(j, j->hevc ? "hvc1" : "avc1");
    zeros(j, 6);
    writeNum(j, 2, 1);
    zeros(j, 16);
    writeNum(j, 2, j->width);
    writeNum(j, 2, j->height);
    word(j, 72 << 16);
    word(j, 72 << 16);
    word(j, 0);
    writeNum(j, 2, 1);
    zeros(j, 32);
    writeNum(j, 2, 24);
    writeNum(j, 2, 65535);
    I a = atom(j, j->hevc ? "hvcC" : "avcC");
    copy(j, &j->source, j->video->priv.body, LEN(j->video->priv));
    seal(j, a);
    if (j->matrix != 2 || j->primaries != 2 || j->transfer != 2 || j->range) {
        a = atom(j, "colr");
        writeBytes(j, "nclx", 4);
        writeNum(j, 2, j->primaries);
        writeNum(j, 2, j->transfer);
        writeNum(j, 2, j->matrix);
        writeNum(j, 1, j->range == 2 ? 128 : 0);
        seal(j, a);
    }
    if (j->master) {
        a = atom(j, "mdcv");
        writeBytes(j, j->mdcv, 24);
        seal(j, a);
    }
    if (j->light) {
        a = atom(j, "clli");
        writeBytes(j, j->clli, 4);
        seal(j, a);
    }
    seal(j, sample);
    seal(j, desc);
}
static void writeTimes(Job *j, int offsets) {
    I box = full(j, offsets ? "ctts" : "stts", 0);
    word(j, 0);
    U groups = 0, run = 0;
    I last = 0;
    for (U i = 0; i < j->count; i++) {
        I t = offsets            ? ticks(j, j->frames[i].time - j->pts[0], SCALE) + j->reorder
              : i + 1 < j->count ? dts(j, i + 1)
                                 : j->seq;
        I delta = t - dts(j, i);
        valid(delta >= 0 && delta <= UINT32_MAX);
        if (run && delta != last) {
            word(j, run);
            word(j, last);
            run = 0;
            groups++;
        }
        last = delta;
        run++;
    }
    word(j, run);
    word(j, last);
    groups++;
    seal(j, box);
    I end = here(j);
    jump(j, box + 12);
    word(j, groups);
    jump(j, end);
}
static void moov(Job *j, I offset) {
    I movie = atom(j, "moov");
    I a = full(j, "mvhd", 0x1000000);
    zeros(j, 16);
    word(j, SCALE);
    writeNum(j, 8, j->seq);
    word(j, 65536);
    writeNum(j, 2, 256);
    zeros(j, 10);
    matrix(j);
    zeros(j, 24);
    word(j, 2);
    seal(j, a);
    I track = atom(j, "trak");
    a = full(j, "tkhd", 0x1000003);
    zeros(j, 16);
    word(j, 1);
    word(j, 0);
    writeNum(j, 8, j->seq);
    zeros(j, 16);
    matrix(j);
    word(j, j->width << 16);
    word(j, j->height << 16);
    seal(j, a);
    if (j->reorder) {
        I edits = atom(j, "edts");
        a = full(j, "elst", 0x1000000);
        word(j, 1);
        writeNum(j, 8, j->seq);
        writeNum(j, 8, j->reorder);
        word(j, 65536);
        seal(j, a);
        seal(j, edits);
    }
    I media = atom(j, "mdia");
    a = full(j, "mdhd", 0x1000000);
    zeros(j, 16);
    word(j, SCALE);
    writeNum(j, 8, j->seq);
    writeNum(j, 2, 0x55c4);
    zeros(j, 2);
    seal(j, a);
    a = full(j, "hdlr", 0);
    word(j, 0);
    writeBytes(j, "vide", 4);
    zeros(j, 12);
    writeBytes(j, "Video", 6);
    seal(j, a);
    I minf = atom(j, "minf");
    a = full(j, "vmhd", 1);
    zeros(j, 8);
    seal(j, a);
    I dinf = atom(j, "dinf"), ref = full(j, "dref", 0);
    word(j, 1);
    a = full(j, "url ", 1);
    seal(j, a);
    seal(j, ref);
    seal(j, dinf);
    I stbl = atom(j, "stbl");
    writeDescription(j);
    writeTimes(j, 0);
    if (j->reorder)
        writeTimes(j, 1);
    U keys = 0;
    for (U i = 0; i < j->count; i++)
        keys += j->frames[i].key;
    a = full(j, "stss", 0);
    word(j, keys);
    for (U i = 0; i < j->count; i++)
        if (j->frames[i].key)
            word(j, i + 1);
    seal(j, a);
    a = full(j, "stsc", 0);
    word(j, 1);
    word(j, 1);
    word(j, j->count);
    word(j, 1);
    seal(j, a);
    a = full(j, "stsz", 0);
    word(j, 0);
    word(j, j->count);
    for (U i = 0; i < j->count; i++)
        word(j, j->frames[i].size);
    seal(j, a);
    a = full(j, "co64", 0);
    word(j, 1);
    writeNum(j, 8, offset);
    seal(j, a);
    seal(j, stbl);
    seal(j, minf);
    seal(j, media);
    seal(j, track);
    seal(j, movie);
}
static Box nextAtom(Job *j, Input *r, I at, I end) {
    valid(end - at >= 8);
    W size = num(j, r, at, 4);
    U type = (U)num(j, r, at + 4, 4);
    I p = at + 8;
    if (size == 1) {
        valid(end - p >= 8);
        size = num(j, r, p, 8);
        p += 8;
    } else if (!size)
        size = (W)(end - at);
    valid(size >= (W)(p - at) && size <= (W)(end - at));
    return (Box){type, at, p, at + (I)size};
}
static Box getAtom(Job *j, Input *r, Box parent, U type, int optional) {
    Box result = {0};
    for (I p = parent.body; p < parent.end;) {
        Box b = nextAtom(j, r, p, parent.end);
        p = b.end;
        if (b.id == type) {
            valid(!result.id);
            result = b;
        }
    }
    valid(optional || result.id);
    return result;
}
#define find(r, b, tag) getAtom(j, (r), (b), FOUR(tag), 0)
#define maybe(r, b, tag) getAtom(j, (r), (b), FOUR(tag), 1)
static U read32(Job *j, Input *r, Box b, I off) {
    valid(off >= 0 && LEN(b) - off >= 4);
    return (U)num(j, r, b.body + off, 4);
}
static U rows(Job *j, Input *r, Box b, int stride) {
    U n = read32(j, r, b, 4);
    valid(n <= MAX_SAMPLES && LEN(b) == 8 + (I)n * stride);
    return n;
}
// The native decoders write sample counts per channel, before encoder
// delay and trailing padding. Never infer decoded duration from compressed bytes.
static I audioCount(Job *j, const char *file, I max) {
    FILE *fp = fopen(file, "rb");
    valid(fp);
    char text[32] = {0};
    size_t n = fread(text, 1, sizeof(text) - 1, fp);
    int ok = feof(fp) && !ferror(fp);
    fclose(fp);
    valid(ok && n && n < sizeof(text) - 1);
    I result = 0;
    for (size_t i = 0; i < n; i++) {
        int digit = text[i] - '0';
        valid(digit >= 0 && digit <= 9 && result <= (max - digit) / 10);
        result = result * 10 + digit;
    }
    return result;
}

// Read the bounded MPEG-4 descriptor chain from FFmpeg's private MP4.
// In particular a 5.1(side) PCE cannot be reconstructed from channel count.
static Box descriptor(Job *j, Input *r, Box parent, U id, I skip) {
    valid(skip >= 0 && LEN(parent) > skip);
    I p = parent.body + skip;
    valid(num(j, r, p++, 1) == id);
    U size = 0;
    for (int i = 0; i < 4; i++) {
        valid(p < parent.end);
        U part = (U)num(j, r, p++, 1);
        size = (size << 7) | (part & 127);
        if (!(part & 128)) {
            valid(size > 0 && parent.end - p >= size);
            return (Box){id, parent.body + skip, p, p + size};
        }
    }
    fail(j, "AAC 描述符长度无效");
}

static Box audioConfig(Job *j, Input *r, Box entry) {
    valid(LEN(entry) >= 28 && num(j, r, entry.body + 8, 2) == 0);
    entry.body += 28;
    Box es = descriptor(j, r, find(r, entry, "esds"), 3, 4);
    valid(LEN(es) >= 3 && !(num(j, r, es.body + 2, 1) & 0xE0));
    Box decoder = descriptor(j, r, es, 4, 3);
    valid(LEN(decoder) >= 13 && num(j, r, decoder.body, 1) == 0x40);
    Box asc = descriptor(j, r, decoder, 5, 13);
    require(LEN(asc) >= 2 && LEN(asc) <= 4096 && (num(j, r, asc.body, 1) >> 3) == 2,
            "需要可验证的 AAC-LC 声道配置");
    return asc;
}

static void readMedia(Job *j, Track *t, const char *file) {
    Media *m = &t->replacement;
    Input *r = &m->in;
    openIn(j, r, file);
    Box root = {0, 0, 0, r->end};
    Box movie = find(r, root, "moov"), track = find(r, movie, "trak"), media = find(r, track, "mdia");
    Box dataBox = find(r, root, "mdat"), header = find(r, media, "mdhd");
    m->scale = read32(j, r, header, (read32(j, r, header, 0) >> 24) == 1 ? 20 : 12);
    valid(m->scale > 0);
    Box table = find(r, find(r, media, "minf"), "stbl");
    m->table = table;
    Box desc = find(r, table, "stsd");
    valid(read32(j, r, desc, 4) == 1);
    Box entry = nextAtom(j, r, desc.body + 8, desc.end);
    Box edits = maybe(r, track, "edts");
    if (edits.id) {
        Box edit = find(r, edits, "elst");
        int wide = (read32(j, r, edit, 0) >> 24) ? 8 : 4;
        valid(rows(j, r, edit, 2 * wide + 4) == 1 && read32(j, r, edit, 8 + 2 * wide) == 65536);
        W skip = num(j, r, edit.body + 8 + wide, wide);
        valid(skip <= UINT32_MAX);
        m->skip = (U)skip;
    }
    Box sync = maybe(r, table, "stss");
    if (t == j->video) {
        require(
            (j->hevc ? (entry.id == FOUR("hvc1") || entry.id == FOUR("hev1")) : entry.id == FOUR("avc1")) &&
                read32(j, r, entry, 24) == (U)(j->width << 16 | j->height) && !m->skip,
            "压缩视频不匹配原始编码、分辨率或时间轴");
        entry.body += 78;
        valid(entry.body <= entry.end);
        m->config = getAtom(j, r, entry, j->hevc ? FOUR("hvcC") : FOUR("avcC"), 0);
        valid(LEN(m->config) >= (j->hevc ? 23 : 7) && LEN(m->config) <= MAX_CONFIG);
        if (j->hevc) {
            I x = t->priv.body, y = m->config.body;
            require((num(j, &j->source, x + 1, 1) & 31) == (num(j, r, y + 1, 1) & 31) &&
                        (num(j, &j->source, x + 16, 3) & 0x030707) == (num(j, r, y + 16, 3) & 0x030707),
                    "HEVC 压缩改变了色深、色度采样或配置");
            hevcConfig(j, r, m->config);
        }
        Box ct = maybe(r, table, "ctts");
        if (ct.id) {
            U n = rows(j, r, ct, 8);
            for (U i = 0; i < n; i++)
                require(!read32(j, r, ct, 12 + i * 8), "请关闭编码器的帧重排");
        }
    } else {
        int aac = entry.id == FOUR("mp4a");
        require((aac || entry.id == FOUR("ac-3") || entry.id == FOUR("ec-3")) &&
                    m->scale == (U)t->rate && (t->channels <= 6 || (aac && t->channels == 8)) &&
                    m->skip <= 8192 && (aac || t->rate == 32000 || t->rate == 44100 || t->rate == 48000),
                "音频编码格式、声道或采样率不匹配");
        t->audioCodec = entry.id;
        t->blockSamples = aac ? 1024 : 1536;
    }
    Box sizes = find(r, table, "stsz"), sc = find(r, table, "stsc"), offsets = maybe(r, table, "stco");
    int w = 4;
    if (!offsets.id) {
        offsets = find(r, table, "co64");
        w = 8;
    }
    U n = rows(j, r, offsets, w), groups = rows(j, r, sc, 12);
    U fixed = read32(j, r, sizes, 4);
    m->count = read32(j, r, sizes, 8);
    valid(n > 0 && groups > 0 && groups <= n && m->count > 0 && m->count <= MAX_SAMPLES &&
          LEN(sizes) == 12 + (fixed ? 0 : 4 * m->count));
    m->samples = grow(j, NULL, 0, m->count * sizeof(Sample));
    U k = 0, next = 1;
    I previous = dataBox.body;
    for (U g = 0; g < groups; g++) {
        U first = read32(j, r, sc, 8 + 12 * g), samples = read32(j, r, sc, 12 + 12 * g);
        valid(first == next && samples > 0 && read32(j, r, sc, 16 + 12 * g) == 1);
        next = g + 1 < groups ? read32(j, r, sc, 20 + 12 * g) : n + 1;
        valid(next > first && next <= n + 1);
        for (U c = first; c < next; c++) {
            I p = (I)num(j, r, offsets.body + 8 + (c - 1) * w, w);
            valid(p >= previous && p <= dataBox.end && samples <= m->count - k);
            for (U i = 0; i < samples; i++, k++) {
                U size = fixed ? fixed : read32(j, r, sizes, 12 + k * 4);
                valid(size > 0 && size <= dataBox.end - p);
                m->samples[k] = (Sample){p, size, !sync.id};
                p += size;
                m->bytes += size;
            }
            previous = p;
        }
    }
    valid(k == m->count);
    if (sync.id) {
        n = rows(j, r, sync, 4);
        for (U i = 0; i < n; i++) {
            U id = read32(j, r, sync, 8 + i * 4);
            valid(id && id <= k);
            m->samples[id - 1].key = 1;
        }
    }
    if (t == j->video) {
        require(m->count == j->count && m->samples[0].key, "压缩改变了视频帧数或缺少首帧");
        Box stts = find(r, table, "stts");
        n = rows(j, r, stts, 8);
        I nextTime = 0;
        k = 0;
        for (U i = 0; i < n; i++) {
            U count = read32(j, r, stts, 8 + i * 8), delta = read32(j, r, stts, 12 + i * 8);
            valid(count && count <= m->count - k);
            for (U z = 0; z < count; z++, k++) {
                I expected = ticks(j, j->pts[k] - j->pts[0], m->scale);
                require(llabs(expected - nextTime) <= 1 + (I)m->scale / 1000, "硬件编码改变了帧时间戳");
                nextTime += delta;
            }
        }
        valid(k == m->count);
    } else {
        I total = (I)m->count * t->blockSamples;
        const char *counts = path(j, t->audio, "samples");
        int decoded = exists(j, counts);
        I real = decoded ? audioCount(j, counts, total) : 0;
        if (decoded && t->audioCodec == FOUR("mp4a"))
            m->config = audioConfig(j, r, entry);
        if (t->pcm) {
            valid(t->bytes % (4 * t->channels) == 0);
            I source = t->bytes / (4 * t->channels);
            require(!real || real == source, "PCM 解码样本数与原片不一致");
            real = source;
        }
        require(real > 0 && real <= total, "缺少原音轨的有效解码样本数");
        I extra = total - real;
        Box times = find(r, table, "stts");
        U groups = rows(j, r, times, 8), packets = 0;
        for (U i = 0; i < groups; i++) {
            U run = read32(j, r, times, 8 + i * 8), duration = read32(j, r, times, 12 + i * 8);
            require(run && run <= m->count - packets && (duration == t->blockSamples ||
                    (run == 1 && packets + 1 == m->count && duration && duration < t->blockSamples)),
                    "音频包时间不连续或帧长度不符");
            packets += run;
        }
        valid(packets == m->count);
        const char *skipPath = path(j, t->audio, "skip");
        if (exists(j, skipPath)) {
            m->skip = (U)audioCount(j, skipPath, 8192);
        } else if (!m->skip && extra >= 1024 && t->pcm && t->audioCodec == FOUR("mp4a"))
            m->skip = 1024;
        require(extra >= m->skip && extra - m->skip < (decoded ? t->blockSamples : 4096),
                "音频编码延迟或尾部填充与原音轨不一致");
        m->tail = (U)(extra - m->skip);
    }
}

static void stageBlock(Job *j, Track *t, I time, I body, I size, int flags) {
    require(!(flags & 6) && size > 0 && time >= 0, "暂不支持 MKV 视频或 PCM 合帧、空样本或负时间戳");
    if (t == j->video) {
        require(!(flags & 8), "暂不支持不可见视频帧");
        addFrame(j, time, size, (flags & 128) != 0);
        if (j->mode == EXTRACT || (flags & 128))
            videoSEI(j, &j->source, body, size, j->nalu);
        if (j->mode == EXTRACT)
            copy(j, &j->source, body, size);
    } else if (t->pcm) {
        valid(size % (t->channels * 4) == 0);
        I sample = t->bytes / (t->channels * 4);
        I stamp = time >= t->first ? ticks(j, time - t->first, (U)t->rate) : -1;
        if (stamp < 0 || llabs(sample - stamp) > 2 + 2 * j->scale * t->rate / 1000000000LL) {
            require(!(j->mode == PCM && j->selected == t->audio), "PCM 轨道含有间隙，无法安全转换为 AAC");
            t->pcm = 0;
        }
        if (j->mode == PCM && t->audio == j->selected)
            copy(j, &j->source, body, size);
    }
}
static void processBlock(Job *, Box, int);
static void eachCluster(Job *j, Box b, int rendering) {
    Box stamp = child(j, b, 0xE7);
    j->clusterTime = scalar(j, stamp);
    valid(j->clusterTime < ((I)1 << 48));
    FOR_CHILD(c, b) {
        switch (c.id) {
        case 0xA3:
        case 0xA0:
            processBlock(j, c, rendering);
            break;
        case 0xBF:
        case 0xAB:
        case 0xA7:
        case 0xE7:
        case 0xEC:
            break;
        default:
            fail(j, "不支持此 MKV 分块结构");
        }
    }
}
static void scan(Job *j) {
    FOR_CHILD(b, j->segment) if (b.id == CLUSTER) eachCluster(j, b, 0);
    if (j->mode != PCM)
        orderFrames(j);
}
static void extract(Job *j) {
    openOut(j, path(j, -1, "video.mp4"));
    I a = atom(j, "ftyp");
    writeBytes(j, "isom", 4);
    word(j, 512);
    writeBytes(j, "isomiso6mp41", 12);
    seal(j, a);
    I head = here(j);
    word(j, 1);
    writeBytes(j, "mdat", 4);
    writeNum(j, 8, 0);
    scan(j);
    I end = here(j);
    jump(j, head + 8);
    writeNum(j, 8, end - head);
    jump(j, end);
    moov(j, head + 16);
    closeOut(j);
    openOut(j, path(j, -1, "info.txt"));
    require(fprintf(j->out, "%lld %lld %lld %d\n", (long long)j->duration, (long long)j->video->bytes,
                    (long long)j->audioBytes, j->audios) > 0,
            "无法写入轨道信息");
    for (int i = 0; i < j->audios; i++) {
        Track *t = j->audio[i];
        require(fprintf(j->out, "%d %lld %lld %lld %d %d\n", i, (long long)t->bytes, (long long)t->rate,
                        (long long)t->channels, (int)t->def, t->pcm) > 0,
                "无法写入音频信息");
    }
    closeOut(j);
}

static void writeAudioCodec(Job *j, Track *t) {
    static const U rates[] = {96000, 88200, 64000, 48000, 44100, 32000, 24000,
                              22050, 16000, 12000, 11025, 8000,  7350};
    if (t->audioCodec == FOUR("mp4a")) {
        U index = 0;
        while (index < 13 && rates[index] != (U)t->rate)
            index++;
        require(index < 13, "AAC 不支持此采样率");
        ebHeader(j, 0x86, 5);
        writeBytes(j, "A_AAC", 5);
        Box asc = t->replacement.config;
        if (asc.id) {
            ebHeader(j, 0x63A2, LEN(asc));
            copy(j, &t->replacement.in, asc.body, LEN(asc));
        } else {
            ebHeader(j, 0x63A2, 2);
            U config = t->channels == 8 ? 7 : (U)t->channels;
            writeNum(j, 2, (2 << 11) | (index << 7) | (config << 3));
        }
    } else {
        const char *id = t->audioCodec == FOUR("ac-3") ? "A_AC3" : "A_EAC3";
        ebHeader(j, 0x86, strlen(id));
        writeBytes(j, id, strlen(id));
    }
    ebUint(j, 0x23E383, (W)llround(1e9 * t->blockSamples / t->rate));
    if (t->replacement.skip)
        ebUint(j, 0x56AA, (W)llround(1e9 * t->replacement.skip / t->rate));
}
static void rewriteTracks(Job *j) {
    I tracks = ebBegin(j, TRACKS);
    for (int i = 0; i < j->lanes; i++) {
        Track *t = &j->lane[i];
        if (t->drop)
            continue;
        if (!t->audioCodec && t != j->video) {
            cloneBox(j, t->entry);
            continue;
        }
        I entry = ebBegin(j, 0xAE);
        FOR_CHILD(b, t->entry) {
            if (b.id == 0xBF)
                continue;
            if (t == j->video && b.id == 0x63A2) {
                Box cfg = t->replacement.config;
                ebHeader(j, 0x63A2, LEN(cfg));
                copy(j, &t->replacement.in, cfg.body, LEN(cfg));
            } else if (t->audioCodec && (b.id == 0x86 || b.id == 0x63A2 || b.id == 0x56AA || b.id == 0x56BB ||
                                  b.id == 0x23E383 || b.id == 0x258688)) {
                if (b.id == 0x86)
                    writeAudioCodec(j, t);
            } else if (t->audioCodec && b.id == 0xE1) {
                I audio = ebBegin(j, 0xE1);
                FOR_CHILD(c, b) if (c.id != 0x6264 && c.id != 0xBF) cloneBox(j, c);
                ebEnd(j, audio);
            } else
                cloneBox(j, b);
        }
        ebEnd(j, entry);
    }
    ebEnd(j, tracks);
}
static void rewriteTags(Job *j, Box tags) {
    I result = ebBegin(j, TAGS);
    FOR_CHILD(b, tags) {
        if (b.id == 0xBF)
            continue;
        if (b.id == 0x7373) {
            Box targets = child(j, b, 0x63C0);
            int remove = 0;
            FOR_CHILD(t, targets) if (t.id == 0x63C5) {
                W uid = uintBox(j, t);
                for (int i = 0; i < j->audios; i++)
                    if (uid && j->audio[i]->uid == uid && j->audio[i]->drop)
                        remove = 1;
            }
            if (remove)
                continue;
        }
        cloneBox(j, b);
    }
    ebEnd(j, result);
}
static void cue(Job *j, I time, I rel) {
    if (j->ncues == j->cuecap) {
        U cap = j->cuecap ? 2 * j->cuecap : 256;
        j->cues = grow(j, j->cues, j->cuecap * sizeof(Cue), cap * sizeof(Cue));
        j->cuecap = cap;
    }
    j->cues[j->ncues++] = (Cue){time, j->base, rel};
}
static void writeCues(Job *j) {
    I cues = ebBegin(j, CUES);
    for (U i = 0; i < j->ncues; i++) {
        Cue q = j->cues[i];
        I point = ebBegin(j, 0xBB);
        ebUint(j, 0xB3, q.time);
        I track = ebBegin(j, 0xB7);
        ebUint(j, 0xF7, j->video->id);
        ebUint(j, 0xF1, q.pos);
        ebUint(j, 0xF0, q.rel);
        ebEnd(j, track);
        ebEnd(j, point);
    }
    ebEnd(j, cues);
}
/* Put only *missing* static mastering metadata on random access samples.
 * The encoder may expose it in hvcC or in-band. Escape emulation bytes. */
static int staticSEI(Job *j, Byte *out, int nalu, int master, int light) {
    if (!j->hevc || !(master || light))
        return 0;
    Byte raw[40];
    int n = 0;
    if (master) {
        raw[n++] = 137;
        raw[n++] = 24;
        memcpy(raw + n, j->mdcv, 24);
        n += 24;
    }
    if (light) {
        raw[n++] = 144;
        raw[n++] = 4;
        memcpy(raw + n, j->clli, 4);
        n += 4;
    }
    raw[n++] = 128;
    int k = nalu, z = 0;
    out[k++] = 78;
    out[k++] = 1;
    for (int i = 0; i < n; i++) {
        if (z == 2 && raw[i] <= 3) {
            out[k++] = 3;
            z = 0;
        }
        out[k++] = raw[i];
        z = raw[i] == 0 ? z + 1 : 0;
    }
    put(out, nalu, k - nalu);
    return k;
}
static void blockHead(Job *j, Track *t, I pts, int key, I size, int group) {
    I rel = pts - j->clusterTime;
    require(rel >= INT16_MIN && rel <= INT16_MAX, "MKV 分块时间戳超出范围");
    int width = t->id < 127 ? 1 : 2;
    ebHeader(j, group ? 0xA1 : 0xA3, (W)(size + width + 3));
    writeNum(j, width, t->id | (width == 1 ? 128 : 0x4000));
    writeNum(j, 2, (uint16_t)rel);
    writeNum(j, 1, key ? 128 : 0);
}
static void renderVideo(Job *j) {
    Track *t = j->video;
    Media *m = &t->replacement;
    valid(m->index < m->count);
    U n = m->index++;
    Sample s = m->samples[n];
    I pts = j->pts[n];
    Byte prefix[80];
    int bytes = 0;
    if (s.key) {
        if (j->hevc) {
            int w = 1 + (int)(num(j, &m->in, m->config.body + 21, 1) & 3);
            int master = j->master, light = j->light;
            Byte old[28];
            memcpy(old, j->mdcv, 24);
            memcpy(old + 24, j->clli, 4);
            j->master = j->light = 0;
            hevcConfig(j, &m->in, m->config);
            videoSEI(j, &m->in, s.offset, s.size, w);
            int missingMaster = master && !j->master, missingLight = light && !j->light;
            require((!j->master || master) && (!j->light || light), "编码器新增了 HDR10 静态信息");
            if (master)
                hdrValue(j, 137, old, 24);
            if (light)
                hdrValue(j, 144, old + 24, 4);
            bytes = staticSEI(j, prefix, w, missingMaster, missingLight);
        }
        cue(j, pts, here(j) - j->clusterBody);
    }
    blockHead(j, t, pts, s.key, (I)s.size + bytes, 0);
    if (bytes)
        writeBytes(j, prefix, bytes);
    copy(j, &m->in, s.offset, s.size);
}
static void renderAudio(Job *j, Track *t, I now, int last) {
    Media *m = &t->replacement;
    while (m->index < m->count) {
        I pts = t->first + llround((double)m->index * 1e9 * t->blockSamples / (t->rate * j->scale));
        if (pts > now && !last)
            break;
        Sample s = m->samples[m->index++];
        int tail = m->index == m->count && m->tail;
        I group = tail ? ebBegin(j, 0xA0) : 0;
        blockHead(j, t, pts, !tail, s.size, tail);
        copy(j, &m->in, s.offset, s.size);
        if (tail) {
            ebHeader(j, 0x75A2, 8);
            writeNum(j, 8, (W)llround((double)m->tail * 1e9 / t->rate));
            ebEnd(j, group);
        }
    }
}
static void processBlock(Job *j, Box node, int rendering) {
    Box b = node.id == 0xA0 ? child(j, node, 0xA1) : node;
    valid(b.id);
    I p = b.body;
    Track *t = findTrack(j, vint(j, &p, b.end, 0));
    valid(b.end - p >= 3);
    I time = j->clusterTime + (int16_t)num(j, &j->source, p, 2);
    int flags = (int)num(j, &j->source, p + 2, 1);
    p += 3;
    if (node.id == 0xA0 && !child(j, node, 0xFB).id)
        flags |= 128;
    if (rendering) {
        if (t == j->video)
            renderVideo(j);
        else if (t->audioCodec) {
            t->bytes -= b.end - p;
            renderAudio(j, t, time, t->bytes == 0);
        } else if (!t->drop)
            cloneBox(j, node);
        return;
    }
    if (j->mode == PCM && t != j->audio[j->selected])
        return;
    if (!t->hasFirst) {
        t->first = time;
        t->hasFirst = 1;
    }
    if (t == j->video || (t->pcm && time >= 0 && !(flags & 6))) {
        if (node.id == 0xA0) {
            FOR_CHILD(c, node)
            require(c.id == 0xA1 || c.id == 0x9B || c.id == 0xFB || c.id == 0xBF,
                    "MKV 包含无法安全替换的分块扩展");
        }
        stageBlock(j, t, time, p, b.end - p, flags);
    } else if (t->pcm) {
        require(j->mode != PCM, "无法提取合帧 PCM 音轨");
        t->pcm = 0;
    }
    t->bytes += b.end - p;
    if (t->type == 2)
        j->audioBytes += b.end - p;
}
static const U seekLabels[] = {INFO, TRACKS, CHAPTERS, ATTACH, TAGS, CUES};
static int seekIndex(U id) {
    for (int i = 0; i < 6; i++)
        if (id == seekLabels[i])
            return i;
    return -1;
}
static void remux(Job *j, const char *encoded, const char *dest) {
    scan(j);
    int master = j->master, light = j->light;
    readMedia(j, j->video, encoded);
    require(master == j->master && light == j->light, "硬编改变了 HDR10 元数据");
    for (int i = 0; i < j->audios; i++) {
        Track *t = j->audio[i];
        if (exists(j, path(j, i, "drop")))
            t->drop = 1;
        if (exists(j, path(j, i, "m4a"))) {
            require(!t->drop && t->hasFirst && t->first >= 0 && t->bytes > 0,
                    "缺少音频样本或起始时间为负数，请选择原样复制");
            readMedia(j, t, j->path);
        }
    }
    openOut(j, dest);
    copy(j, &j->source, 0, j->segment.start);
    I seg = ebBegin(j, 0x18538067), origin = here(j);
    FOR_CHILD(b, j->segment) {
        int i = seekIndex(b.id);
        if (i >= 0)
            j->seekPos[i] = 1;
    }
    j->seekPos[5] = 1;
    I head = ebBegin(j, SEEK);
    for (int i = 0; i < 6; i++)
        if (j->seekPos[i]) {
            I entry = ebBegin(j, 0x4DBB);
            ebHeader(j, 0x53AB, 4);
            word(j, seekLabels[i]);
            ebHeader(j, 0x53AC, 8);
            j->seekAt[i] = here(j);
            writeNum(j, 8, 0);
            ebEnd(j, entry);
        }
    ebEnd(j, head);
    FOR_CHILD(b, j->segment) {
        if (b.id == SEEK || b.id == CUES || b.id == 0xBF || b.id == 0xEC)
            continue;
        int index = seekIndex(b.id);
        if (index >= 0)
            j->seekPos[index] = here(j) - origin;
        if (b.id == TRACKS)
            rewriteTracks(j);
        else if (b.id == TAGS)
            rewriteTags(j, b);
        else if (b.id == CLUSTER) {
            j->base = here(j) - origin;
            I at = ebBegin(j, CLUSTER);
            j->clusterBody = here(j);
            ebUint(j, 0xE7, scalar(j, child(j, b, 0xE7)));
            eachCluster(j, b, 1);
            ebEnd(j, at);
        } else
            cloneBox(j, b);
    }
    for (int i = 0; i < j->lanes; i++) {
        Media *m = &j->lane[i].replacement;
        valid(m->index == m->count);
    }
    valid(j->ncues > 0);
    j->seekPos[5] = here(j) - origin;
    writeCues(j);
    ebEnd(j, seg);
    for (int i = 0; i < 6; i++)
        if (j->seekAt[i]) {
            jump(j, j->seekAt[i]);
            writeNum(j, 8, j->seekPos[i]);
        }
    closeOut(j);
}
static int runBridge(int mode, const char *input, const char *folder, int index, const char *encoded,
                     const char *output, char *err, int len) {
    if (err && len > 0)
        err[0] = 0;
    Job *j = calloc(1, sizeof(Job));
    if (!j)
        return -1;
    j->mode = mode;
    j->selected = index;
    j->err = err;
    j->errlen = len;
    j->folder = folder;
    volatile int failed = 1;
    if (setjmp(j->stop) == 0) {
        valid(input && folder);
        openIn(j, &j->source, input);
        readHeader(j);
        if (mode == EXTRACT)
            extract(j);
        if (mode == PCM) {
            require(index >= 0 && index < j->audios && j->audio[index]->pcm, "音轨不是 32 位浮点 PCM");
            openOut(j, path(j, index, "pcm"));
            scan(j);
            valid(j->audio[index]->bytes > 0);
            closeOut(j);
        }
        if (mode == REMUX) {
            valid(encoded && output);
            remux(j, encoded, output);
        }
        failed = 0;
    }
    if (j->source.fp)
        fclose(j->source.fp);
    for (int i = 0; i < j->lanes; i++) {
        Media *m = &j->lane[i].replacement;
        if (m->in.fp)
            fclose(m->in.fp);
        free(m->samples);
    }
    if (j->out)
        fclose(j->out);
    if (j->target)
        remove(j->target);
    free(j->pts);
    free(j->frames);
    free(j->tmp);
    free(j->cues);
    free(j);
    return failed ? -1 : 0;
}
int fs_extract(const char *input, const char *folder, char *err, int len) {
    return runBridge(EXTRACT, input, folder, -1, NULL, NULL, err, len);
}
int fs_pcm(const char *input, const char *folder, int index, char *err, int len) {
    return runBridge(PCM, input, folder, index, NULL, NULL, err, len);
}
int fs_remux(const char *input, const char *folder, const char *encoded, const char *output, char *err,
             int len) {
    return runBridge(REMUX, input, folder, -1, encoded, output, err, len);
}
