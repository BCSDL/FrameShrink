// AVCodec Kit operations on local, seekable FDs. File handles are held by
// the awaiting ArkTS caller. No path access, subprocesses or WebView copies.
#include "display.h"
#include "napi/native_api.h"
#include <multimedia/player_framework/native_avcapability.h>
#include <multimedia/player_framework/native_avcodec_base.h>
#include <multimedia/player_framework/native_avdemuxer.h>
#include <multimedia/player_framework/native_avmuxer.h>
#include <multimedia/player_framework/native_avsource.h>
#include <atomic>
#include <cerrno>
#include <cmath>
#include <cstring>
#include <memory>
#include <sys/stat.h>
#include <unistd.h>
#include <vector>

namespace {
std::atomic<bool> busy{}, cancelled{};
std::atomic<int> progress{};

void require(bool ok, const char *reason)
{
    if (cancelled) throw std::runtime_error("已取消");
    if (!ok) throw std::runtime_error(reason);
}

struct Stamp {
    struct stat s{};
    explicit Stamp(int fd)
    {
        require(fstat(fd, &s) == 0 && S_ISREG(s.st_mode) && s.st_size >= 0, "请选择可随机读取的本机文件");
    }
    void verify(int fd) const
    {
        Stamp now(fd);
        require(s.st_size == now.s.st_size && s.st_mtim.tv_sec == now.s.st_mtim.tv_sec &&
            s.st_mtim.tv_nsec == now.s.st_mtim.tv_nsec, "处理期间文件发生变化");
    }
};

void readAt(int fd, int64_t offset, uint8_t *buf, size_t n)
{
    while (n) {
        auto r = pread(fd, buf, n, offset);
        if (r < 0 && errno == EINTR) continue;
        require(r > 0, "文件读取失败");
        offset += r;
        n -= r;
        buf += r;
    }
}

void copyDisplay(int source, int dest, int64_t size, const display::Patch &patch)
{
    std::vector<uint8_t> chunk(1 << 20);
    int64_t pos = 0;
    while (pos < size) {
        size_t n = std::min<int64_t>(size - pos, chunk.size());
        readAt(source, pos, chunk.data(), n);
        size_t done = 0;
        while (done < n) {
            auto r = pwrite(dest, chunk.data() + done, n - done, pos + done);
            if (r < 0 && errno == EINTR) continue;
            require(r > 0, "临时文件写入失败，请检查可用空间");
            done += r;
        }
        pos += n;
        progress = int(50.0 * pos / size);
    }
    require(pwrite(dest, patch.data.data(), patch.data.size(), patch.offset) ==
        ssize_t(patch.data.size()) && fsync(dest) == 0, "方向写入失败");
}

// Check the entire byte range, including the expected replacement bytes.
void compareFiles(int source, int dest, int64_t size, const display::Patch *patch = nullptr)
{
    Stamp result(dest);
    require(size > 0 && result.s.st_size == size, "保存的文件大小异常");
    std::vector<uint8_t> a(1 << 20), b(a.size());
    for (int64_t offset = 0; offset < size;) {
        size_t n = std::min<int64_t>(size - offset, a.size());
        readAt(source, offset, a.data(), n);
        readAt(dest, offset, b.data(), n);
        if (patch) {
            auto start = std::max(patch->offset, offset);
            auto end = std::min<int64_t>(offset + n, patch->offset + patch->data.size());
            if (start < end) std::memcpy(a.data() + (start - offset),
                patch->data.data() + (start - patch->offset), end - start);
        }
        require(!std::memcmp(a.data(), b.data(), n), "文件逐字节复核失败");
        offset += n;
        progress = patch ? 50 + int(49.0 * offset / size) : int(99.0 * offset / size);
    }
    result.verify(dest);
}

template<auto destroy>
struct Release {
    template<class T> void operator()(T *object) const { destroy(object); }
};
using Format = std::unique_ptr<OH_AVFormat, Release<OH_AVFormat_Destroy>>;
using Source = std::unique_ptr<OH_AVSource, Release<OH_AVSource_Destroy>>;
using Demux = std::unique_ptr<OH_AVDemuxer, Release<OH_AVDemuxer_Destroy>>;
using Buffer = std::unique_ptr<OH_AVBuffer, Release<OH_AVBuffer_Destroy>>;
using Mux = std::unique_ptr<OH_AVMuxer, Release<OH_AVMuxer_Destroy>>;

int field(OH_AVFormat *fmt, const char *key)
{
    int32_t value;
    return OH_AVFormat_GetIntValue(fmt, key, &value) ? value : -1;
}
std::string text(OH_AVFormat *fmt, const char *key)
{
    const char *value = nullptr;
    return OH_AVFormat_GetStringValue(fmt, key, &value) && value ? value : "";
}

struct Movie {
    Source source;
    std::vector<Format> formats;
    int video = -1, audio = -1;
    int64_t duration = 0;
    explicit Movie(int fd)
    {
        source.reset(OH_AVSource_CreateWithFD(fd, 0, Stamp(fd).s.st_size));
        require(bool(source), "AVCodec Kit 无法读取此封装");
        Format fmt(OH_AVSource_GetSourceFormat(source.get()));
        require(bool(fmt), "无法读取媒体信息");
        int count = field(fmt.get(), OH_MD_KEY_TRACK_COUNT);
        require(count > 0 && count <= 64, "轨道数量不可用");
        OH_AVFormat_GetLongValue(fmt.get(), OH_MD_KEY_DURATION, &duration);
        for (int i = 0; i < count; i++) {
            formats.emplace_back(OH_AVSource_GetTrackFormat(source.get(), i));
            auto track = formats.back().get();
            require(track != nullptr, "无法读取全部轨道规格");
            int type = field(track, OH_MD_KEY_TRACK_TYPE);
            if (type == MEDIA_TYPE_VID && video < 0) video = i;
            if (type == MEDIA_TYPE_AUD && audio < 0) audio = i;
        }
    }
    OH_AVFormat *at(int index) { return formats.at(index).get(); }
    void requirePair(bool encoded = false)
    {
        require(video >= 0 && audio >= 0 && formats.size() == 2 && duration > 0,
            "保留音频模式仅支持一条视频和一条 AAC 音轨");
        require(text(at(audio), OH_MD_KEY_CODEC_MIME) == OH_AVCODEC_MIMETYPE_AUDIO_AAC,
            "此音频格式暂不支持原样回封");
        if (encoded) require(text(at(video), OH_MD_KEY_CODEC_MIME) == OH_AVCODEC_MIMETYPE_VIDEO_AVC,
            "系统未按要求输出 H.264");
    }
};

// Consult the actual stream's size/rate or channel count/sample rate. This
// is a capability hint, not a promise about profiles or DRM playback.
std::string support(OH_AVFormat *track, bool encode)
{
    std::string mime = text(track, OH_MD_KEY_CODEC_MIME);
    if (mime.empty()) return "未知";
    std::string result;
    for (auto category : {HARDWARE, SOFTWARE}) {
        auto cap = OH_AVCodec_GetCapabilityByCategory(mime.c_str(), encode, category);
        if (!cap || OH_AVCapability_IsHardware(cap) != (category == HARDWARE)) continue;
        if (field(track, OH_MD_KEY_TRACK_TYPE) == MEDIA_TYPE_VID) {
            int width = field(track, OH_MD_KEY_WIDTH), height = field(track, OH_MD_KEY_HEIGHT);
            if (width <= 0 || height <= 0 || !OH_AVCapability_IsVideoSizeSupported(cap, width, height)) continue;
            double fps;
            if (OH_AVFormat_GetDoubleValue(track, OH_MD_KEY_FRAME_RATE, &fps) && fps > 0 &&
                (fps > INT32_MAX || !OH_AVCapability_AreVideoSizeAndFrameRateSupported(
                    cap, width, height, int32_t(std::ceil(fps))))) continue;
        } else if (field(track, OH_MD_KEY_TRACK_TYPE) == MEDIA_TYPE_AUD) {
            int channels = field(track, OH_MD_KEY_AUD_CHANNEL_COUNT);
            int rate = field(track, OH_MD_KEY_AUD_SAMPLE_RATE);
            OH_AVRange range{};
            const int32_t *rates = nullptr;
            uint32_t count = 0;
            if (channels < 1 || rate < 1 ||
                OH_AVCapability_GetAudioChannelCountRange(cap, &range) != AV_ERR_OK ||
                channels < range.minVal || channels > range.maxVal ||
                OH_AVCapability_GetAudioSupportedSampleRates(cap, &rates, &count) != AV_ERR_OK ||
                !rates || std::find(rates, rates + count, rate) == rates + count) continue;
        } else return "未知";
        if (!result.empty()) result += "/";
        result += category == HARDWARE ? "硬件" : "软件";
    }
    return result.empty() ? "未报告支持" : result;
}

struct Reader {
    Demux demux;
    Buffer sample;
    OH_AVCodecBufferAttr attr{};
    int track;
    uint64_t packets = 0;
    Reader(Movie &movie, int index) : track(index)
    {
        demux.reset(OH_AVDemuxer_CreateWithSource(movie.source.get()));
        require(demux && OH_AVDemuxer_SelectTrackByID(demux.get(), track) == AV_ERR_OK, "无法选取轨道");
        int bytes = field(movie.at(index), OH_MD_KEY_MAX_INPUT_SIZE);
        require(bytes <= 32 * 1024 * 1024, "单个压缩包过大");
        sample.reset(OH_AVBuffer_Create(std::max(bytes, index == movie.audio ? 256 * 1024 : 8 * 1024 * 1024)));
        require(bool(sample), "无法分配媒体缓冲区");
    }
    bool next()
    {
        require(OH_AVDemuxer_ReadSampleBuffer(demux.get(), track, sample.get()) == AV_ERR_OK &&
            OH_AVBuffer_GetBufferAttr(sample.get(), &attr) == AV_ERR_OK, "读取媒体包失败");
        if (attr.flags & AVCODEC_BUFFER_FLAGS_EOS) {
            require(packets && !attr.size, "轨道为空或结束标识异常");
            return false;
        }
        require(!(attr.flags & AVCODEC_BUFFER_FLAGS_INCOMPLETE_FRAME) && attr.size > 0 && attr.offset >= 0 &&
            int64_t(attr.size) + attr.offset <= OH_AVBuffer_GetCapacity(sample.get()) &&
            OH_AVBuffer_GetAddr(sample.get()), "无法验证媒体包");
        ++packets;
        return true;
    }
};

void sameTime(OH_AVFormat *a, OH_AVFormat *b, const char *key)
{
    int64_t x = 0, y = 0;
    require(OH_AVFormat_GetLongValue(a, key, &x) == OH_AVFormat_GetLongValue(b, key, &y) && x == y,
        "回封后声道布局或时间信息发生变化");
}

void verifyTrack(int expectedFd, int actualFd, int expectedId, int actualId)
{
    Movie expected(expectedFd), actual(actualFd);
    auto a = expected.at(expectedId), b = actual.at(actualId);
    require(text(a, OH_MD_KEY_CODEC_MIME) == text(b, OH_MD_KEY_CODEC_MIME) &&
        text(a, OH_MD_KEY_LANGUAGE) == text(b, OH_MD_KEY_LANGUAGE), "轨道编码或语言发生变化");
    for (auto key : {OH_MD_KEY_TRACK_TYPE, OH_MD_KEY_WIDTH, OH_MD_KEY_HEIGHT, OH_MD_KEY_ROTATION,
            OH_MD_KEY_PROFILE, OH_MD_KEY_AUD_CHANNEL_COUNT, OH_MD_KEY_AUD_SAMPLE_RATE,
            OH_MD_KEY_BITS_PER_CODED_SAMPLE, OH_MD_KEY_AUDIO_SAMPLE_FORMAT, OH_MD_KEY_COLOR_PRIMARIES,
            OH_MD_KEY_RANGE_FLAG, OH_MD_KEY_MATRIX_COEFFICIENTS, OH_MD_KEY_TRANSFER_CHARACTERISTICS})
        require(field(a, key) == field(b, key), "回封后轨道规格发生变化");
    for (auto key : {OH_MD_KEY_CHANNEL_LAYOUT, OH_MD_KEY_TRACK_START_TIME, OH_MD_KEY_DURATION})
        sameTime(a, b, key);
    for (auto key : {OH_MD_KEY_VIDEO_SAR, OH_MD_KEY_FRAME_RATE}) {
        double x = 0, y = 0;
        require(OH_AVFormat_GetDoubleValue(a, key, &x) == OH_AVFormat_GetDoubleValue(b, key, &y) && x == y,
            "回封后像素比例或帧率发生变化");
    }
    uint8_t *x = nullptr, *y = nullptr;
    size_t nx = 0, ny = 0;
    require(OH_AVFormat_GetBuffer(a, OH_MD_KEY_CODEC_CONFIG, &x, &nx) &&
        OH_AVFormat_GetBuffer(b, OH_MD_KEY_CODEC_CONFIG, &y, &ny) && nx && nx == ny && x && y &&
        !std::memcmp(x, y, nx), "编码初始化数据不一致或不可读");
    Reader original(expected, expectedId), output(actual, actualId);
    while (original.next()) {
        auto &left = original.attr, &right = output.attr;
        require(output.next() && left.size == right.size && left.flags == right.flags && left.pts == right.pts &&
            !std::memcmp(OH_AVBuffer_GetAddr(original.sample.get()) + left.offset,
                OH_AVBuffer_GetAddr(output.sample.get()) + right.offset, left.size), "回封后媒体包或时间戳不一致");
        Format before(OH_AVBuffer_GetParameter(original.sample.get()));
        Format after(OH_AVBuffer_GetParameter(output.sample.get()));
        require(before && after, "无法核对包的时间信息");
        sameTime(before.get(), after.get(), OH_MD_KEY_DECODING_TIMESTAMP);
        sameTime(before.get(), after.get(), OH_MD_KEY_BUFFER_DURATION);
    }
    require(!output.next(), "回封后存在额外媒体包");
}

void restore(int source, int encoded, int dest)
{
    Movie in(source), video(encoded);
    in.requirePair();
    video.requirePair(true);
    require(std::abs(in.duration - video.duration) <= 120000, "系统视频时长变化过大");
    Mux mux(OH_AVMuxer_Create(dest, AV_OUTPUT_FORMAT_MPEG_4));
    require(bool(mux), "系统不支持此 MP4 封装");
    int rotation = field(video.at(video.video), OH_MD_KEY_ROTATION);
    if (rotation > 0) require(OH_AVMuxer_SetRotation(mux.get(), rotation) == AV_ERR_OK, "无法保留显示方向");
    for (int i = 0; i < 2; i++) {
        int32_t id = -1;
        auto track = i == in.audio ? in.at(in.audio) : video.at(video.video);
        require(OH_AVMuxer_AddTrack(mux.get(), &id, track) == AV_ERR_OK && id == i, "无法按原顺序添加轨道");
    }
    require(OH_AVMuxer_Start(mux.get()) == AV_ERR_OK, "回封启动失败");
    Reader v(video, video.video), a(in, in.audio);
    bool haveVideo = v.next(), haveAudio = a.next();
    while (haveAudio || haveVideo) {
        bool sound = haveAudio && (!haveVideo || a.attr.pts <= v.attr.pts);
        auto &reader = sound ? a : v;
        require(OH_AVMuxer_WriteSampleBuffer(mux.get(), sound ? in.audio : in.video, reader.sample.get()) == AV_ERR_OK,
            "回封失败，请检查可用空间和设备支持");
        progress = int(60 * std::clamp(double(reader.attr.pts) / in.duration, 0.0, 1.0));
        (sound ? haveAudio : haveVideo) = reader.next();
    }
    require(OH_AVMuxer_Stop(mux.get()) == AV_ERR_OK, "回封未完整结束");
    mux.reset();
    require(fsync(dest) == 0, "回封写入失败");
    Movie result(dest);
    result.requirePair(true);
    require(result.audio == in.audio && std::abs(result.duration - in.duration) <= 120000,
        "轨道顺序或时长发生变化");
    verifyTrack(source, dest, in.audio, result.audio);
    progress = 80;
    verifyTrack(encoded, dest, video.video, result.video);
}

struct Task {
    int32_t source, video, dest, mode;
    napi_async_work work{};
    napi_deferred deferred{};
    int64_t audioBytes = 0;
    std::string description, error;
    void execute()
    {
        Stamp initial(source);
        int64_t size = initial.s.st_size;
        require(size > 0, "原文件为空");
        if (mode == 0) {
            Movie in(source);
            for (size_t i = 0; i < in.formats.size(); ++i) {
                auto fmt = in.at(i);
                int type = field(fmt, OH_MD_KEY_TRACK_TYPE);
                description += "#" + std::to_string(i + 1) + " " + text(fmt, OH_MD_KEY_CODEC_MIME);
                if (type == MEDIA_TYPE_VID) {
                    description += " " + std::to_string(field(fmt, OH_MD_KEY_WIDTH)) + "×" +
                        std::to_string(field(fmt, OH_MD_KEY_HEIGHT));
                } else if (type == MEDIA_TYPE_AUD) {
                    description += " " + std::to_string(field(fmt, OH_MD_KEY_AUD_CHANNEL_COUNT)) + " 声道 " +
                        std::to_string(field(fmt, OH_MD_KEY_AUD_SAMPLE_RATE)) + " Hz";
                }
                description += "\n解码 " + support(fmt, false) + " · 编码 " + support(fmt, true) + "\n";
            }
        } else if (mode == 8) {
            Movie in(source);
            if (in.formats.size() == 1) {
                require(in.video == 0, "未找到视频轨");
            } else {
                in.requirePair();
                Reader reader(in, in.audio);
                while (reader.next()) {
                    require(audioBytes <= size - reader.attr.size, "音轨大小异常");
                    audioBytes += reader.attr.size;
                    progress = int(99 * std::clamp(double(reader.attr.pts) / in.duration, 0.0, 1.0));
                }
            }
        } else {
            Stamp output(dest);
            require(initial.s.st_dev != output.s.st_dev || initial.s.st_ino != output.s.st_ino, "不能覆盖原片");
            if (mode == 6) {
                Stamp encoded(video);
                require(output.s.st_size == 0 && encoded.s.st_size > 0, "回封需要新的空文件");
                restore(source, video, dest);
                encoded.verify(video);
            } else if (mode == 7) {
                compareFiles(source, dest, size);
            } else {
                require(output.s.st_size == 0, "方向导出需要新的空文件");
                Movie original(source);
                auto patch = display::make([&](int64_t offset, uint8_t *buf, size_t n) {
                    readAt(source, offset, buf, n);
                }, size, mode);
                require(original.video >= 0 && patch.tracks == int(original.formats.size()), "无法确认所有 MP4 轨道");
                copyDisplay(source, dest, size, patch);
                Movie changed(dest);
                require(changed.video == original.video && changed.formats.size() == original.formats.size() &&
                    changed.duration == original.duration, "方向修改后无法验证轨道和时长");
                compareFiles(source, dest, size, &patch);
            }
        }
        initial.verify(source);
        progress = 100;
    }
};

void runTask(napi_env, void *data)
{
    auto task = static_cast<Task *>(data);
    try { task->execute(); }
    catch (const std::exception &e) { task->error = e.what(); }
    catch (...) { task->error = "媒体操作异常"; }
}

void complete(napi_env env, napi_status status, void *data)
{
    std::unique_ptr<Task> task(static_cast<Task *>(data));
    bool stopped = cancelled;
    busy = false;
    napi_value result = nullptr, message = nullptr, bytes = nullptr;
    if (status != napi_ok || !task->error.empty() || stopped) {
        const char *text = stopped || status != napi_ok ? "已取消" : task->error.c_str();
        napi_create_string_utf8(env, text, NAPI_AUTO_LENGTH, &message);
        napi_create_error(env, nullptr, message, &result);
        napi_reject_deferred(env, task->deferred, result);
    } else {
        napi_create_object(env, &result);
        napi_create_string_utf8(env, task->description.c_str(), NAPI_AUTO_LENGTH, &message);
        napi_create_int64(env, task->audioBytes, &bytes);
        napi_set_named_property(env, result, "description", message);
        napi_set_named_property(env, result, "audioBytes", bytes);
        napi_resolve_deferred(env, task->deferred, result);
    }
    napi_delete_async_work(env, task->work);
}
} // namespace

