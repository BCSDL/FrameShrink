/* Shared Android + iOS packet-copy join. All files are private local paths.
 * No implicit stream selection, conversion, correction of orientation or fallback encoder. */
#include "FSMerge.h"
#ifdef FSR_NATIVE_ENGINE
#include <libavcodec/avcodec.h>
#include <libavformat/avformat.h>
#include <libavutil/avstring.h>
#include <libavutil/sha.h>
#include <libavutil/mastering_display_metadata.h>
#include <string.h>
#include <stdio.h>
#include <errno.h>
#include <stdarg.h>

enum { TRACK_LIMIT = 128 };

static int measured(const char *k) {
    const char *facts[] = {"creation_time", "date", "com.apple.quicktime.creationdate",
        "duration", "bps", "number_of_frames", "number_of_bytes",
        "_statistics_writing_date_utc","_statistics_tags","_statistics_writing_app"};
    for (size_t i = 0; i < sizeof(facts)/sizeof(*facts); ++i) {
        size_t n = strlen(facts[i]);
        if (!av_strcasecmp(k, facts[i]) || (i >= 3 && !av_strncasecmp(k, facts[i], n)
           && k[n] == '-' && strlen(k+n) == 4)) return 1;
    }
    return 0;
}

static int tags_equal(const AVDictionary *a, const AVDictionary *b, int container, int verify) {
    const AVDictionaryEntry *e = NULL;
    while ((e = av_dict_iterate(a, e))) {
        if (measured(e->key)) continue;
        if (verify && container && (!av_strcasecmp(e->key, "encoder") ||
            !av_strcasecmp(e->key, "compatible_brands") || !av_strcasecmp(e->key, "minor_version"))) continue;
        const AVDictionaryEntry *other = av_dict_get(b, e->key, NULL, 0);
        if (!other || strcmp(e->value, other->value)) return 0;
    }
    return 1;
}

static int same_q(AVRational x, AVRational y) {
    return (x.num == y.num && x.den == y.den) || (x.den && y.den && !av_cmp_q(x,y));
}

static const char *different(AVStream *s, AVStream *t, int verify) {
    const AVCodecParameters *a = s->codecpar, *b = t->codecpar;
    if (s->disposition != t->disposition || s->id != t->id) return "轨道标志或编号";
    if (!same_q(s->time_base,t->time_base)) return "时间基";
    if (!same_q(s->avg_frame_rate,t->avg_frame_rate) || !same_q(s->r_frame_rate,t->r_frame_rate))
        return "帧率";
    if (!same_q(s->sample_aspect_ratio,t->sample_aspect_ratio)) return "像素宽高比";
    if (!tags_equal(s->metadata,t->metadata,0,verify) || !tags_equal(t->metadata,s->metadata,0,verify))
        return "轨道标签或语言";
#define CHECK(field) if (a->field != b->field) return #field
    CHECK(codec_type); CHECK(codec_id); CHECK(codec_tag); CHECK(format);
    CHECK(bits_per_coded_sample); CHECK(bits_per_raw_sample); CHECK(profile); CHECK(level);
    CHECK(width); CHECK(height); CHECK(field_order); CHECK(color_range); CHECK(color_primaries);
    CHECK(color_trc); CHECK(color_space); CHECK(chroma_location); CHECK(video_delay);
    CHECK(sample_rate); CHECK(block_align); CHECK(frame_size); CHECK(initial_padding);
    CHECK(seek_preroll); CHECK(alpha_mode);
    if (!same_q(a->sample_aspect_ratio,b->sample_aspect_ratio) || !same_q(a->framerate,b->framerate))
        return "画面比例或编码帧率";
    if (a->codec_type == AVMEDIA_TYPE_AUDIO && av_channel_layout_compare(&a->ch_layout,&b->ch_layout))
        return "声道布局";
    CHECK(extradata_size);
    if (a->extradata_size && memcmp(a->extradata,b->extradata,a->extradata_size)) return "编码初始化数据";
    CHECK(nb_coded_side_data);
    for (int j=0; j<a->nb_coded_side_data; j++) {
        const AVPacketSideData *x=&a->coded_side_data[j];
        const AVPacketSideData *y=av_packet_side_data_get(b->coded_side_data,b->nb_coded_side_data,x->type);
        if (!y || y->size!=x->size || (x->size && memcmp(x->data,y->data,x->size)))
            return "旋转、HDR 或编码附加信息";
    }
#undef CHECK
    return NULL;
}

