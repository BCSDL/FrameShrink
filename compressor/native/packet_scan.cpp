// Streaming packet inspector. Keep ffprobe's compact field order and precision.
// Only --verify-merge enables decoding. No network inputs.
#include <charconv>
#include <cstdint>
#include <cstdio>
#include <cstring>
#include <memory>
#include <string>
#include <vector>
#ifdef _WIN32
#ifndef NOMINMAX
#define NOMINMAX
#endif
#include <windows.h>
#include <fcntl.h>
#include <io.h>
#endif
extern "C" {
#include <libavcodec/avcodec.h>
#include <libavformat/avformat.h>
#include <libavutil/avutil.h>
#include <libavutil/mastering_display_metadata.h>
#include <libavutil/sha.h>
#include <libavutil/pixdesc.h>
#include <libavutil/channel_layout.h>
}
#include <algorithm>
#include <array>
#include <map>

namespace {
using Byte = std::uint8_t;

// Decode just enough SEI syntax to identify registered T.35 HDR payloads.
// Legacy unregistered user data and closed captions must not be flagged.
static const char *registered_hdr(const Byte *p, size_t n) {
    if (n >= 6 && !std::memcmp(p, "\xb5\x00\x3c\x00\x01\x04", 6)) return "HDR10+";
    if (n >= 5 && !std::memcmp(p, "\x26\x00\x04\x00\x05", 5)) return "HDR Vivid";
    if (n >= 7 && !std::memcmp(p, "\xb5\x00\x3b\x00\x00\x08\x00", 7)) return "DOVI";
    return nullptr;
}

static bool sei_size(const Byte *&p, const Byte *end, size_t &value) {
    value = 0;
    while (p < end) {
        unsigned b = *p++;
        if (value > SIZE_MAX - b) return false;
        value += b;
        if (b < 255) return true;
    }
    return false;
}
// A null row means the fast index mode. Extraction retains the full T.35
// message (including country and provider) without NAL/SEI framing.
struct Dynamic {
    std::string *row;
    unsigned pictures = 0;
    bool plus = false, vivid = false;
    bool append(const char *label, const Byte *payload, size_t n) {
        if (!std::strcmp(label, "HDR10+")) plus = true;
        else if (!std::strcmp(label, "HDR Vivid")) vivid = true;
        else return false;
        if (!row) return true;
        if (n > 65536 || row->size() + n * 2 + 1 > 262144) return false;
        static constexpr char hex[] = "0123456789abcdef";
        row->push_back('|');
        for (size_t i = 0; i < n; ++i) {
            row->push_back(hex[payload[i] >> 4]);
            row->push_back(hex[payload[i] & 15]);
        }
        return true;
    }
};

static const char *inspect_sei(const Byte *data, size_t size, Dynamic &dynamic) {
    // Only allocate for SEI, not for the much larger slices. Refuse to
    // trust unusually large messages as evidence that no HDR is present.
    if (size > 16 * 1024 * 1024) return "Dynamic HDR unchecked SEI";
    if (!size) return "Dynamic HDR unchecked SEI";
    std::vector<Byte> rbsp;
    rbsp.reserve(size);
    int zeroes = 0;
    for (size_t i = 0; i < size; ++i) {
        Byte c = data[i];
        if (zeroes >= 2 && c == 3) {
            if (i + 1 == size || data[i + 1] > 3) return "Dynamic HDR invalid escape";
            zeroes = 0;
            continue;
        }
        rbsp.push_back(c);
        zeroes = c == 0 ? zeroes + 1 : 0;
    }
    const Byte *p = rbsp.data(), *end = p + rbsp.size();
    while (p < end) {
        if (*p == 0x80) {
            const Byte *tail = p + 1;
            while (tail < end && !*tail) ++tail;
            if (tail == end) return nullptr;
        }
        size_t kind, length;
        if (!sei_size(p, end, kind) || !sei_size(p, end, length) || length > size_t(end - p))
            return "Dynamic HDR malformed SEI";
        if (kind == 4) {
            if (const char *hdr = registered_hdr(p, length)) {
                if (!dynamic.append(hdr, p, length)) return "DOVI or excessive Dynamic HDR data";
            }
        }
        p += length;
    }
    return "Dynamic HDR malformed SEI";
}

static const char *inspect_nal(const Byte *p, size_t n, bool hevc, Dynamic &dynamic) {
    if (n < (hevc ? 2u : 1u)) return "Dynamic HDR invalid NAL";
    unsigned type = hevc ? (p[0] >> 1) & 63 : p[0] & 31;
    if (hevc && dynamic.row) {
        if ((p[0] & 0x81) || (p[1] & 0xf8) || !(p[1] & 7)) return "Dynamic HDR multilayer NAL";
        if (type < 32 && n > 2 && (p[2] & 0x80)) ++dynamic.pictures;
    }
    // HEVC unspecified NAL 62 is used for Dolby Vision RPU.
    if (hevc && type == 62 && n > 2) return "DOVI RPU";
    if (hevc && (type == 39 || type == 40)) return inspect_sei(p + 2, n - 2, dynamic);
    if (!hevc && type == 6) return inspect_sei(p + 1, n - 1, dynamic);
    return nullptr;
}

static const Byte *prefix(const Byte *p, const Byte *end) {
    while (end - p >= 3) {
        const auto *q = static_cast<const Byte *>(std::memchr(p + 2, 1, size_t(end - p - 2)));
        if (!q) break;
        if (!q[-2] && !q[-1]) return q - 2;
        p = q - 1;
    }
    return end;
}

static const char *inspect_video(const AVCodecParameters *par, const Byte *p, size_t n, Dynamic &dynamic) {
    const bool hevc = par->codec_id == AV_CODEC_ID_HEVC;
    if (!n || !p || (!hevc && par->codec_id != AV_CODEC_ID_H264)) return nullptr;
    const Byte *end = p + n;
    // hvcC and avcC store the NAL length prefix width in different bytes.
    int offset = hevc ? 21 : 4;
    if (par->extradata_size > offset && par->extradata && par->extradata[0] == 1) {
        size_t width = (par->extradata[offset] & 3) + 1;
        while (size_t(end - p) >= width) {
            size_t len = 0;
            for (size_t i = 0; i < width; ++i) len = (len << 8) | *p++;
            if (len > size_t(end - p)) return "Dynamic HDR unchecked NAL";
            if (const char *hdr = inspect_nal(p, len, hevc, dynamic)) return hdr;
            p += len;
        }
        return p == end ? nullptr : "Dynamic HDR unchecked NAL";
    }
    for (const Byte *start = prefix(p, end); start != end;) {
        const Byte *nal = start + 3;
        start = prefix(nal, end);
        if (const char *hdr = inspect_nal(nal, size_t(start - nal), hevc, dynamic)) return hdr;
    }
    return nullptr;
}

static void number(std::string &row, int value) {
    char buf[32];
    auto result = std::to_chars(buf, buf + sizeof(buf), value);
    row.append(buf, result.ptr);
}
static void stamp(std::string &row, int64_t value, AVRational base, bool duration) {
    if (value == AV_NOPTS_VALUE || (duration && !value)) {
        row.append("N/A");
        return;
    }
    // FFprobe's time fields are six-digit fixed decimals, based on av_q2d.
    char buf[96];
    double t = value * av_q2d(base);
    auto result = std::to_chars(buf, buf + sizeof(buf), t, std::chars_format::fixed, 6);
    if (result.ec == std::errc{}) row.append(buf, result.ptr);
    else row.append("N/A");
}
static void side(std::string &row, const char *name) {
    row += '|';
    row.append(name ? name : "unknown");
}
static bool emit(const AVPacket *pkt, const AVStream *st, std::string &row) {
    row.clear();
    number(row, pkt->stream_index);
    row += '|';
    stamp(row, pkt->pts, st->time_base, false);
    row += '|';
    stamp(row, pkt->duration, st->time_base, true);
    row += '|';
    number(row, pkt->size);
    row += '|';
    row += pkt->flags & AV_PKT_FLAG_KEY ? 'K' : '_';
    row += pkt->flags & AV_PKT_FLAG_DISCARD ? 'D' : '_';
    row += pkt->flags & AV_PKT_FLAG_CORRUPT ? 'C' : '_';
    for (int i = 0; i < pkt->side_data_elems; ++i) {
        const auto &item = pkt->side_data[i];
        side(row, av_packet_side_data_name(item.type));
        if (item.type == AV_PKT_DATA_DOVI_CONF) side(row, "DOVI");
        if (item.type == AV_PKT_DATA_DYNAMIC_HDR10_PLUS) side(row, "HDR10+");
    }
    Dynamic dynamic{nullptr};
    if (const char *error = inspect_video(st->codecpar, pkt->data, size_t(pkt->size), dynamic)) side(row, error);
    if (dynamic.plus) side(row, "HDR10+");
    if (dynamic.vivid) side(row, "HDR Vivid");
    row += '\n';
    return std::fwrite(row.data(), 1, row.size(), stdout) == row.size();
}

static bool emit_dynamic(const AVPacket *pkt, const AVStream *st, std::string &row) {
    if (pkt->pts == AV_NOPTS_VALUE || (pkt->flags & AV_PKT_FLAG_CORRUPT) ||
        av_packet_get_side_data(pkt, AV_PKT_DATA_DOVI_CONF, nullptr) ||
        av_packet_get_side_data(pkt, AV_PKT_DATA_ENCRYPTION_INFO, nullptr) ||
        av_packet_get_side_data(pkt, AV_PKT_DATA_NEW_EXTRADATA, nullptr)) return false;
    row.clear();
    stamp(row, pkt->pts, st->time_base, false);
    Dynamic messages{&row};
    if (inspect_video(st->codecpar, pkt->data, size_t(pkt->size), messages) || messages.pictures != 1)
        return false;
    if (!messages.plus && !messages.vivid) row += '|';
    row += '\n';
    return std::fwrite(row.data(), 1, row.size(), stdout) == row.size();
}

#include "merge_verify.h"

static int packets(const char *path, bool dynamic, bool verify) {
    av_log_set_level(AV_LOG_ERROR);
    AVFormatContext *in = nullptr;
    AVDictionary *options = nullptr;
    av_dict_set(&options, "protocol_whitelist", "file", 0);
    av_dict_set(&options, "enable_drefs", "0", 0);
    int status = avformat_open_input(&in, path, nullptr, &options);
    av_dict_free(&options);
    if (status < 0) return 2;
    auto close_movie = [](AVFormatContext *file) { avformat_close_input(&file); };
    std::unique_ptr<AVFormatContext, decltype(close_movie)> movie(in, close_movie);
    auto release = [](AVPacket *packet) { av_packet_free(&packet); };
    std::unique_ptr<AVPacket, decltype(release)> packet(av_packet_alloc(), release);
    if (!packet || !in->pb || avformat_find_stream_info(in, nullptr) < 0) return 3;
    if (verify) return verify_merge(in, packet.get());
    int video = -1;
    if (dynamic) {
        if (!in->iformat || !std::strstr(in->iformat->name, "matroska")) return 6;
        for (unsigned i = 0; i < in->nb_streams; ++i) {
            const auto &st = *in->streams[i];
            if (st.codecpar->codec_type != AVMEDIA_TYPE_VIDEO || st.disposition & AV_DISPOSITION_ATTACHED_PIC)
                continue;
            if (video >= 0 || st.codecpar->codec_id != AV_CODEC_ID_HEVC) return 6;
#if LIBAVCODEC_VERSION_MAJOR >= 61
            if (av_packet_side_data_get(st.codecpar->coded_side_data, st.codecpar->nb_coded_side_data,
                                        AV_PKT_DATA_DOVI_CONF)) return 6;
#endif
            video = int(i);
        }
        if (video < 0) return 6;
    }
    std::string row;
    row.reserve(128);
    bool any = false;
    while ((status = av_read_frame(in, packet.get())) >= 0) {
        int i = packet->stream_index;
        if (i < 0 || unsigned(i) >= in->nb_streams || packet->size < 0) return 4;
        if (!dynamic || i == video) {
            if (!(dynamic ? emit_dynamic : emit)(packet.get(), in->streams[i], row)) return 4;
            any = true;
        }
        av_packet_unref(packet.get());
    }
    if (!any || status != AVERROR_EOF || in->pb->error < 0 || std::fflush(stdout)) return 5;
    return 0;
}
}  // namespace

#ifndef FS_SCAN_TEST
#ifdef _WIN32
int wmain(int argc, wchar_t **argv) {
    bool dynamic = argc == 3 && !lstrcmpW(argv[1], L"--dynamic");
    bool verify = argc == 3 && !lstrcmpW(argv[1], L"--verify-merge");
    if (!dynamic && !verify && argc != 2) return 1;
    int n = WideCharToMultiByte(CP_UTF8, WC_ERR_INVALID_CHARS, argv[argc - 1], -1, nullptr, 0, nullptr, nullptr);
    if (n <= 0) return 1;
    std::vector<char> path(n);
    if (!WideCharToMultiByte(CP_UTF8, WC_ERR_INVALID_CHARS, argv[argc - 1], -1, path.data(), n, nullptr, nullptr)) return 1;
    _setmode(_fileno(stdout), _O_BINARY);
    return packets(path.data(), dynamic, verify);
}
#else
int main(int argc, char **argv) {
    bool dynamic = argc == 3 && !std::strcmp(argv[1], "--dynamic");
    bool verify = argc == 3 && !std::strcmp(argv[1], "--verify-merge");
    return argc == 2 || dynamic || verify ? packets(argv[argc - 1], dynamic, verify) : 1;
}
#endif
#endif
