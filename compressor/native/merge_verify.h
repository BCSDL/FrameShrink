// Private implementation for packet_scan.cpp. The stream is accepted only
// after the footer and a clean exit. Unsupported input must be rescanned
// from the start by FFprobe, never accepted on the strength of a prefix.
#if LIBAVUTIL_VERSION_MAJOR >= 59
struct MergeTrack {
    AVCodecContext *dec = nullptr;
    std::string first;
    std::map<int, std::string> side;
    int64_t packets = 0, frames = 0;
    ~MergeTrack() { avcodec_free_context(&dec); }
};

static int needs_probe() {
    return std::puts("UNSUPPORTED") < 0 ? 5 : 0;
}

static std::string fraction(AVRational v) {
    return std::to_string(v.num) + "/" + std::to_string(v.den);
}

static bool constant_side(MergeTrack &t, const AVFrame *f) {
    for (int i = 0; i < f->nb_side_data; ++i) {
        auto *d = f->side_data[i];
        if (!d || !d->data || av_dict_count(d->metadata)) return false;
        std::string fields;
        if (d->type == AV_FRAME_DATA_MASTERING_DISPLAY_METADATA) {
            if (d->size < sizeof(AVMasteringDisplayMetadata)) return false;
            const auto &m = *reinterpret_cast<const AVMasteringDisplayMetadata *>(d->data);
            if (!m.has_primaries || !m.has_luminance) return false;
            for (auto &primary : m.display_primaries)
                for (auto &v : primary) fields += "|" + fraction(v);
            for (auto &v : m.white_point) fields += "|" + fraction(v);
            fields += "|" + fraction(m.min_luminance) + "|" + fraction(m.max_luminance);
        } else if (d->type == AV_FRAME_DATA_CONTENT_LIGHT_LEVEL) {
            if (d->size < sizeof(AVContentLightMetadata)) return false;
            const auto &m = *reinterpret_cast<const AVContentLightMetadata *>(d->data);
            fields = "|" + std::to_string(m.MaxCLL) + "|" + std::to_string(m.MaxFALL);
        } else if (d->type != AV_FRAME_DATA_SEI_UNREGISTERED) {
            // Never reduce complex/dynamic metadata to a mere boolean.
            return false;
        }
        // As in FFprobe, unregistered SEI have only a type. Their encoded
        // bytes are covered by the per-packet SHA-256 below.
        auto pair = t.side.emplace(d->type, fields);
        if (!pair.second && pair.first->second != fields) return false;
    }
    return true;
}

static std::string frame_specs(const AVFrame *f, bool video) {
    if (!video) {
        char layout[256] = {};
        if (f->ch_layout.order != AV_CHANNEL_ORDER_UNSPEC) {
            int n = av_channel_layout_describe(&f->ch_layout, layout, sizeof(layout));
            if (n < 0 || n >= int(sizeof(layout)) || std::strpbrk(layout, "|\r\n")) return {};
        }
        const auto *fmt = av_get_sample_fmt_name(AVSampleFormat(f->format));
        return fmt ? std::string("A|") + fmt + "|" + std::to_string(f->ch_layout.nb_channels)
                     + "|" + layout + "|" + std::to_string(f->sample_rate) : "";
    }
    const char *fmt = av_get_pix_fmt_name(AVPixelFormat(f->format));
    if (!fmt || f->sample_aspect_ratio.num <= 0 || f->sample_aspect_ratio.den <= 0) return {};
    std::string spec = "V|" + std::to_string(f->width) + "|" + std::to_string(f->height)
                     + "|" + fmt + "|" + std::to_string(f->sample_aspect_ratio.num) + ":"
                     + std::to_string(f->sample_aspect_ratio.den);
    spec += (f->flags & AV_FRAME_FLAG_INTERLACED) ? "|1" : "|0";
    spec += (f->flags & AV_FRAME_FLAG_TOP_FIELD_FIRST) ? "|1" : "|0";
    for (auto *name : {av_color_range_name(f->color_range), av_color_space_name(f->colorspace),
                       av_color_primaries_name(f->color_primaries), av_color_transfer_name(f->color_trc),
                       av_chroma_location_name(f->chroma_location)}) {
        if (!name) return {};
        spec += "|";
        spec += name;
    }
    for (auto edge : {f->crop_top, f->crop_bottom, f->crop_left, f->crop_right})
        spec += "|" + std::to_string(edge);
    return spec;
}

// 0 = done, 1 = unrepresented metadata, -1 = invalid or decode failure.
static int decode_merge(MergeTrack &t, AVFrame *frame, AVPacket *packet, int i, AVRational base) {
    bool video = t.dec->codec_type == AVMEDIA_TYPE_VIDEO;
    if (avcodec_send_packet(t.dec, packet) < 0) return -1;
    for (;;) {
        int rc = avcodec_receive_frame(t.dec, frame);
        if (rc == AVERROR_EOF) return packet ? -1 : 0;
        if (rc == AVERROR(EAGAIN)) return packet ? 0 : -1;
        if (rc < 0 || frame->decode_error_flags || (frame->flags & AV_FRAME_FLAG_CORRUPT)) return -1;
        std::string spec = frame_specs(frame, video);
        if (spec.empty() || !constant_side(t, frame)) return 1;
        if (!t.frames) t.first = spec;
        if (spec != t.first) return -1;
        ++t.frames;
        if (video) {
            if (frame->pts == AV_NOPTS_VALUE) return -1;
            std::string row = "F|" + std::to_string(i) + "|";
            stamp(row, frame->pts, base, false);
            if (std::puts(row.c_str()) < 0) return -1;
        }
        av_frame_unref(frame);
    }
}