typedef struct {
    struct AVSHA *payload;
    int64_t last_dts, packets, begin, end;
    unsigned char sum[32], frame[32], hdr[2][32];
    int has_frame, observed, seen[2], dynamic;
} Track;

typedef struct {
    const char *ext, *mux, *demux;
    char *error;
    int capacity, index, count, last_percent;
    FSSplitProgress progress;
    void *context;
    Track *track;
    AVFormatContext *ref, *out;
    AVPacket *packet;
    AVFrame *frame;
    struct AVSHA *hash;
} Merge;

static int problem(Merge *m, const char *fmt, ...) {
    va_list args;
    va_start(args,fmt);
    vsnprintf(m->error,m->capacity,fmt,args);
    va_end(args);
    return -1;
}

static int tick(Merge *m, int p) {
    if (p < m->last_percent) p=m->last_percent;
    m->last_percent=p;
    return (m->progress && m->progress(m->context,p)) ? problem(m,"合并已取消") : 0;
}

static int open_file(Merge *m, const char *name, AVFormatContext **ctx) {
    const char *dot = name ? strrchr(name,'.') : NULL;
    if (!dot || av_strcasecmp(dot+1,m->ext)) return problem(m,"第 %d 段扩展名不同",m->index+1);
    AVDictionary *opts = NULL;
    av_dict_set(&opts,"protocol_whitelist","file",0);
    av_dict_set(&opts,"format_whitelist","mov,mp4,m4a,3gp,3g2,mj2,matroska,webm",0);
    av_dict_set(&opts,"enable_drefs","0",0);
    AVFormatContext *in=avformat_alloc_context();
    if (!in) { av_dict_free(&opts); return problem(m,"内存不足"); }
    in->max_streams=TRACK_LIMIT;
    int r=avformat_open_input(&in,name,av_find_input_format(m->demux),&opts);
    av_dict_free(&opts);
    if (r<0 || !in || !in->pb || avformat_find_stream_info(in,NULL)<0 ||
        !in->nb_streams || in->nb_streams > TRACK_LIMIT || in->nb_stream_groups ||
        in->nb_programs || in->duration <= 0 || in->duration > INT64_MAX/4) {
        avformat_close_input(&in);
        return problem(m,"第 %d 段无法确定封装、时长或轨道规格",m->index+1);
    }
    *ctx=in;
    return 0;
}

static int compare(Merge *m, AVFormatContext *in, int verify) {
    AVFormatContext *ref=m->ref;
    if (in->nb_streams!=ref->nb_streams) return problem(m,"第 %d 段轨道数量不同",m->index+1);
    if (!tags_equal(ref->metadata,in->metadata,1,verify) || !tags_equal(in->metadata,ref->metadata,1,verify))
        return problem(m,"第 %d 段封装标签不同",m->index+1);
    for (unsigned i=0;i<in->nb_streams;i++) {
        const char *diff=different(ref->streams[i],in->streams[i],verify);
        if (diff) return problem(m,"第 %d 段第 %u 轨规格不同（%s）",m->index+1,i+1,diff);
    }
    return 0;
}

static int64_t us(int64_t ts, AVRational base) { return av_rescale_q(ts,base,AV_TIME_BASE_Q); }
static int64_t start(AVFormatContext *in) { return in->start_time==AV_NOPTS_VALUE ? 0 : in->start_time; }

static int copy_chapters(Merge *m, AVFormatContext *in, int64_t offset) {
    AVFormatContext *out=m->out;
    if (in->nb_chapters > 1000000-out->nb_chapters) return -1;
    if (!in->nb_chapters) return 0;
    AVChapter **list=av_realloc_array(out->chapters,out->nb_chapters+in->nb_chapters,sizeof(*list));
    if (!list) return -1;
    out->chapters=list;
    for (unsigned i=0;i<in->nb_chapters;i++) {
        AVChapter *c=in->chapters[i], *d=av_mallocz(sizeof(*d));
        if (!d) return -1;
        list[out->nb_chapters++]=d;
        d->id=out->nb_chapters;
        d->time_base=AV_TIME_BASE_Q;
        int64_t a=us(c->start,c->time_base), b=us(c->end,c->time_base);
        if (a<0 || b<a || b>in->duration+1000000) return -1;
        d->start=a+offset;
        d->end=b+offset;
        if (av_dict_copy(&d->metadata,c->metadata,0)<0) return -1;
    }
    return 0;
}

/* Decode every video and audio frame while copying. Some cameras put static
 * HDR only inside HEVC SEI, not in the container or codec configuration. */
