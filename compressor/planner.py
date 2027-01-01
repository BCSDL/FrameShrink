"""Conservative size allocation. No encoder is run while constructing a plan."""
from __future__ import annotations

from dataclasses import dataclass, field
from fractions import Fraction
import math
import re

from .media import MediaInfo, finite_number


@dataclass
class Settings:
    mode: str = "size"
    target_bytes: int = 100_000_000
    audio_policy: str = "copy"
    process_audio: bool = False
    encoder: str = "auto"
    resource_percent: int = 100
    gpu_index: int = 0
    output_container: str = "source"
    video_codec: str = "source"
    preset: str = "best"
    quality: int = 0
    strict: bool = True
    acceleration: str = "auto"
    workers: int = 1
    gpu_indexes: list[int] = field(default_factory=list)
    max_attempts: int = 6
    size_tolerance: float = 0.01
    fit_strategy: str = "first_below"
    width: int = 0
    height: int = 0
    frame_rate: str = ""
    pixel_format: str = "source"
    selected_devices: list[str] = field(default_factory=list)
    decode_mode: str = "auto"
    nvenc_split: str = "forced"
    validation_mode: str = "auto"
    parallel_chunk_seconds: float = 60.
    split_seconds: float = 600.
    resume_segments: bool = False
    speed_factor: str = "1"
    speed_enabled: bool = False
    speed_max_fps: str = ""
    speed_change_pitch: bool = False
    orientation_rotation: int = 90
    orientation_mirror: str = "none"
    orientation_method: str = "pixels"
    below_limit: str = "copy"
    scene_budget: bool = False
    speed_audio_engine: str = "atempo"
    resize_engine: str = "lanczos"

    @property
    def retiming(self) -> bool:
        if self.mode == "speed" or self.speed_enabled:
            return True
        if self.speed_factor == "1":
            return False
        try:
            return positive_ratio(self.speed_factor, "倍速") != 1
        except ValueError:
            return True  # Let the retiming plan show the input error.


@dataclass
class Plan:
    info: MediaInfo
    settings: Settings
    video_codec: str
    video_bitrate: int
    audio_actions: list[dict]
    copy_indexes: list[int]
    target_bytes: int | None
    reserve_bytes: int
    notes: list[str]
    errors: list[str]
    estimated_bytes: int
    output_suffix: str
    audio_policy: str = "copy"

    passthrough: bool = False
    dynamic_hdr: bool = False

    @property
    def valid(self) -> bool:
        return not self.errors


VIDEO_CODECS = {"h264", "hevc", "av1", "vp9"}
SOURCE_SUFFIXES = {".mp4", ".m4v", ".mov", ".mkv", ".webm"}
# Rates are deliberately fine-grained, but are chosen only after a codec/rate/
# channel compatibility check. Units are bits per second, never bytes per second.
AUDIO_LADDER = tuple(x * 1000 for x in (
    1536, 1280, 1024, 896, 768, 640, 576, 512, 448, 384, 352, 320, 288, 256,
    240, 224, 208, 192, 176, 160, 144, 128, 120, 112, 104, 96, 88, 80,
    72, 64, 60, 56, 52, 48, 44, 40, 36, 32, 28, 24, 20, 16, 12, 8, 6))
AAC_RATES = {7350, 8000, 11025, 12000, 16000, 22050, 24000, 32000, 44100,
             48000, 64000, 88200, 96000}
OPUS_RATES = {8000, 12000, 16000, 24000, 48000}


def _stream_duration(info: MediaInfo, stream: dict) -> float:
    return max(finite_number(stream.get("duration"), info.duration), 0.001)


