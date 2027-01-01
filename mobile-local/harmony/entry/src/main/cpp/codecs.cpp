#include "napi/native_api.h"
#include <multimedia/player_framework/native_avcapability.h>
#include <multimedia/player_framework/native_avcodec_base.h>
#include <string>

napi_value mediaTask(napi_env, napi_callback_info);
napi_value stopMedia(napi_env, napi_callback_info);
napi_value mediaProgress(napi_env, napi_callback_info);

// Query both categories independently. The preferred codec on its own does
// not tell us whether another implementation is available on this device.
static std::string capabilities(const char *mime, bool encoder)
{
    std::string result;
    for (auto category : {HARDWARE, SOFTWARE}) {
        auto codec = OH_AVCodec_GetCapabilityByCategory(mime, encoder, category);
        if (!codec || OH_AVCapability_IsHardware(codec) != (category == HARDWARE)) continue;
        if (!result.empty()) result += "、";
        result += category == HARDWARE ? "硬件" : "软件";
    }
    return result.empty() ? "未报告" : result;
}

static napi_value report(napi_env env, napi_callback_info)
{
    const struct { const char *label; const char *mime; } list[] = {
        {"H.264", OH_AVCODEC_MIMETYPE_VIDEO_AVC}, {"HEVC", OH_AVCODEC_MIMETYPE_VIDEO_HEVC},
        {"AV1", "video/av01"}, {"VP9", "video/x-vnd.on2.vp9"},
        {"AAC", OH_AVCODEC_MIMETYPE_AUDIO_AAC}, {"MP3", OH_AVCODEC_MIMETYPE_AUDIO_MPEG},
        {"FLAC", OH_AVCODEC_MIMETYPE_AUDIO_FLAC}, {"Opus", OH_AVCODEC_MIMETYPE_AUDIO_OPUS},
        {"Vorbis", OH_AVCODEC_MIMETYPE_AUDIO_VORBIS}, {"ALAC", "audio/alac"},
        {"AC-3", "audio/ac3"}, {"E-AC-3", "audio/eac3"}, {"PCM", "audio/raw"}
    };
    std::string text;
    for (const auto &item : list) {
        if (!text.empty()) text += "\n";
        text += item.label;
        text += "    解码 " + capabilities(item.mime, false);
        text += "    编码 " + capabilities(item.mime, true);
    }
    napi_value result = nullptr;
    if (napi_create_string_utf8(env, text.data(), text.size(), &result) != napi_ok) return nullptr;
    return result;
}

static napi_value init(napi_env env, napi_value exports)
{
    napi_property_descriptor items[] = {
        {"report", nullptr, report, nullptr, nullptr, nullptr, napi_default, nullptr},
        {"mediaTask", nullptr, mediaTask, nullptr, nullptr, nullptr, napi_default, nullptr},
        {"stopMedia", nullptr, stopMedia, nullptr, nullptr, nullptr, napi_default, nullptr},
        {"mediaProgress", nullptr, mediaProgress, nullptr, nullptr, nullptr, napi_default, nullptr}
    };
    if (napi_define_properties(env, exports, 4, items) != napi_ok) return nullptr;
    return exports;
}

static napi_module module = {1, 0, nullptr, init, "fscodecs", nullptr, {nullptr}};
extern "C" __attribute__((constructor)) void registerFrameShrinkCodecs()
{
    napi_module_register(&module);
}