static int record_frame(Merge *m, Track *t, int video) {
    AVFrame *f=m->frame;
    if (f->decode_error_flags || (f->flags&AV_FRAME_FLAG_CORRUPT)) return -1;
    int fields[]={f->format,f->width,f->height,f->sample_rate,f->ch_layout.nb_channels,
        f->color_range,f->colorspace,f->color_primaries,f->color_trc,f->chroma_location,
        f->sample_aspect_ratio.num,f->sample_aspect_ratio.den,
        f->flags&(AV_FRAME_FLAG_INTERLACED|AV_FRAME_FLAG_TOP_FIELD_FIRST)};
    char layout[256]={0};
    if (!video && av_channel_layout_describe(&f->ch_layout,layout,sizeof(layout))<0) return -1;
    uint8_t hash[32];
    av_sha_init(m->hash,256);
    av_sha_update(m->hash,(uint8_t*)fields,sizeof(fields));
    av_sha_update(m->hash,(uint8_t*)layout,strlen(layout));
    av_sha_final(m->hash,hash);
    if (t->has_frame && memcmp(t->frame,hash,32)) return -1;
    t->has_frame=1;
    memcpy(t->frame,hash,32);
    for (int j=0;j<f->nb_side_data;j++) {
        const AVFrameSideData *d=f->side_data[j];
        int k;
        switch (d->type) {
            case AV_FRAME_DATA_MASTERING_DISPLAY_METADATA: k=0; break;
            case AV_FRAME_DATA_CONTENT_LIGHT_LEVEL: k=1; break;
            case AV_FRAME_DATA_DYNAMIC_HDR_PLUS: t->dynamic|=1; continue;
            case AV_FRAME_DATA_DYNAMIC_HDR_VIVID: t->dynamic|=2; continue;
            case AV_FRAME_DATA_DOVI_RPU_BUFFER: case AV_FRAME_DATA_DOVI_METADATA: t->dynamic|=4; continue;
            default: continue;
        }
        av_sha_init(m->hash,256);
        av_sha_update(m->hash,d->data,d->size);
        av_sha_final(m->hash,hash);
        if (t->seen[k] && memcmp(hash,t->hdr[k],32)) return -1;
        memcpy(t->hdr[k],hash,32);
        t->seen[k]=1;
    }
    return 0;
}

static int decode(Merge *m, AVCodecContext *dec, AVPacket *p, Track *t) {
    if (avcodec_send_packet(dec,p)<0) return -1;
    int r;
    while ((r=avcodec_receive_frame(dec,m->frame))==0) {
        int bad=record_frame(m,t,dec->codec_type==AVMEDIA_TYPE_VIDEO);
        av_frame_unref(m->frame);
        if (bad) return -1;
    }
    return r==AVERROR_EOF || (p && r==AVERROR(EAGAIN)) ? 0 : -1;
}