def _rate_choice(stream: dict, byte_budget: int, info: MediaInfo, suffix: str) -> tuple[str, int] | None:
    channels = int(finite_number(stream.get("channels")))
    rate = int(finite_number(stream.get("sample_rate")))
    if not 1 <= channels <= 8:
        return None
    budget_bps = math.floor(byte_budget * 8 / _stream_duration(info, stream))
    source_codec = stream.get("codec_name", "")
    candidates = []
    # Retain the codec when a supported lossy encoder can meet the budget.
    if source_codec == "aac" and rate in AAC_RATES and suffix != ".webm":
        candidates.append(("aac", 16000 * channels, AUDIO_LADDER))
    if source_codec == "opus" and rate in OPUS_RATES:
        candidates.append(("libopus", 6000 * channels, AUDIO_LADDER))
    if source_codec == "mp3" and channels <= 2 and suffix not in {".webm", ".mp4", ".m4v"}:
        if rate in {8000, 11025, 12000, 16000, 22050, 24000, 32000, 44100, 48000}:
            candidates.append(("libmp3lame", 24000 * channels,
                               tuple(x * 1000 for x in (320, 256, 224, 192, 160, 128, 112, 96, 80, 64, 56, 48, 40, 32, 24, 16, 8))))
    if source_codec in {"ac3", "eac3"} and rate in {32000, 44100, 48000} and channels <= 6 and suffix != ".webm":
        candidates.append((source_codec, 32000 * channels,
                           tuple(x * 1000 for x in (640, 576, 512, 448, 384, 320, 256, 224, 192, 160, 128, 112, 96, 80, 64, 56, 48, 40, 32))))
    if rate in AAC_RATES and suffix != ".webm" and source_codec != "aac":
        candidates.append(("aac", 16000 * channels, AUDIO_LADDER))
    if rate in OPUS_RATES and suffix != ".mov" and source_codec != "opus":
        candidates.append(("libopus", 6000 * channels, AUDIO_LADDER))
    for encoder, floor, ladder in candidates:
        ceiling = 512000 if encoder == "libopus" else rate * channels * 6 if encoder == "aac" else 320000 if encoder == "libmp3lame" else 640000
        if encoder == "libmp3lame" and rate < 32000:
            ceiling = 160000 if rate >= 16000 else 64000
        choice = next((b for b in ladder if floor <= b <= min(budget_bps, ceiling)), None)
        if choice:
            return encoder, choice
    return None


def _copy_action(stream: dict, reason="原样复制音轨，编码数据不重新编码。") -> dict:
    return {"index": int(stream["index"]), "codec": "copy", "reason": reason}


def _container_checks(plan: Plan) -> None:
    suffix = plan.output_suffix
    if suffix not in SOURCE_SUFFIXES:
        plan.errors.append("当前封装格式暂不支持可靠保留；请在高级设置中明确选择 MKV、MP4 或 MOV。")
    if plan.video_codec == "vp9" and suffix not in (".mkv", ".webm"):
        plan.errors.append("VP9 压缩支持 MKV 和 WebM，请选择兼容封装。")
    if suffix == ".webm" and plan.video_codec not in {"av1", "vp9"}:
        plan.errors.append("WebM 与当前视频编码不兼容；请在高级设置中选择兼容封装。")
    if suffix in {".mp4", ".m4v", ".mov"}:
        for stream in plan.info.streams:
            kind = stream.get("codec_type")
            if kind == "attachment":
                plan.errors.append("MP4/MOV 无法原样保留附件；请使用支持附件的源封装或 MKV。")
            if kind == "subtitle" and stream.get("codec_name") not in {"mov_text", "text", "tx3g"}:
                plan.errors.append("MP4/MOV 不能原样保留此字幕格式；请在高级设置中选择 MKV。")
    if suffix == ".mkv" and any(s.get("codec_type") == "data" for s in plan.info.streams):
        plan.errors.append("MKV 不能可靠保存此文件的数据轨；请保留兼容的源封装。")
    if suffix == ".webm":
        for action in plan.audio_actions:
            if action["codec"] == "copy":
                source = next(s for s in plan.info.audios if int(s["index"]) == action["index"])
                if source.get("codec_name") not in {"opus", "vorbis"}:
                    plan.errors.append("WebM 不支持原样复制此音频编码。")
        if any(s.get("codec_type") in {"subtitle", "attachment", "data"} for s in plan.info.streams):
            plan.errors.append("当前严格保留模式不支持 WebM 的字幕、附件或数据轨转封装。")


