"""Read media structure and count packet payloads without buffering the movie."""
from __future__ import annotations

from dataclasses import dataclass, field
import json
import math
import os
from pathlib import Path
import queue
import subprocess
import threading
import time
from typing import Callable
from .hardware import ResourceGovernor


class ProbeError(RuntimeError):
    pass


class CancelledError(RuntimeError):
    pass


COMPLEX_VIDEO_METADATA = ('dolby vision', 'dovi', 'hdr10+', 'smpte2094', 'smpte 2094',
                          'dynamic hdr', 'hdr vivid', 'hdrvivid', 'cuva', 'spherical', 'stereo 3d')


def unsupported_side_data(text, verified_dynamic=False):
    other = ("dolby vision", "dovi", "spherical", "stereo 3d")
    if verified_dynamic and any(t in text for t in ("hdr10+", "hdr vivid", "smpte2094-40", "smpte 2094-40")):
        return any(token in text for token in other)
    return any(token in text for token in COMPLEX_VIDEO_METADATA)


def cancelled(cancel) -> bool:
    if cancel is None:
        return False
    if hasattr(cancel, "wait_if_paused"):
        cancel.wait_if_paused()
    return bool(cancel() if callable(cancel) else cancel.is_set())


def finite_number(value, default: float = 0.0) -> float:
    try:
        result = float(value)
        return result if math.isfinite(result) else default
    except (TypeError, ValueError, OverflowError):
        return default


@dataclass
class MediaInfo:
    path: str
    raw: dict
    duration: float
    size: int
    streams: list[dict]
    format_name: str
    packet_sizes: dict[int, int] = field(default_factory=dict)
    packet_counts: dict[int, int] = field(default_factory=dict)
    exact_sizes: bool = False
    packet_index: dict = field(default_factory=dict)

    @property
    def video(self) -> dict:
        return next((s for s in self.streams if s.get("codec_type") == "video"
                     and not s.get("disposition", {}).get("attached_pic")), {})

    @property
    def audios(self) -> list[dict]:
        return [s for s in self.streams if s.get("codec_type") == "audio"]

    @property
    def suffix(self) -> str:
        return Path(self.path).suffix.lower()

    @property
    def side_data(self) -> list[dict]:
        """Primary video stream and sampled frame side-data, including HDR tags."""
        return list(self.video.get("side_data_list", [])) + list(
            self.raw.get("video_frame_side_data", []))

    def stream_bytes(self, stream: dict) -> int | None:
        index = int(stream["index"])
        if index in self.packet_sizes:
            return self.packet_sizes[index]
        if stream.get("codec_type") == "attachment":
            return int(finite_number(stream.get("extradata_size")))
        if self.exact_sizes:
            return 0
        bitrate = finite_number(stream.get("bit_rate"))
        duration = finite_number(stream.get("duration"), self.duration)
        if bitrate > 0 and duration > 0:
            return math.ceil(bitrate * duration / 8)
        return None


def _popen(args: list[str], **kwargs) -> subprocess.Popen:
    if os.name == "nt":
        kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
    try:
        return subprocess.Popen(args, stdin=subprocess.DEVNULL, **kwargs)
    except FileNotFoundError as exc:
        raise ProbeError(f"找不到 FFprobe：{args[0]}。请在设置中选择 FFmpeg 工具目录。") from exc
    except OSError as exc:
        raise ProbeError(f"无法启动 FFprobe：{exc}") from exc


def _stop(process: subprocess.Popen) -> None:
    if process.poll() is None:
        process.kill()
    process.wait()


def _json_command(args: list[str], cancel=None) -> dict:
    process = _popen(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                     encoding="utf-8", errors="replace")
    governor = ResourceGovernor(process, getattr(cancel, "percent", 100), cancel).start()
    try:
        while True:
            if cancelled(cancel):
                raise CancelledError("已取消媒体分析。")
            try:
                stdout, stderr = process.communicate(timeout=0.15)
                break
            except subprocess.TimeoutExpired:
                continue
        if process.returncode:
            raise ProbeError(f"FFprobe 分析失败：{stderr.strip()[-3000:]}")
        try:
            return json.loads(stdout)
        except json.JSONDecodeError as exc:
            raise ProbeError("FFprobe 返回了无法解析的媒体信息。") from exc
    finally:
        governor.stop()
        _stop(process)