#define LIMIT (INT64_MAX/8)
static int copy_clip(Merge *m, AVFormatContext *in, int64_t offset, int verify) {
    AVCodecContext *dec[TRACK_LIMIT]={0};
    Track local[TRACK_LIMIT]={0};
    AVPacket *p=m->packet;
    int status=-1,r;
    int64_t size=avio_size(in->pb), count=0;
    const unsigned n=in->nb_streams;
    const int64_t origin=start(in);
#define FAIL(...) do {problem(m,__VA_ARGS__); goto done;} while (0)
    if (origin<=-LIMIT || origin>=LIMIT) FAIL("时间轴无效");
    for (unsigned i=0;i<n;i++) {
        AVCodecParameters *a=in->streams[i]->codecpar;
        if (!verify && (a->codec_type==AVMEDIA_TYPE_VIDEO || a->codec_type==AVMEDIA_TYPE_AUDIO)) {
            const AVCodec *codec=avcodec_find_decoder(a->codec_id);
            if (!codec || !(dec[i]=avcodec_alloc_context3(codec)) ||
                avcodec_parameters_to_context(dec[i],a)<0) FAIL("第 %u 轨无法解码验证，已取消合并",i+1);
            dec[i]->thread_count=2;
            dec[i]->err_recognition=AV_EF_EXPLODE;
            if (avcodec_open2(dec[i],codec,NULL)<0) FAIL("无法打开第 %u 轨的校验解码器",i+1);
        }
    }
    while ((r=av_read_frame(in,p))>=0) {
        if (p->stream_index<0 || (unsigned)p->stream_index>=n || in->nb_streams!=n)
            FAIL("片内新增轨道");
        unsigned i=(unsigned)p->stream_index;
        Track *t=&m->track[i], *l=&local[i];
        AVStream *s=in->streams[i];
        AVCodecParameters *a=s->codecpar;
        if ((count++%64)==0) {
            double fraction=(size>0 && p->pos>0 && p->pos<=size) ? (double)p->pos/size : 0;
            if (tick(m,verify ? 80+(int)(fraction*19) : 5+(int)(75*(m->index+fraction)/m->count))) goto done;
        }
        if ((p->flags&AV_PKT_FLAG_CORRUPT) || p->size<0 ||
            av_packet_get_side_data(p,AV_PKT_DATA_NEW_EXTRADATA,NULL) ||
            av_packet_get_side_data(p,AV_PKT_DATA_PARAM_CHANGE,NULL))
            FAIL("第 %d 段第 %u 轨损坏或在片内更改了编码参数",m->index+1,i+1);
        if (a->codec_id==AV_CODEC_ID_MOV_TEXT && p->size==2 && !p->data[0] && !p->data[1]) {
            av_packet_unref(p);
            continue;
        }
        if (a->codec_type==AVMEDIA_TYPE_VIDEO && !l->packets && !(p->flags & AV_PKT_FLAG_KEY))
            FAIL("第 %d 段没有从关键帧开始",m->index+1);
        if (p->pts<=-LIMIT || p->pts>=LIMIT ||
            (p->dts!=AV_NOPTS_VALUE && (p->dts<=-LIMIT || p->dts>=LIMIT)))
            FAIL("缺失或无效的时间戳");
        if (dec[i] && decode(m,dec[i],p,l)) FAIL("第 %d 段第 %u 轨解码错误或帧规格发生变化",m->index+1,i+1);
        av_sha_update(t->payload,(const uint8_t*)&p->size,sizeof(p->size));
        av_sha_update(t->payload,p->data,p->size);
        l->packets++;
        if (verify) {
            int64_t at=us(p->pts,s->time_base);
            if (at<=-LIMIT || at>=LIMIT) FAIL("成品时间戳无效");
            if (l->packets==1) l->begin=at;
            if (at>l->end) l->end=at;
            av_packet_unref(p);
            continue;
        }
        AVStream *dst=m->out->streams[i];
        int64_t shift=av_rescale_q(offset-origin,AV_TIME_BASE_Q,s->time_base);
        if (shift<=-LIMIT || shift>=LIMIT) FAIL("时间轴超出范围");
        /* Matroska does not store decode timestamps. A demuxer can leave
           D initial DTS unset for a reordered video track. Reconstruct only
           that preroll using the source cadence. Never shift the PTS. */
        if (p->dts==AV_NOPTS_VALUE && a->codec_type==AVMEDIA_TYPE_VIDEO) {
            if (l->packets==1) l->begin=p->pts;
            int delay=a->video_delay;
            if (s->avg_frame_rate.num<=0 || s->avg_frame_rate.den<=0 ||
                delay<=0 || l->packets>delay) FAIL("缺少可恢复的解码时间戳");
            p->dts=l->begin+av_rescale_q(l->packets-1-delay,av_inv_q(s->avg_frame_rate),s->time_base);
        }
        p->pts+=shift;
        if (p->dts!=AV_NOPTS_VALUE) p->dts+=shift;
        av_packet_rescale_ts(p,s->time_base,dst->time_base);
        if (p->dts!=AV_NOPTS_VALUE && t->last_dts!=AV_NOPTS_VALUE && p->dts<=t->last_dts) {
            /* AAC encoder priming may overlap the tail by one audio frame.
             * Keep both payloads and limit correction to this boundary. */
            if (a->codec_id!=AV_CODEC_ID_AAC || l->packets!=1 ||
                !(p->flags & AV_PKT_FLAG_DISCARD) || p->duration<=0 ||
                t->last_dts-p->dts>=p->duration)
                FAIL("第 %d 段第 %u 轨时间戳重叠",m->index+1,i+1);
            p->pts=p->dts=t->last_dts+1;
        }
        t->last_dts=p->dts;
        int64_t at=us(p->pts,dst->time_base);
        if (at<=-LIMIT || at>=LIMIT) FAIL("目标时间戳无效");
        if (!t->packets) t->begin=at;
        if (at>t->end) t->end=at;
        t->packets++;
        p->pos=-1;
        if (av_interleaved_write_frame(m->out,p)<0) FAIL("写入合并文件失败，请检查可用空间与封装兼容性");
    }
    if (r!=AVERROR_EOF || in->pb->error<0 || in->nb_streams!=n) FAIL("读取视频时发生错误");
    for (unsigned i=0;i<n;i++) {
        Track *t=&m->track[i], *l=&local[i];
        if (verify) {
            unsigned char hash[32];
            av_sha_final(t->payload,hash);
            if (t->packets!=l->packets || memcmp(t->sum,hash,32) ||
                llabs(t->begin-l->begin)>2100 || llabs(t->end-l->end)>2100)
                FAIL("成品第 %u 轨数据包或时间戳校验失败",i+1);
        } else if (dec[i]) {
            if (decode(m,dec[i],NULL,l) || !l->has_frame) FAIL("第 %d 段第 %u 轨不完整",m->index+1,i+1);
            if (m->index && (memcmp(t->frame,l->frame,32) || memcmp(t->hdr,l->hdr,sizeof(t->hdr)) ||
                memcmp(t->seen,l->seen,sizeof(t->seen)) || t->dynamic!=l->dynamic))
                FAIL("第 %d 段第 %u 轨实际帧规格或 HDR 元数据不同",m->index+1,i+1);
            memcpy(t->frame,l->frame,32);
            memcpy(t->hdr,l->hdr,sizeof(t->hdr));
            memcpy(t->seen,l->seen,sizeof(t->seen));
            t->dynamic=l->dynamic;
        }
    }
    status=0;
done:
    for (unsigned i=0;i<n;i++) avcodec_free_context(&dec[i]);
    av_packet_unref(p);
    return status;
#undef FAIL
}