def _structure_checks(plan: Plan) -> None:
    video = plan.info.video
    if not video:
        plan.errors.append("文件中没有可压缩的视频轨。")
        return
    if plan.video_codec not in VIDEO_CODECS:
        plan.errors.append(f"暂不支持在保留 {plan.video_codec or '未知'} 编码的情况下压缩；可在高级菜单明确选择 H.264、HEVC、VP9 或 AV1。")
    if finite_number(video.get("width")) <= 0 or finite_number(video.get("height")) <= 0:
        plan.errors.append("视频分辨率未知，无法保证保留原始规格。")
    if not video.get("pix_fmt"):
        plan.errors.append("源像素格式未知，无法保证保留色深和色度采样。")
    if not plan.settings.strict:
        plan.notes.append("已关闭严格元数据保护；复杂 HDR 和专用元数据可能无法完整传递。")
        return
    if video.get("field_order", "unknown") not in {"unknown", "progressive"}:
        plan.errors.append("检测到隔行视频；当前严格模式不支持可靠保留场序。")
    if plan.info.raw.get("frame_probe_warning"):
        plan.errors.append("读取视频帧元数据失败，严格模式无法判断 HDR 等特殊信息。")
    for entry in plan.info.side_data:
        name = str(entry.get("side_data_type", "")).lower()
        if any(token in name for token in ("dovi", "dolby vision", "dynamic hdr", "hdr vivid", "hdrvivid", "cuva", "hdr10+", "smpte2094", "smpte 2094")):
            if plan.dynamic_hdr and not ("dovi" in name or "dolby" in name):
                continue
            plan.errors.append("检测到 Dolby Vision/HDR10+/HDR Vivid 动态元数据；当前严格模式拒绝可能丢失这些信息的重新编码。")
        elif "mastering display" in name or "content light" in name:
            if plan.video_codec != "hevc":
                plan.errors.append("当前已验证的 HDR10 静态元数据保留路径为 HEVC。")
            elif not any("HDR10" in n for n in plan.notes):
                plan.notes.append("检测到 HDR10 静态元数据；可使用兼容的 HEVC 硬件编码或 CPU x265，成品将校验 mastering-display 和 max-cll 数值。")
        elif any(token in name for token in ("stereo 3d", "spherical", "ambient viewing")):
            plan.errors.append("检测到立体、球面或环境观看元数据，严格模式暂不支持可靠保留。")
        elif name and not any(token in name for token in ("display matrix", "cpb properties", "user data unregistered sei")):
            plan.errors.append(f"检测到尚未验证可保留的视频附加元数据：{entry.get('side_data_type')}。严格模式暂不重新编码。")


def positive_ratio(value, label: str) -> Fraction:
    """A decimal or integer fraction suitable for a media timebase or multiplier."""
    text = str(value).strip()
    if len(text) <= 96 and re.fullmatch(r"(?:[0-9]+/[0-9]+|[0-9]+(?:\.[0-9]*)?|\.[0-9]+)", text):
        try:
            result = Fraction(text)
            if result > 0:
                return result
        except (ValueError, ZeroDivisionError):
            pass
    raise ValueError(f"{label}须为正数，例如 0.5、2 或 3/2。")