def _count_packets(path: str, ffprobe: str, duration: float,
                   progress: Callable | None, cancel, video_index=None, index_result=None, subtitle_indexes=()) -> tuple[dict[int, int], dict[int, int]]:
    from .native_scan import command
    args = (path, ffprobe, duration, progress, cancel, video_index, index_result, subtitle_indexes)
    scanner = command(path, ffprobe)
    if scanner:
        try:
            return _scan_packets(*args, scanner=scanner)
        except (OSError, ProbeError):
            if cancelled(cancel):
                raise CancelledError("已取消媒体分析。")
            if progress:
                progress("原生扫描未成功，改用 FFprobe 重新统计。")
    return _scan_packets(*args)


def _scan_packets(path, ffprobe, duration, progress, cancel, video_index, index_result, subtitle_indexes, scanner=None):
    # Keep packet output bounded in memory even for feature-length movies.
    args = scanner or [ffprobe, "-v", "error", "-show_packets", "-show_entries",
            "packet=stream_index,size,pts_time,duration_time,flags:packet_side_data=side_data_type",
            "-of", "compact=p=0:nk=1", path]
    from .native_scan import spawn_options
    from .timeline import PacketIndex
    timeline = PacketIndex()
    process = _popen(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                     encoding="utf-8", errors="replace", bufsize=1, **spawn_options(args))
    governor = ResourceGovernor(process, getattr(cancel, "percent", 100), cancel).start()
    # ffprobe can produce millions of short records. Transfer bounded batches
    # across threads instead of taking two queue locks for every media packet.
    lines: queue.Queue = queue.Queue(maxsize=8)
    closing = threading.Event()
    error_tail: list[str] = []

    def read_lines():
        try:
            while batch := process.stdout.readlines(32768):
                while not closing.is_set():
                    try:
                        lines.put(batch, timeout=0.1)
                        break
                    except queue.Full:
                        continue
                if closing.is_set():
                    return
        finally:
            while not closing.is_set():
                try:
                    lines.put(None, timeout=0.1)
                    break
                except queue.Full:
                    continue

    def read_errors():
        for line in process.stderr:
            error_tail.append(line)
            if len(error_tail) > 30:
                del error_tail[0]

    def packet_lines():
        while True:
            if cancelled(cancel):
                raise CancelledError("已取消精确体积分析。")
            try:
                batch = lines.get(timeout=0.15)
            except queue.Empty:
                continue
            if batch is None:
                return
            yield from batch

    reader = threading.Thread(target=read_lines, daemon=True)
    errors = threading.Thread(target=read_errors, daemon=True)
    reader.start()
    errors.start()
    sizes: dict[int, int] = {}
    counts: dict[int, int] = {}
    last_progress = -1
    packet_end = None
    subtitle_spans, subtitle_error = [], False
    video_gop_bytes = max_video_gop_bytes = 0
    per_second = {}
    unsupported_metadata = set()
    next_progress_time = 0.
    try:
        for line in packet_lines():
            # ffprobe uses its canonical packet section order regardless of
            # show_entries order. Preserve unknown fields (N/A) in position.
            fields = line.split("|", 5)
            if len(fields) < 5:
                continue
            try:
                index, size = int(fields[0]), int(fields[3])
            except ValueError:
                raise ProbeError("FFprobe 返回了无法识别的数据包记录。")
            if index < 0 or size < 0:
                continue
            sizes[index] = sizes.get(index, 0) + size
            counts[index] = counts.get(index, 0) + 1
            stamp = finite_number(fields[1], math.nan)
            packet_duration = finite_number(fields[2], math.nan)
            if index in subtitle_indexes:
                if math.isfinite(stamp) and packet_duration > 0 and len(subtitle_spans) < 200_000:
                    subtitle_spans.append((stamp, stamp + packet_duration))
                else:
                    subtitle_error = True
            if math.isfinite(stamp):
                end = stamp + max(0., packet_duration)
                packet_end = end if packet_end is None else max(packet_end, end)
            if index == video_index:
                keyframe = 'K' in fields[4]
                if keyframe:
                    max_video_gop_bytes = max(max_video_gop_bytes, video_gop_bytes)
                    video_gop_bytes = 0
                video_gop_bytes += size
                if math.isfinite(stamp) and len(per_second) < 604800:
                    second = math.floor(stamp)
                    per_second[second] = per_second.get(second, 0) + size
                timeline.add_packet(stamp, packet_duration, keyframe)
                if len(fields) > 5:
                    metadata = fields[5].lower()
                    unsupported_metadata.update(token for token in COMPLEX_VIDEO_METADATA if token in metadata)
            if progress and duration > 0 and stamp >= next_progress_time:
                percent = min(99, max(0, int(stamp * 100 / duration)))
                if percent > last_progress:
                    progress(f"精确统计音轨、字幕和视频体积… {percent}%")
                    last_progress = percent
                next_progress_time = duration * (percent + 1) / 100 if percent < 99 else math.inf
        process.wait()
        errors.join(timeout=1)
        if process.returncode:
            raise ProbeError("FFprobe 无法完成精确体积扫描：" + "".join(error_tail)[-3000:])
        if index_result is not None:
            index_result.update(timeline.finish())
            if unsupported_metadata:
                index_result["metadata_types"] = sorted(unsupported_metadata)
                index_result["error"] = "发现未支持的视频附加元数据"
            index_result["scanner"] = "native" if scanner else "ffprobe"
            index_result.update(subtitle_spans=subtitle_spans, subtitle_index_error=subtitle_error)
            index_result['max_video_gop_bytes'] = max(max_video_gop_bytes, video_gop_bytes)
            index_result['packet_end'] = packet_end
            if len(per_second) < 604800:
                index_result['video_bytes_per_second'] = per_second
        return sizes, counts
    finally:
        closing.set()
        governor.stop()
        _stop(process)
        reader.join(timeout=1)
        errors.join(timeout=1)
        if process.stdout:
            process.stdout.close()
        if process.stderr:
            process.stderr.close()


