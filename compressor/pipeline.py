"""Per-source hardware decode/encode selection, with explicit fallback reasons."""
import copy
from .hardware import compatible_pixel


SOFTWARE = {"h264": "libx264", "hevc": "libx265", "av1": "libaom-av1", "vp9": "libvpx-vp9"}


def _availability(names, choices):
    if not names:
        return "待检测"
    return next((item for item in choices if item in names), "未检出")


def codec_summary(plan, inventory, selected=None):
    """Cheap preview only. Never run FFmpeg from the GUI thread or reject copy jobs."""
    settings, info = plan.settings, plan.info
    v = info.video or {}
    source = v.get("codec_name", "?")
    target = plan.video_codec or source
    cpu = settings.acceleration == "cpu" or settings.encoder in ("cpu", "software")
    orient = settings.mode == "orient"
    copying = (getattr(plan, "passthrough", False) or settings.mode.startswith("split_") or (orient and settings.orientation_method == "metadata")
               or (settings.mode == "speed" and not settings.speed_max_fps))
    lines = []
    if copying:
        lines.append(f"视频 {source} · 原码流复制，无需视频编解码")
    else:
        lossless = orient or (settings.mode == "quality" and settings.quality == 0)
        pixel = v.get("pix_fmt") if settings.pixel_format == "source" else settings.pixel_format
        decoder = _availability(inventory.get("decoders"), {
            "av1": ["libdav1d", "av1", "libaom-av1"], "vp9": ["vp9", "libvpx-vp9"],
        }.get(source, [source]))
        software = SOFTWARE.get(target)
        formats = inventory.get("pixel_formats", {})
        def fits(name):
            return not pixel or not formats.get(name) or bool(compatible_pixel(pixel, formats[name]))
        fallback = (_availability(inventory.get("encoders"), [software]) if software and fits(software)
                    else "当前输出规格不可用")
        hardware = []
        for device in inventory.get("devices", []):
            kind = device.get("kind")
            name = f"{target}_{kind}"
            if not device.get("usable") or kind == "cpu" or name not in device.get("encoders", ()) or not fits(name):
                continue
            if settings.mode == "speed":  # Frame capping uses the lossless software filters.
                continue
            if lossless and (kind != "nvenc" or target == "av1"):
                continue
            if orient and (pixel != "yuv420p" or v.get("color_transfer") in ("smpte2084", "arib-std-b67")
                           or info.side_data):
                continue
            hardware.append((name, device))
        active = hardware
        if settings.acceleration == "gpu" and not cpu:
            active = [(name, d) for name, d in hardware if d == selected]
        elif settings.acceleration in ("parallel", "mixed") and settings.selected_devices:
            active = [(name, d) for name, d in hardware if f"{d['kind']}:{d['index']}" in settings.selected_devices]
        decoders = []
        for name, device in active:
            surface = select_pipeline(plan, name, device)["decode_pipeline"]
            backend = {"cuda": "cuda", "qsv": "qsv", "videotoolbox_vld": "videotoolbox"}.get(surface)
            if backend and not orient and ("hwaccels" not in inventory or backend in inventory["hwaccels"]):
                decoders.append(backend)
        if not inventory:
            lines.append("正在检测视频硬件，可直接选择 CPU 软解软编")
        elif not hardware and settings.mode != "speed":
            lines.append("该格式不支持硬件加速（当前设备及输出规格）")
        elif hardware and not active:
            lines.append("所选设备不支持当前输出规格，可切换自动或 CPU 软解软编")
        elif active and cpu:
            available = " / ".join(dict.fromkeys(name for name, _ in active))
            lines.append(f"可用硬编 {available}（本次已禁用）")
        elif active:
            gpu_decode = " / ".join(dict.fromkeys(decoders)) or "使用 CPU 解码"
            gpu_encode = " / ".join(dict.fromkeys(name for name, _ in active))
            lines.append(f"视频硬件候选 · 解码 {gpu_decode} · 编码 {gpu_encode}，启动时实测源片")
        if cpu or not active:
            state = "强制" if cpu else ("自动回退" if settings.acceleration == "auto" else "可选")
            lines.append(f"{state} CPU 软解软编 · {source} 解码 {decoder} · {target} 编码 {fallback}")
        else:
            lines.append(f"CPU 备选 · {source} 解码 {decoder} · {target} 编码 {fallback}")

    actions = {action["index"]: action["codec"] for action in plan.audio_actions}
    labels = {}
    for stream in info.audios:
        codec = stream.get("codec_name", "?")
        action = actions.get(stream["index"], "copy")
        if settings.retiming and settings.speed_factor not in ("1", "1/1"):
            action = {"opus": "libopus", "mp3": "libmp3lame", "vorbis": "libvorbis"}.get(codec, codec)
        elif not info.exact_sizes and settings.mode == "size" and settings.audio_policy != "copy":
            action = "pending"
        key = (codec, action)
        labels[key] = labels.get(key, 0) + 1
    for (codec, action), count in labels.items():
        title = f"音频 {codec} × {count}"
        if action == "copy":
            lines.append(title + " · 原样复制，无需音频编解码")
        elif action == "drop":
            lines.append(title + " · 单轨应急将移除")
        else:
            decode = _availability(inventory.get("decoders"), [codec, codec + "float", "lib" + codec])
            encode = ("按大小确定" if action == "pending" else _availability(inventory.get("encoders"), [action]))
            if action == "pending":
                lines.append(f"{title} · 按实测大小确定是否转码，转码使用 CPU")
            else:
                lines.append(f"{title} · 该格式不支持硬件加速（当前音频转码路径） · CPU 解码 {decode} · CPU 编码 {encode}")
    return lines