static int setup(Merge *m) {
    AVFormatContext *ref=m->ref, *out=m->out;
    m->track=av_calloc(ref->nb_streams,sizeof(Track));
    if (!m->track || av_dict_copy(&out->metadata,ref->metadata,0)<0) return problem(m,"内存不足");
    int video=0;
    for (unsigned i=0;i<ref->nb_streams;i++) {
        AVStream *s=ref->streams[i];
        AVCodecParameters *a=s->codecpar;
        if ((s->disposition&AV_DISPOSITION_ATTACHED_PIC) ||
            s->time_base.num<=0 || s->time_base.den<=0 ||
            (a->codec_type!=AVMEDIA_TYPE_VIDEO && a->codec_type!=AVMEDIA_TYPE_AUDIO &&
             a->codec_type!=AVMEDIA_TYPE_SUBTITLE && a->codec_type!=AVMEDIA_TYPE_ATTACHMENT))
            return problem(m,"第 %u 轨包含无法原样保留的封面、数据或时间基",i+1);
        if (a->codec_type==AVMEDIA_TYPE_VIDEO) video++;
        AVStream *t=avformat_new_stream(out,NULL);
        if (!t || avcodec_parameters_copy(t->codecpar,a)<0 || av_dict_copy(&t->metadata,s->metadata,0)<0)
            return problem(m,"无法复制第 %u 轨",i+1);
        t->id=s->id;
        t->time_base=s->time_base;
        t->avg_frame_rate=s->avg_frame_rate;
        t->r_frame_rate=s->r_frame_rate;
        t->sample_aspect_ratio=s->sample_aspect_ratio;
        t->disposition=s->disposition;
        av_dict_set(&t->metadata,"DURATION",NULL,0);
        Track *tr=&m->track[i];
        tr->last_dts=AV_NOPTS_VALUE;
        tr->payload=av_sha_alloc();
        if (!tr->payload) return problem(m,"校验内存不足");
        av_sha_init(tr->payload,256);
    }
    return video ? 0 : problem(m,"缺少视频轨");
}