def _retime_plan(info: MediaInfo, settings: Settings) -> Plan:
    combined = settings.mode != "speed"
    codec = info.video.get("codec_name", "")
    suffix = info.suffix
    if combined and settings.output_container != "source":
        suffix = "." + settings.output_container.lstrip(".")
    plan = Plan(info, settings, codec, 0, [], [], None, 0, [], [], 0, suffix)
    if info.suffix not in SOURCE_SUFFIXES:
        plan.errors.append("变速支持 MKV、MP4、MOV、M4V 和 WebM 源文件。")
    if not info.video or not math.isfinite(info.duration) or info.duration <= 0:
        plan.errors.append("变速需要可读的视频轨和有效播放时长。")
    if settings.resume_segments:
        plan.errors.append("变速任务尚不支持断点续作，请先关闭该选项。")
    if combined:
        if settings.mode not in {"size", "quality"}:
            plan.errors.append("未知的变速导出模式。")
        if settings.frame_rate:
            plan.errors.append("压缩并变速时，请清空固定输出帧率，使用变速帧率上限。")
        if settings.video_codec != "source":
            plan.video_codec = settings.video_codec
        _structure_checks(plan)
        if settings.mode == "size":
            if type(settings.target_bytes) is not int or not 0 < settings.target_bytes <= 2**63 - 1:
                plan.errors.append("请输入有效的正整数目标字节数。")
            else:
                plan.target_bytes = settings.target_bytes
    try:
        speed = positive_ratio(settings.speed_factor, "倍速")
        cap = positive_ratio(settings.speed_max_fps, "帧率上限") if settings.speed_max_fps else None
    except ValueError as exc:
        plan.errors.append(str(exc))
        return plan
    if not 1 <= finite_number(settings.resource_percent) <= 100:
        plan.errors.append("资源占用目标必须为 1–100%。")
    plan.notes.append(f"按文件当前时间轴变速 {speed}×，播放时长约 {info.duration:g} → {info.duration / float(speed):.6g} 秒。")
    try:
        rate = positive_ratio(info.video.get("avg_frame_rate"), "源平均帧率")
    except ValueError:
        rate = None
    if rate:
        plan.notes.append(f"保留全部原帧时，平均帧率约 {float(rate):.6g} → {float(rate * speed):.6g} fps。")
    if cap:
        plan.notes.append(f"最高 {float(cap):.6g} fps，超过上限时按时间选帧。")
    else:
        plan.notes.append("保留全部原帧，优先复制视频码流并调整时间戳。")
    if settings.speed_audio_engine not in {"atempo", "rubberband"}:
        plan.errors.append("未知的音频变速引擎。")
    if info.audios and speed != 1:
        if settings.speed_change_pitch:
            plan.notes.append("音轨同步变速，音高随速度变化。")
        else:
            name = "Rubber Band" if settings.speed_audio_engine == "rubberband" else "atempo"
            plan.notes.append(f"使用 {name} 同步调整各音轨速度，保持原音高。")
    if combined:
        plan.notes.append("先变速，再按实际成品时长和轨道大小计算压缩方案。")
    return plan