napi_value mediaTask(napi_env env, napi_callback_info info)
{
    size_t count = 4;
    napi_value args[4], result, name;
    auto task = std::make_unique<Task>();
    if (napi_get_cb_info(env, info, &count, args, nullptr, nullptr) != napi_ok || count != 4 ||
        napi_get_value_int32(env, args[0], &task->source) != napi_ok ||
        napi_get_value_int32(env, args[1], &task->video) != napi_ok ||
        napi_get_value_int32(env, args[2], &task->dest) != napi_ok ||
        napi_get_value_int32(env, args[3], &task->mode) != napi_ok || task->mode < 0 || task->mode > 8 ||
        busy.exchange(true)) {
        napi_throw_error(env, nullptr, "任务正在执行或参数有误");
        return nullptr;
    }
    cancelled = false;
    progress = 0;
    if (napi_create_string_utf8(env, "FrameShrinkMedia", NAPI_AUTO_LENGTH, &name) != napi_ok ||
        napi_create_promise(env, &task->deferred, &result) != napi_ok ||
        napi_create_async_work(env, nullptr, name, runTask, complete, task.get(), &task->work) != napi_ok ||
        napi_queue_async_work(env, task->work) != napi_ok) {
        if (task->work) napi_delete_async_work(env, task->work);
        busy = false;
        napi_throw_error(env, nullptr, "无法创建媒体任务");
        return nullptr;
    }
    task.release();
    return result;
}

napi_value stopMedia(napi_env env, napi_callback_info)
{
    cancelled = true;
    napi_value result;
    napi_get_undefined(env, &result);
    return result;
}

napi_value mediaProgress(napi_env env, napi_callback_info)
{
    napi_value result;
    napi_create_int32(env, progress.load(), &result);
    return result;
}