def probe(path, ffprobe="ffprobe", exact=True, progress=None, cancel=None) -> MediaInfo:
    started = time.perf_counter()
    path = str(Path(path).expanduser().resolve())
    if not Path(path).is_file():
        raise ProbeError("原视频不存在，或所选路径不是文件。")
    before = Path(path).stat()
    if cancelled(cancel):
        raise CancelledError("已取消媒体分析。")
    if progress:
        progress("读取视频、音轨、章节和色彩信息…")
    raw = _json_command([ffprobe, "-v", "error", "-show_format", "-show_streams", "-show_data_hash", "sha256",
                         "-show_chapters", "-of", "json", path], cancel)
    streams = raw.get("streams", [])
    format_info = raw.get("format", {})
    duration = finite_number(format_info.get("duration"))
    if duration <= 0:
        duration = max((finite_number(s.get("duration")) for s in streams), default=0)
    result = MediaInfo(path, raw, duration, Path(path).stat().st_size, streams,
                       format_info.get("format_name", ""))
    if result.video:
        # Static HDR metadata commonly lives on decoded frames rather than streams.
        # This sample detects known complex metadata; it cannot prove its absence
        # across every frame. The executor must check structural output invariants.
        try:
            frames = _json_command([ffprobe, "-v", "error", "-select_streams",
                                   str(result.video["index"]), "-read_intervals", "%+#8",
                                   "-show_frames", "-show_entries", "frame=side_data_list,color_range",
                                   "-of", "json", path], cancel)
            side_data = []
            fingerprints = set()
            for frame in frames.get("frames", []):
                # MKV Colour/Range and the bitstream VUI can disagree. FFmpeg
                # may convert levels silently if given the container tag.
                tag = result.video.get("color_range")
                decoded = frame.get("color_range")
                if tag in ("tv", "pc") and decoded in ("tv", "pc") and tag != decoded:
                    raw["color_range_conflict"] = {"stream": tag, "frame": decoded}
                for entry in frame.get("side_data_list", []):
                    key = json.dumps(entry, sort_keys=True)
                    if key not in fingerprints:
                        fingerprints.add(key)
                        side_data.append(entry)
            raw["video_frame_side_data"] = side_data
        except ProbeError as exc:
            raw["frame_probe_warning"] = str(exc)
    if exact:
        if progress:
            progress("精确统计各轨道体积（完整扫描，不重新编码）…")
        result.packet_sizes, result.packet_counts = _count_packets(path, ffprobe, duration, progress, cancel,
                                                                  result.video.get('index'), result.packet_index,
                                                                  tuple(s['index'] for s in streams if s.get('codec_type') == 'subtitle'))
        result.exact_sizes = True
        start = finite_number(format_info.get('start_time'))
        packet_end = result.packet_index.get('packet_end')
        # Some timestamp-offset Matroska files store the absolute end as
        # Duration. MPEG-TS instead reports the elapsed span: never blindly
        # subtract start_time without packet evidence matching the end.
        if start > 0 and result.duration > start and packet_end is not None and abs(result.duration - packet_end) < .25:
            result.duration -= start
            raw['duration_normalized_from_packet_end'] = True
    if progress:
        progress("媒体分析完成。")
    after = Path(path).stat()
    if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
        raise ProbeError("源文件在分析期间发生变化，请等待写入结束后重新添加。")
    raw["source_fingerprint"] = {"size": after.st_size, "mtime_ns": after.st_mtime_ns}
    raw["probe_wall_seconds"] = time.perf_counter() - started
    return result