def select_pipeline(plan, encoder, device):
    selected = copy.deepcopy(device or {"kind": "cpu", "index": 0})
    selected["decode_pipeline"] = "cpu"
    reason = "CPU 视频编码需要软件帧。"
    if selected.get("kind") == "cpu" and encoder == "libaom-av1" and plan.settings.mode == "quality" and plan.settings.quality == 0:
        reason = "当前 AV1 真无损保证需要 CPU 编码，未以硬编的质量值 0 冒充无损。"
    if selected.get("kind") != "cpu":
        reason = "当前后端尚未验证完整硬件解码通路。"
        if plan.settings.decode_mode == "cpu":
            reason = "高级设置明确选择 CPU 解码。"
        elif (plan.settings.width or plan.settings.height) and plan.settings.resize_engine == "libplacebo":
            reason = "CPU 解码 → libplacebo Vulkan 缩放 → GPU 编码。"
        elif plan.settings.width or plan.settings.height or plan.settings.frame_rate or plan.settings.pixel_format != "source":
            reason = "当前高级规格转换需要软件滤镜；保持 GPU 编码。"
        elif plan.info.video.get("codec_name") not in ("h264", "hevc", "av1", "vp9", "mpeg2video"):
            reason = "源编码未纳入硬件解码预检，保持 GPU 编码。"
        elif encoder.endswith("_nvenc"):
            selected["decode_pipeline"] = "cuda"
            reason = "NVDEC → 同一 NVIDIA 设备的 NVENC；视频帧保持在显存。"
        elif encoder.endswith("_qsv"):
            selected["decode_pipeline"] = "qsv"
            reason = "QSV 解码 → 同一 Intel 设备的 QSV 编码；视频帧保持在设备内存。"
        elif encoder.endswith("_videotoolbox"):
            selected["decode_pipeline"] = "videotoolbox_vld"
            reason = "VideoToolbox 解码 → VideoToolbox 硬件编码。"
    selected["decode_reason"] = reason
    return selected


def decode_options(device):
    pipeline = device.get("decode_pipeline", "cpu")
    if pipeline == "cuda":
        # FFmpeg's default CPU thread count can exceed NVDEC's surface limits.
        # This is decoder submission threading, not the GPU's decode concurrency.
        return ["-threads", "1", "-hwaccel", "cuda", "-hwaccel_device", str(device["index"]),
                "-hwaccel_output_format", "cuda"]
    if pipeline == "qsv":
        return ["-threads", "1", "-hwaccel", "qsv", "-hwaccel_device", "compressor_qsv",
                "-hwaccel_output_format", "qsv", "-extra_hw_frames", "32"]
    if pipeline == "videotoolbox_vld":
        return ["-hwaccel", "videotoolbox", "-hwaccel_output_format", "videotoolbox_vld"]
    return []