static int verify_merge(AVFormatContext *in, AVPacket *packet) {
    if (!in->iformat || !std::strstr(in->iformat->name, "matroska")) return needs_probe();
    const unsigned count = in->nb_streams;
    std::vector<MergeTrack> tracks(count);
    for (unsigned i = 0; i < count; ++i) {
        auto *s = in->streams[i];
        const auto *p = s->codecpar;
        const bool video = p->codec_type == AVMEDIA_TYPE_VIDEO && p->codec_id == AV_CODEC_ID_HEVC;
        if (!video && !(p->codec_type == AVMEDIA_TYPE_AUDIO && p->codec_id == AV_CODEC_ID_PCM_F32LE))
            return needs_probe();
        auto *decoder = avcodec_find_decoder(p->codec_id);
        if (!decoder) return needs_probe();
        auto *dec = tracks[i].dec = avcodec_alloc_context3(decoder);
        if (!dec || avcodec_parameters_to_context(dec, p) < 0) return 7;
        dec->err_recognition = AV_EF_EXPLODE;
        dec->pkt_timebase = s->time_base;
        dec->thread_count = video ? 6 : 1;
        // Leave apply_cropping at its default, like FFprobe.
        if (avcodec_open2(dec, decoder, nullptr) < 0) return 7;
    }
    auto release = [](AVFrame *f) { av_frame_free(&f); };
    std::unique_ptr<AVFrame, decltype(release)> frame(av_frame_alloc(), release);
    std::unique_ptr<AVSHA, decltype(&av_free)> sha(av_sha_alloc(), av_free);
    if (!frame || !sha || std::puts("FSV1") < 0) return 7;
    std::string row;
    row.reserve(130);
    int rc;
    while ((rc = av_read_frame(in, packet)) >= 0) {
        int i = packet->stream_index;
        if (i < 0 || unsigned(i) >= count || in->nb_streams != count || packet->size < 1 ||
            !packet->data || packet->pts == AV_NOPTS_VALUE || (packet->flags & AV_PKT_FLAG_CORRUPT)) return 7;
        for (int k = 0; k < packet->side_data_elems; ++k) {
            auto type = packet->side_data[k].type;
            if (type == AV_PKT_DATA_NEW_EXTRADATA || type == AV_PKT_DATA_PARAM_CHANGE) return 7;
        }
        if (packet->side_data_elems) return needs_probe();
        auto &t = tracks[i];
        auto tb = in->streams[i]->time_base;
        row = "P|"; number(row, i); row += '|';
        stamp(row, packet->pts, tb, false); row += '|';
        stamp(row, packet->duration, tb, true); row += '|';
        number(row, packet->flags & (AV_PKT_FLAG_KEY | AV_PKT_FLAG_DISCARD)); row += '|';
        uint8_t digest[32];
        if (av_sha_init(sha.get(), 256)) return 7;
        av_sha_update(sha.get(), packet->data, packet->size);
        av_sha_final(sha.get(), digest);
        static const char hex[] = "0123456789abcdef";
        for (auto b : digest) { row += hex[b >> 4]; row += hex[b & 15]; }
        if (std::puts(row.c_str()) < 0) return 5;
        ++t.packets;
        int result = decode_merge(t, frame.get(), packet, i, tb);
        if (result) return result > 0 ? needs_probe() : 7;
        av_packet_unref(packet);
    }
    if (rc != AVERROR_EOF || in->pb->error < 0 || in->nb_streams != count) return 7;
    for (unsigned i = 0; i < count; ++i) {
        auto &t = tracks[i];
        int result = decode_merge(t, frame.get(), nullptr, i, in->streams[i]->time_base);
        if (result) return result > 0 ? needs_probe() : 7;
        if (t.frames <= 0 || t.packets <= 0) return 7;
        if (std::printf("T|%u|%lld|%lld|%s\n", i, (long long)t.packets, (long long)t.frames, t.first.c_str()) < 0)
            return 5;
        for (auto &kv : t.side) {
            const char *name = av_frame_side_data_name(AVFrameSideDataType(kv.first));
            if (!name || std::printf("S|%u|%s%s\n", i, name, kv.second.c_str()) < 0) return 5;
        }
    }
    return std::puts("END") < 0 || std::fflush(stdout) ? 5 : 0;
}
#else
static int verify_merge(AVFormatContext *, AVPacket *) { return std::puts("UNSUPPORTED") < 0 ? 5 : 0; }
#endif