def build_plan(info: MediaInfo, settings: Settings) -> Plan:
    if settings.mode == "orient":
        from .orientation_job import build_orientation_plan
        return build_orientation_plan(info, settings)
    if settings.mode in {"split_size", "split_time", "split_both"}:
        from .splitter import build_split_plan
        return build_split_plan(info, settings)
    if settings.retiming:
        return _retime_plan(info, settings)
    source_codec = info.video.get("codec_name", "")
    codec = source_codec if settings.video_codec == "source" else settings.video_codec
    suffix = info.suffix if settings.output_container == "source" else "." + settings.output_container.lstrip(".")
    plan = Plan(info, settings, codec, 0, [], [], None, 0, [], [], 0, suffix)
    if settings.mode not in {"size", "quality"}:
        plan.errors.append("未知的压缩模式。")
    if settings.nvenc_split not in {'forced', 'auto', 'disabled'}:
        plan.errors.append('未知的 NVIDIA 多编码引擎策略。')
    if not 1 <= finite_number(settings.parallel_chunk_seconds) <= 600:
        plan.errors.append('并行分段时长须在 1–600 秒之间。')
    if settings.validation_mode not in {"auto", "full", "fast"}:
        plan.errors.append("未知校验模式。")
    if settings.validation_mode == "fast" and settings.frame_rate:
        plan.errors.append("更改帧率时请使用自动或完整校验。")
    if settings.resume_segments and settings.frame_rate and not settings.mode.startswith("split_"):
        plan.errors.append("断点续作需要保留源帧率。请清除帧率覆盖，或关闭断点续作。")
    if settings.validation_mode in {"auto", "full", "fast"}:
        from .validation import validation_mode
        if validation_mode(plan) == "fast":
            plan.notes.append("成品省时校验：检查全片数据包时间轴与保留轨道哈希，最多 6 处解码抽检；不逐帧验证全片解码或无损像素。")
        else:
            plan.notes.append("成品完整校验：逐帧时间轴与完整解码；未改规格的无损编码另做逐帧像素比较。")
    if settings.below_limit not in {"copy", "skip_watch", "encode"}:
        plan.errors.append("未知的小文件处理方式。")
    if settings.audio_policy not in {"auto", "copy", "emergency", "proportional", "lossless"}:
        plan.errors.append("未知的音频策略。")
    if not 1 <= finite_number(settings.resource_percent) <= 100:
        plan.errors.append("资源占用目标必须为 1–100%。")
    if not 0 <= finite_number(settings.quality, -1) <= 51:
        plan.errors.append("质量值必须为 0–51；0 表示无损视频编码。")
    if not 0 <= settings.width <= 16384 or not 0 <= settings.height <= 16384:
        plan.errors.append("高级分辨率必须在 0–16384 之间，0 表示跟随源。")
    if settings.resize_engine not in {"lanczos", "libplacebo"}:
        plan.errors.append("未知的缩放引擎。")
    elif settings.resize_engine == "libplacebo" and (settings.width or settings.height):
        if settings.acceleration == "cpu":
            plan.errors.append("libplacebo 缩放需要 Vulkan GPU。强制 CPU 时请选择 Lanczos。")
        video = info.video or {}
        if (video.get("color_transfer") not in {"bt709", "smpte170m", "bt470bg", "iec61966-2-1"}
                or video.get("color_primaries") not in {"bt709", "smpte170m", "bt470bg"}
                or video.get("color_space") not in {"bt709", "smpte170m", "bt470bg"}
                or video.get("color_range") not in {"tv", "pc"}
                or any(any(word in str(entry).lower() for word in ("hdr", "mastering display", "dolby", "dovi",
                                                                  "content light", "2094")) for entry in info.side_data)):
            plan.errors.append("libplacebo 仅支持已明确标记色彩的 SDR 素材。请保留原分辨率或选择 Lanczos。")
        if settings.pixel_format != "source" or video.get("pix_fmt") not in {"yuv420p", "yuv420p10le"}:
            plan.errors.append("libplacebo 当前要求保留源像素格式，支持 4:2:0 的 8 位或 10 位画面。")
        plan.notes.append("仅缩放画面，使用 libplacebo 的 EWA Lanczos，Vulkan 设备由驱动选择。")
    if settings.frame_rate:
        try:
            positive_ratio(settings.frame_rate, "高级帧率")
        except ValueError as exc:
            plan.errors.append(str(exc))
    if settings.pixel_format not in {"source", "yuv420p", "yuv420p10le", "yuv444p10le"}:
        plan.errors.append("不支持指定的高级像素格式。")
    if settings.acceleration == "parallel" and settings.frame_rate:
        plan.errors.append("单视频并行当前需要保留源时间轴；更改帧率时请选择其他加速方式。")
    if settings.width or settings.height or settings.frame_rate or settings.pixel_format != "source":
        plan.notes.append("高级菜单已明确更改视频规格；校验以所选输出规格为准。")
    if not math.isfinite(info.duration) or info.duration <= 0 or info.size <= 0:
        plan.errors.append("视频时长或文件大小无效，无法计算目标码率。")
    primary_index = int(info.video.get("index", -1))
    plan.copy_indexes = [int(s["index"]) for s in info.streams
                         if int(s["index"]) != primary_index and s.get("codec_type") != "audio"]
    # Byte copies preserve even unsupported codecs and dynamic metadata.
    cap = settings.target_bytes
    if (not plan.errors and info.video and settings.mode == "size" and settings.below_limit != "encode"
            and isinstance(cap, int) and info.size < cap <= 2**63 - 1
            and settings.video_codec == settings.output_container == settings.pixel_format == "source"
            and not (settings.width or settings.height or settings.frame_rate)
            and settings.audio_policy in {"copy", "auto", "proportional"} and info.exact_sizes):
        plan.target_bytes = cap
        plan.audio_actions = [_copy_action(s) for s in info.audios]
        plan.audio_policy = "copy"
        plan.passthrough = True
        plan.estimated_bytes = info.size
        plan.notes = ["原片已严格低于上限，直接复制并回读校验整个文件的 SHA-256，不重新编码。"]
        return plan
    if settings.strict and info.raw.get("color_range_conflict"):
        plan.errors.append("原片的封装色彩范围与解码画面冲突（全范围和有限范围），请先确认并修正标签，以免重编码改变明暗。")
    if info.packet_index.get('error') == '发现未支持的视频附加元数据':
        kinds = set(info.packet_index.get("metadata_types", ()))
        if (info.packet_index.get("scanner") == "native" and info.suffix == suffix == ".mkv"
                and kinds & {"hdr10+", "hdr vivid"} and kinds <= {"hdr10+", "hdr vivid", "hdrvivid", "cuva",
                                                               "smpte 2094", "smpte2094", "dynamic hdr"}
                and source_codec == codec == "hevc" and settings.pixel_format == "source"
                and not (settings.frame_rate or settings.width or settings.height)
                and sum(s.get("codec_type") == "video" for s in info.streams) == 1):
            plan.dynamic_hdr = True
            plan.notes.append("保留 HEVC/MKV 中的 HDR10+ 或 HDR Vivid 逐帧消息，输出时按显示时间回读检查。")
        else:
            plan.errors.append('数据包扫描发现未支持的视频附加元数据，不能可靠保留。')
    _structure_checks(plan)
    if codec != source_codec:
        plan.notes.append(f"高级设置已明确更改视频编码：{source_codec} → {codec}。")
    plan.notes.append("默认保留分辨率、帧时间戳、像素格式、色彩标记、音轨属性、字幕、章节和附件；输出后验证。")
    if settings.audio_policy == "lossless" and (settings.mode == "size" or settings.process_audio):
        if suffix != ".mkv":
            plan.errors.append("无损音频压缩需要 MKV，请明确选择 MKV 或原声复制。")
        plan.audio_policy = "lossless"
        for stream in info.audios:
            name = stream.get("codec_name", "")
            codec = ("wavpack" if name in ("pcm_f32le", "pcm_f32be") else
                     "flac" if name in ("pcm_s16le", "pcm_s16be", "pcm_s24le", "pcm_s24be") else None)
            if codec and 1 <= int(finite_number(stream.get("channels"))) <= 8:
                plan.audio_actions.append(dict(index=stream["index"], codec=codec,
                    reason="无损压缩并核对解码后的逐轨采样，未通过则不交付。"))
            else:
                plan.audio_actions.append(_copy_action(stream, "此轨已压缩或不适合无损转换，原样保留。"))
        plan.notes.append("音频先独立无损压缩，按实测体积分配视频空间。不会转为有损编码或删除音轨。")
        if settings.mode == "quality":
            _container_checks(plan)
            return plan
    if settings.mode == "quality":
        for stream in info.audios:
            if settings.process_audio:
                size = info.stream_bytes(stream)
                if size is not None:
                    # Quality mode never discards tracks to chase a non-existent size target.
                    cap = min(size, math.ceil(192000 * max(1, int(finite_number(stream.get("channels"), 2))) * _stream_duration(info, stream) / 8))
                    choice = _rate_choice(stream, cap, info, suffix)
                    if choice and choice[1] * _stream_duration(info, stream) / 8 < size * 0.8:
                        plan.audio_actions.append({"index": int(stream["index"]), "codec": choice[0],
                                                   "bitrate": choice[1], "reason": "已勾选处理音频：仅压缩明显冗余音频，保留全部音轨、声道与采样率。"})
                        continue
            plan.audio_actions.append(_copy_action(stream))
        plan.notes.append("不设大小上限：质量 0 使用无损视频编码，无法恢复源文件已丢失的细节，输出可能比原文件大。" if settings.quality == 0
                          else f"不设大小上限：采用恒定质量 {settings.quality}，输出大小由内容决定。")
        if settings.process_audio:
            plan.notes.append("无目标大小时没有压缩比例基准；音频处理仅采用高质量节省策略，不自动删轨。")
        _container_checks(plan)
        return plan
    target = finite_number(settings.target_bytes)
    if target <= 0 or target != int(target) or target > 2**63 - 1:
        plan.errors.append("请输入有效的正整数目标字节数。")
        return plan
    plan.target_bytes = int(target)
    # Initial allowance only. The executor must measure the finished container
    # and retry; no bitrate estimate alone can enforce an upper size bound.
    plan.reserve_bytes = max(4096, math.ceil(target * 0.006), len(info.streams) * 1024)
    duration = info.duration if info.duration > 0 and math.isfinite(info.duration) else 1
    copy_bytes = 0
    for stream in info.streams:
        if int(stream["index"]) in plan.copy_indexes:
            size = info.stream_bytes(stream)
            if size is None:
                plan.errors.append(f"轨道 {stream['index']} 的体积未知，请先完成精确分析。")
            else:
                copy_bytes += size
    audio_sizes = {}
    for stream in info.audios:
        size = info.stream_bytes(stream)
        if size is None:
            plan.errors.append(f"音轨 {stream['index']} 的体积未知，请先完成精确分析。")
        audio_sizes[int(stream["index"])] = max(0, size or 0)
    if not info.exact_sizes:
        plan.notes.append("当前轨道体积含码率估算；执行前应完成精确扫描，最终以实测大小为准。")
    available = max(0, plan.target_bytes - plan.reserve_bytes - copy_bytes)
    total_audio = sum(audio_sizes.values())
    policy = settings.audio_policy
    if policy == "lossless":
        plan.video_bitrate = max(1000, int(max(0, available - total_audio) * 8 / duration))
        plan.estimated_bytes = plan.target_bytes
        if available <= 4096:
            plan.errors.append("封装和其他保留流已占满预算。")
        _container_checks(plan)
        return plan
    if policy == "auto":
        ratio = total_audio / max(available, 1)
        policy = "copy" if ratio <= 0.35 else "emergency" if ratio >= 0.60 else "proportional"
        plan.notes.append(f"自动音频判断：原音频占可用目标空间 {ratio:.1%}；≤35% 原样复制，≥60% 单轨应急，其余按源体积占比。")
    plan.audio_policy = policy
    audio_bytes = 0
    if policy == "copy":
        plan.audio_actions = [_copy_action(s) for s in info.audios]
        audio_bytes = total_audio
    else:
        if policy == "emergency" and info.audios:
            retained = next((s for s in info.audios if s.get("disposition", {}).get("default")), info.audios[0])
            selected = [retained]
            budget = math.floor(available * 0.15)
            plan.notes.append("音频应急：优先保留默认音轨（否则第一轨），其余音轨删除；音频预算最多占可用空间 15%。")
        else:
            selected = info.audios
            share = min(1.0, total_audio / max(info.size, 1))
            budget = math.floor(available * share)
            plan.notes.append(f"音频比例策略：音频预算不超过源文件音频占比 {share:.1%}，保留全部音轨。")
        selected_bytes = sum(audio_sizes[int(s["index"])] for s in selected)
        selected_indexes = {int(s["index"]) for s in selected}
        for stream in info.audios:
            index = int(stream["index"])
            if index not in selected_indexes:
                plan.audio_actions.append({"index": index, "codec": "drop", "reason": "应急音频策略只保留一条默认音轨。"})
                continue
            source_bytes = audio_sizes[index]
            track_budget = math.floor(budget * source_bytes / max(selected_bytes, 1))
            if source_bytes <= track_budget:
                plan.audio_actions.append(_copy_action(stream, "此音轨已满足预算，原样复制。"))
                audio_bytes += source_bytes
                continue
            choice = _rate_choice(stream, track_budget, info, suffix)
            if choice is None:
                plan.errors.append(f"音轨 {index} 在保留声道和采样率的前提下无法满足预算；请增大目标大小。")
                plan.audio_actions.append(_copy_action(stream, "预算不足，当前方案不能执行。"))
                audio_bytes += source_bytes
                continue
            encoder, bitrate = choice
            plan.audio_actions.append({"index": index, "codec": encoder, "bitrate": bitrate,
                                       "reason": f"按预算自动选择 {encoder} / {bitrate / 1000:g} kb/s；保留声道、声道布局和采样率。"})
            audio_bytes += math.ceil(bitrate * _stream_duration(info, stream) / 8)
    if any(a["codec"] not in {"copy", "drop"} for a in plan.audio_actions):
        plan.notes.append("音频重新编码是自动音频策略的例外：有损编码不保留原始音频样本或 PCM 位深，声道与采样率保持不变。")
    video_bytes = available - audio_bytes
    plan.video_bitrate = max(0, math.floor(video_bytes * 8 / duration))
    if plan.video_bitrate < 1000 or video_bytes < 4096:
        plan.errors.append("目标太小：保留的音轨、字幕、附件和封装开销已占满空间，无法容纳有效视频。")
    elif plan.video_bitrate < 100_000:
        plan.notes.append("可用视频码率极低；保持原分辨率和帧率时，画质可能明显下降。")
    plan.estimated_bytes = plan.reserve_bytes + copy_bytes + audio_bytes + math.ceil(plan.video_bitrate * duration / 8)
    plan.notes.append("码率仅用于首次预算。实际输出会检查完整文件字节数，超限重试；只有严格小于目标的文件才会交付。")
    _container_checks(plan)
    plan.errors = list(dict.fromkeys(plan.errors))
    return plan