int fs_merge(const char *const *inputs, int count, const char *output, FSSplitProgress progress,
             void *context, char *error, int capacity) {
    if (!error || capacity<1) return -1;
    *error=0;
    Merge state={.error=error,.capacity=capacity,.count=count,.progress=progress,.context=context};
    Merge *m=&state;
    if (!inputs || count<2 || !output || !*output) return problem(m,"请选择至少两段视频");
    const char *dot=strrchr(output,'.');
    const char *exts[]={"mkv","webm","mp4","mov","m4v"};
    const char *formats[]={"matroska","webm","mp4","mov","mp4"};
    for (int i=0;dot && i<5;i++) if (!av_strcasecmp(dot+1,exts[i])) {
        m->ext=exts[i];m->mux=formats[i];m->demux=i<2 ? "matroska" : "mov";
    }
    if (!m->ext) return problem(m,"仅支持 MKV、WebM、MOV、MP4、M4V");
    int status=-1,created=0;
    AVFormatContext *src=NULL;
    AVDictionary *opts=NULL;
    int64_t *duration=av_calloc(count,sizeof(*duration)), total=0;
    m->packet=av_packet_alloc();
    m->frame=av_frame_alloc();
    m->hash=av_sha_alloc();
#define STOP(...) do {problem(m,__VA_ARGS__); goto done;} while (0)
    if (!duration || !m->packet || !m->frame || !m->hash ||
        avformat_alloc_output_context2(&m->out,NULL,m->mux,output)<0) STOP("无法初始化合并");
    for (int k=0;k<count;k++) {
        m->index=k;
        if (tick(m,(int)(5.0*k/count)) || open_file(m,inputs[k],&src)) goto done;
        if (src->duration>=LIMIT-total) STOP("总时长超出范围");
        duration[k]=src->duration;
        if (copy_chapters(m,src,total)) STOP("无法无损保留章节");
        total+=duration[k];
        if (!k) {
            m->ref=src;
            src=NULL;
            if (setup(m)) goto done;
        } else {
            if (compare(m,src,0)) goto done;
            avformat_close_input(&src);
        }
    }
    /* Reserve exclusively before avio_open: never truncate an input or a preexisting result.
       Callers use unique paths within their own private work directory. */
    FILE *reserve=fopen(output,"wbx");
    if (!reserve) STOP("无法新建文件，目标已存在或不可写");
    created=1;
    if (fclose(reserve) || avio_open(&m->out->pb,output,AVIO_FLAG_WRITE)<0) STOP("无法打开输出文件");
    m->out->avoid_negative_ts=AVFMT_AVOID_NEG_TS_DISABLED;
    m->out->max_interleave_delta=AV_TIME_BASE;
    if (!strcmp(m->demux,"mov")) {
        av_dict_set(&opts,"movflags","+use_metadata_tags",0);
        const AVDictionaryEntry *brand=av_dict_get(m->ref->metadata,"major_brand",NULL,0);
        if (brand) av_dict_set(&opts,"brand",brand->value,0);
    }
    if (avformat_write_header(m->out,&opts)<0) STOP("无法保留全部轨道或封装");
    int64_t offset=0;
    for (int k=0;k<count;k++) {
        m->index=k;
        if (open_file(m,inputs[k],&src) || compare(m,src,0)) goto done;
        if (duration[k]!=src->duration) STOP("源片在合并期间发生变化");
        if (copy_clip(m,src,offset,0)) goto done;
        offset+=duration[k];
        avformat_close_input(&src);
    }
    if (av_write_trailer(m->out)<0 || m->out->pb->error<0 || avio_closep(&m->out->pb)<0)
        STOP("输出未完整写入");
    for (unsigned i=0;i<m->ref->nb_streams;i++) {
        Track *t=&m->track[i];
        av_sha_final(t->payload,t->sum);
        av_sha_init(t->payload,256);
    }
    if (tick(m,80) || open_file(m,output,&src) || compare(m,src,1)) goto done;
    if (llabs(src->duration-total)>50000 || src->nb_chapters!=m->out->nb_chapters)
        STOP("成品时长或章节数校验失败");
    for (unsigned i=0;i<src->nb_chapters;i++) {
        AVChapter *a=m->out->chapters[i], *b=src->chapters[i];
        if (llabs(us(a->start,a->time_base)-us(b->start,b->time_base))>2100 ||
            llabs(us(a->end,a->time_base)-us(b->end,b->time_base))>2100 ||
            !tags_equal(a->metadata,b->metadata,0,0)) STOP("成品章节校验失败");
    }
    if (copy_clip(m,src,0,1) || tick(m,100)) goto done;
    status=0;
done:
    av_dict_free(&opts);
    avformat_close_input(&src);
    if (m->track) for (unsigned i=0;i<m->ref->nb_streams;i++) av_free(m->track[i].payload);
    avformat_close_input(&m->ref);
    if (m->out) { avio_closep(&m->out->pb); avformat_free_context(m->out); }
    av_packet_free(&m->packet);
    av_frame_free(&m->frame);
    av_free(m->track);
    av_free(m->hash);
    av_free(duration);
    if (created && status) remove(output);
    return status;
#undef STOP
}
#endif
