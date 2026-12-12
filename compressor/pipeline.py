"""Per-source hardware decode/encode selection, with explicit fallback reasons."""
import copy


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
