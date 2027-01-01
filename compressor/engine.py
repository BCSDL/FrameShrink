"""FFmpeg execution, measured size fitting and preservation verification.

No successful output is published until size, decoding and media checks pass.
Temporary attempts stay in a unique directory beside the destination.
"""
from __future__ import annotations

import collections
import copy
from contextlib import ExitStack
import dataclasses
from fractions import Fraction
import hashlib
import itertools
import json
import math
import os
from pathlib import Path
import queue
import re
import shutil
import time
import subprocess
import tempfile
import threading
from typing import Callable

from .hardware import ResourceGovernor, compatible_pixel, detect_capabilities, device_options, encoder_pixels
from .media import probe, finite_number
from .isobmff import chapter_stream_indices
from .progress import ProgressEstimator
from .journal import JobJournal
from .control import TaskControl, FitControl
from .pipeline import SOFTWARE, select_pipeline, decode_options
from .calibration import MIN_SECONDS, calibrate, measured_retry_bitrate, vbv_buffer_seconds, use_vbv

CREATE_FLAGS = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_caps = None
_caps_lock = threading.Lock()


class Cancelled(RuntimeError):
    pass


class InsufficientSpace(RuntimeError):
    pass


def capabilities():
    global _caps
    with _caps_lock:
        if _caps is None:
            _caps = detect_capabilities()
        return _caps


def _check_cancel(cancel):
    if hasattr(cancel, "wait_if_paused"):
        cancel.wait_if_paused()
    if cancel is not None and cancel.is_set():
        raise Cancelled("任务已取消，原文件未改动。")


def _lines(command, cancel=None, percent=100, cwd=None, *, timeout_seconds=None, fail_on_stderr=False):
    """Cancelable streaming stdout with bounded stderr retained for diagnostics."""
    _check_cancel(cancel)
    from .native_scan import spawn_options
    options = spawn_options(command) if "--dynamic" in command or "--verify-merge" in command else {}
    proc = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            stdin=subprocess.DEVNULL, text=True, encoding="utf-8",
                            errors="replace", creationflags=CREATE_FLAGS, cwd=options.pop("cwd", cwd), **options)
    # Progress records must be delivered immediately, even when an encode is
    # slow. Bulk ffprobe/framehash output can use bounded batches instead.
    bulk_output = any(option in command for option in
                      ("--dynamic", "--verify-merge", "-show_packets", "-show_frames", "framemd5", "framehash"))
    lines = queue.Queue(maxsize=8 if bulk_output else 256)
    errors = collections.deque(maxlen=80)
    done = threading.Event()

    def reader():
        try:
            records = iter(lambda: proc.stdout.readlines(32768), []) if bulk_output else ([line] for line in proc.stdout)
            for records_batch in records:
                while not done.is_set():
                    try:
                        lines.put(records_batch, timeout=.1)
                        break
                    except queue.Full:
                        continue
                if done.is_set():
                    return
        finally:
            while not done.is_set():
                try:
                    lines.put(None, timeout=.1)
                    break
                except queue.Full:
                    continue

    def err_reader():
        for line in proc.stderr:
            errors.append(line.rstrip())

    readers = [threading.Thread(target=reader, daemon=True),
               threading.Thread(target=err_reader, daemon=True)]
    for thread in readers:
        thread.start()
    governor = ResourceGovernor(proc, percent, cancel)
    governor.start()
    active_clock = getattr(cancel, "active_clock", time.monotonic)
    deadline = active_clock() + timeout_seconds if timeout_seconds is not None else None
    try:
        while True:
            _check_cancel(cancel)
            if deadline is not None and active_clock() > deadline:
                raise TimeoutError("抽样超过时间预算")
            try:
                batch = lines.get(timeout=.15)
            except queue.Empty:
                continue
            if batch is None:
                break
            for line in batch:
                yield line.rstrip("\r\n")
        code = proc.wait()
        readers[1].join(timeout=2)
        if code or (fail_on_stderr and errors):
            raise RuntimeError("FFmpeg / FFprobe 处理失败：\n" + "\n".join(errors)[-8000:])
    finally:
        done.set()
        governor.stop()
        if proc.poll() is None:
            proc.kill()
        proc.wait()
        for thread in readers:
            thread.join(timeout=2)
        proc.stdout.close()
        proc.stderr.close()


def _tool(name):
    found = shutil.which(name)
    if not found:
        raise RuntimeError(f"找不到 {name}，请将 FFmpeg 与 FFprobe 放入 bin 文件夹或 PATH。")
    return found


def require_media_filter(name, cancel):
    filters = set()
    for line in _lines([_tool("ffmpeg"), "-hide_banner", "-filters"], cancel, timeout_seconds=15):
        fields = line.split()
        if len(fields) >= 2:
            filters.add(fields[1])
    if name not in filters:
        raise RuntimeError(f"当前 FFmpeg 不含 {name} 滤镜，请更换引擎或改回默认设置。")


def _side_data(info):
    items = list(info.side_data)
    for frame in info.raw.get("frames", []):
        items.extend(frame.get("side_data_list", []))
    for frame in info.raw.get("first_frames", []):
        items.extend(frame.get("side_data_list", []))
    return items


def _hdr_params(info):
    result = []
    for data in _side_data(info):
        kind = data.get("side_data_type", "")
        if "Mastering display" in kind:
            def scaled(key, scale):
                return int(round(float(Fraction(data[key])) * scale))
            try:
                xy = lambda color: f"{scaled(color + '_x', 50000)},{scaled(color + '_y', 50000)}"
                result.append("master-display=" + f"G({xy('green')})B({xy('blue')})R({xy('red')})"
                              + f"WP({xy('white_point')})L({scaled('max_luminance', 10000)},{scaled('min_luminance', 10000)})")
            except (KeyError, ValueError, ZeroDivisionError):
                raise RuntimeError("HDR 静态元数据不完整，无法可靠保留。")
        if "Content light" in kind:
            result.append(f"max-cll={data.get('max_content', 0)},{data.get('max_average', 0)}")
    return list(dict.fromkeys(result))


def _pixel_for(encoder, source):
    tool = _tool("ffmpeg")
    inventory = _caps or {}
    formats = inventory.get("pixel_formats", {}).get(encoder) if inventory.get("ffmpeg") == tool else None
    pixel = compatible_pixel(source, formats or encoder_pixels(tool, encoder))
    if pixel:
        return pixel
    raise RuntimeError(f"{encoder} 无法保留 {source} 像素格式／位深，请选择 CPU 或兼容设备。")


def choose_encoder(plan, device=None):
    explicit = "cpu" if plan.settings.acceleration == "cpu" else plan.settings.encoder
    if plan.settings.acceleration == "cpu":
        # A saved GPU identity must never override an explicit software job.
        device = None
    codec = plan.video_codec
    cpu = SOFTWARE.get(codec)
    if not cpu:
        raise RuntimeError(f"暂不支持保持 {codec} 编码后重新压缩。")
    if explicit in ("cpu", "software"):
        explicit = cpu
    if explicit in ("nvenc", "qsv", "amf", "videotoolbox"):
        explicit = f"{codec}_{explicit}"
    hdr = _hdr_params(plan.info)
    if hdr and codec != "hevc":
        raise RuntimeError("当前已验证的 HDR10 静态元数据保留路径为 HEVC。")
    lossless = plan.settings.mode == "quality" and plan.settings.quality == 0
    # AOM offers real AV1 lossless; QSV/AMF quality=0 is not a lossless guarantee.
    lossy_only = ("qsv", "amf", "videotoolbox")
    if lossless and explicit == "auto" and (codec in ("av1", "vp9") or (device and device.get("kind") in lossy_only)):
        explicit = cpu
    if explicit != "auto":
        if explicit not in [cpu, f"{codec}_nvenc", *(f"{codec}_{kind}" for kind in lossy_only)]:
            raise RuntimeError("所选编码器与视频编码格式不匹配。")
        if lossless and explicit.rsplit("_", 1)[-1] in lossy_only:
            raise RuntimeError("所选硬件编码器不提供此处要求的无损保证，请改用 CPU。")
        kind = "cpu" if explicit in SOFTWARE.values() else explicit.rsplit("_", 1)[-1]
        if device is not None and kind != device.get("kind"):
            raise RuntimeError("所选编码器与执行设备不匹配。")
        chosen = device or {"kind": kind, "index": plan.settings.gpu_index}
        if device is None and kind != 'cpu':
            available = [d for d in capabilities().get('devices', []) if d.get('usable') and d.get('kind') == kind and explicit in d.get('encoders', [])]
            if not available:
                raise RuntimeError(f'没有通过实测的 {explicit} 设备，请选择兼容硬件或 CPU。')
            chosen = next((d for d in available if d['index'] == plan.settings.gpu_index), available[0])
        return explicit, _pixel_for(explicit, plan.info.video["pix_fmt"] if plan.settings.pixel_format == "source" else plan.settings.pixel_format), chosen
    if device:
        candidates = [cpu] if device.get("kind") == "cpu" else [f"{codec}_{device.get('kind')}"]
        devices = [device]
    else:
        devices = [d for d in capabilities().get("devices", []) if d.get("usable") and d.get("kind") != "cpu"]
        devices.append({"kind": "cpu", "index": 0, "encoders": [cpu]})
        candidates = []
    for candidate_device in devices:
        encoder = cpu if candidate_device.get("kind") == "cpu" else f"{codec}_{candidate_device['kind']}"
        if candidate_device.get("encoders") and encoder not in candidate_device["encoders"]:
            continue
        if lossless and candidate_device["kind"] in lossy_only:
            continue
        try:
            return encoder, _pixel_for(encoder, plan.info.video["pix_fmt"] if plan.settings.pixel_format == "source" else plan.settings.pixel_format), candidate_device
        except RuntimeError:
            continue
    raise RuntimeError("所选设备不能保留视频格式，请选择自动或 CPU。")


def _video_options(plan, encoder, pixel, bitrate, pass_number=0, slot=0, stats="pass"):
    spec = str(slot)
    opts = [f"-c:{spec}", encoder, f"-pix_fmt:{spec}", pixel,
            f"-fps_mode:{spec}", "passthrough", f"-enc_time_base:{spec}", "demux"]
    for prop, flag in [("color_range", "color_range"), ("color_space", "colorspace"),
                       ("color_transfer", "color_trc"), ("color_primaries", "color_primaries"),
                       ("chroma_location", "chroma_sample_location")]:
        value = plan.info.video.get(prop)
        if value and value not in ("unknown", "unspecified", "reserved"):
            opts += [f"-{flag}:{spec}", str(value)]
    preset = plan.settings.preset
    quality = plan.settings.quality
    size_mode = plan.settings.mode == "size"
    if size_mode:
        opts += [f"-b:{spec}", str(bitrate)]
    if encoder in ("libx264", "libx265"):
        opts += [f"-preset:{spec}", {"best": "placebo", "balanced": "medium", "fast": "fast"}.get(preset, "placebo")]
        if not size_mode:
            opts += [f"-crf:{spec}", str(quality)]
        if encoder == "libx264" and pass_number:
            opts += [f"-pass:{spec}", str(pass_number), f"-passlogfile:{spec}", stats]
            if pass_number == 1:
                opts += [f"-fastfirstpass:{spec}", "0"]
        if encoder == "libx265":
            params = _hdr_params(plan.info) + ["log-level=error"]
            for key, option in (("color_primaries", "colorprim"), ("color_transfer", "transfer"), ("color_space", "colormatrix")):
                value = plan.info.video.get(key)
                if value and value not in ("unknown", "unspecified", "reserved"):
                    params.append(f"{option}={value}")
            if plan.info.video.get("color_range") in ("tv", "pc"):
                params.append("range=full" if plan.info.video["color_range"] == "pc" else "range=limited")
            if pass_number:
                params += [f"pass={pass_number}", f"stats={stats}", "slow-firstpass=1"]
            if not size_mode and quality == 0:
                params += ["lossless=1"]
            opts += [f"-x265-params:{spec}", ":".join(params)]
    elif encoder == "libvpx-vp9":
        opts += [f"-deadline:{spec}", "good", f"-cpu-used:{spec}",
                 {"fast": "4", "balanced": "2"}.get(preset, "0"), f"-row-mt:{spec}", "1"]
        if not size_mode:
            opts += [f"-crf:{spec}", str(quality), f"-b:{spec}", "0"]
            if quality == 0:
                opts += [f"-lossless:{spec}", "1"]
        if pass_number:
            opts += [f"-pass:{spec}", str(pass_number), f"-passlogfile:{spec}", stats]
    elif encoder == "libaom-av1":
        opts += [f"-cpu-used:{spec}", str({"best": 0, "balanced": 4, "fast": 6}.get(preset, 0)),
                 f"-row-mt:{spec}", "1"]
        if not size_mode:
            opts += [f"-crf:{spec}", str(quality), f"-b:{spec}", "0"]
        if pass_number:
            opts += [f"-pass:{spec}", str(pass_number), f"-passlogfile:{spec}", stats]
    elif encoder.endswith("_nvenc"):
        opts += [f"-preset:{spec}", {"best": "p7", "balanced": "p4", "fast": "p1"}.get(preset, "p7")]
        if not size_mode and quality == 0:
            opts += [f"-tune:{spec}", "lossless", f"-rc:{spec}", "constqp", f"-qp:{spec}", "0"]
        else:
            lookahead = 32
            # With a very short HDR source NVENC can flush before its first
            # lookahead window fills and write zero-valued mastering/CLL SEI.
            frames = plan.info.packet_counts.get(plan.info.video["index"], 0)
            if (encoder == "hevc_nvenc" and plan.output_suffix in (".mp4", ".m4v", ".mov")
                    and 0 < frames <= lookahead and _hdr_params(plan.info)):
                lookahead = frames - 1
            opts += [f"-tune:{spec}", "hq", f"-rc:{spec}", "vbr", f"-multipass:{spec}", "fullres",
                     f"-rc-lookahead:{spec}", str(lookahead), f"-spatial-aq:{spec}", "1", f"-temporal-aq:{spec}", "1"]
            if not size_mode:
                opts += [f"-cq:{spec}", str(quality), f"-b:{spec}", "0"]
    elif encoder.endswith("_qsv"):
        opts += [f"-preset:{spec}", {"best": "veryslow", "balanced": "medium", "fast": "fast"}.get(preset, "veryslow")]
        if not size_mode:
            opts += [f"-global_quality:{spec}", str(quality)]
    elif encoder.endswith("_amf"):
        opts += [f"-quality:{spec}", "quality"]
        if not size_mode:
            opts += [f"-rc:{spec}", "cqp", f"-qp_i:{spec}", str(quality), f"-qp_p:{spec}", str(quality)]
    elif encoder.endswith("_videotoolbox"):
        opts += [f"-realtime:{spec}", "1" if preset == "fast" else "0"]
        if not size_mode:
            opts += [f"-q:{spec}", str(max(1, round(100 * (1 - quality / 51))))]
    return opts


def _media_streams(info):
    # MOV/MP4 muxers generate their own chapter track from -map_chapters.
    # Exclude only tracks explicitly referenced as chapters, not other data tracks.
    if any(s.get("codec_type") == "data" and s.get("codec_tag_string") == "text" for s in info.streams):
        chapters = chapter_stream_indices(info)
        return [s for s in info.streams if s["index"] not in chapters]
    return info.streams


def _mapped_streams(plan):
    actions = {a["index"]: a for a in plan.audio_actions}
    return [s for s in _media_streams(plan.info) if not (s.get("codec_type") == "audio" and actions.get(s["index"], {}).get("codec") == "drop")]


def output_dimensions(plan):
    width, height = plan.settings.width, plan.settings.height
    source_w, source_h = plan.info.video["width"], plan.info.video["height"]
    if width and not height:
        height = max(2, round(source_h * width / source_w / 2) * 2)
    if height and not width:
        width = max(2, round(source_w * height / source_h / 2) * 2)
    return width or source_w, height or source_h


def resize_filter(plan):
    """Keep the preview reference and the actual resize on the same scaler."""
    width, height = output_dimensions(plan)
    if plan.settings.resize_engine == "libplacebo":
        return (f"libplacebo=w={width}:h={height}:format={plan.info.video['pix_fmt']}:"
                "upscaler=ewa_lanczos:downscaler=ewa_lanczos:apply_dolbyvision=0:apply_filmgrain=0")
    return f"scale={width}:{height}:flags=lanczos"


def build_command(plan, destination, encoder, pixel, device, bitrate, pass_number=0, stats="pass", preflight=False):
    first = pass_number == 1 or preflight
    device_args = device_options(device) if device and device.get("kind") != "cpu" else {"input_args": [], "encoder_args": []}
    cmd = [_tool("ffmpeg"), "-hide_banner", "-nostdin", "-y", "-loglevel", "warning", "-xerror", "-err_detect", "explode", "-progress", "pipe:1", "-nostats"]
    cmd += device_args.get("input_args", [])
    cmd += ["-hwaccel", "none"] if plan.settings.acceleration == "cpu" else decode_options(device or {})
    cmd += ["-noautorotate", "-copyts"]
    # An AAC priming packet may have a negative timestamp while the picture,
    # captions and chapters already start at zero. Preserve that playback clock.
    # Analysis-only/segment commands still work in a normalized frame timeline.
    has_preroll = finite_number(plan.info.raw.get("format", {}).get("start_time")) < 0
    if first or not has_preroll:
        cmd.append("-start_at_zero")
    cmd += ["-i", plan.info.path]
    streams = [plan.info.video] if first else _mapped_streams(plan)
    for stream in streams:
        cmd += ["-map", f"0:{stream['index']}"]
    cmd += ["-c", "copy", "-map_metadata", "0", "-map_chapters", "-1" if first else "0"]
    slot = next(i for i, s in enumerate(streams) if s["index"] == plan.info.video["index"])
    surface = (device or {}).get("decode_pipeline")
    cmd += _video_options(plan, encoder, surface if surface in ("cuda", "qsv", "videotoolbox_vld") else pixel, bitrate, pass_number, slot, stats)
    if encoder.endswith("_nvenc") and (device or {}).get("bounded_vbr") and plan.settings.mode == "size":
        bucket = min(2_147_483_647, round(bitrate * vbv_buffer_seconds(plan.info.duration)))
        cmd += [f"-maxrate:{slot}", str(bitrate), f"-bufsize:{slot}", str(bucket)]
    if encoder.endswith('_qsv') and plan.info.packet_index.get('is_vfr'):
        # QSV's reordered DTS calculation can regress across irregular PTS
        # gaps. Preserve VFR by avoiding that reorder, never converting to CFR.
        cmd += [f'-bf:{slot}', '0']
    if encoder in ("hevc_nvenc", "av1_nvenc") and (plan.settings.mode == "size" or plan.settings.quality > 0):
        split = (device or {}).get("nvenc_split", plan.settings.nvenc_split)
        if split != "auto":
            cmd += [f"-split_encode_mode:{slot}", split]
    location = {"left": 0, "center": 1, "topleft": 2, "top": 3, "bottomleft": 4, "bottom": 5}.get(plan.info.video.get("chroma_location"))
    if location is not None and plan.video_codec in ("h264", "hevc"):
        cmd += [f"-bsf:{slot}", f"{plan.video_codec}_metadata=chroma_sample_loc_type={location}"]
    filters = []
    if plan.settings.width or plan.settings.height:
        filters.append(resize_filter(plan))
        filters.append(f"setsar={plan.info.video.get('sample_aspect_ratio', '1:1').replace(':', '/')}")
    if plan.settings.frame_rate:
        filters += [f"fps={plan.settings.frame_rate}"]
    if filters:
        cmd += [f"-filter:{slot}", ",".join(filters)]
    cmd += device_args.get("encoder_args", [])
    if not first:
        if has_preroll:
            cmd += ["-avoid_negative_ts", "disabled"]
        actions = {a["index"]: a for a in plan.audio_actions}
        for index, stream in enumerate(streams):
            disposition = "+".join(k for k, v in stream.get("disposition", {}).items() if v)
            cmd += [f"-disposition:{index}", disposition or "0"]
            cmd += [f"-map_metadata:s:{index}", f"0:s:{stream['index']}"]
            if stream.get("codec_type") == "audio":
                action = actions.get(stream["index"], {"codec": "copy"})
                if action["codec"] != "copy" and "prepared_slot" not in action:
                    cmd += [f"-c:{index}", action["codec"], f"-b:{index}", str(action["bitrate"])]
                    if stream.get("sample_rate"):
                        cmd += [f"-ar:{index}", str(stream["sample_rate"])]
                    if stream.get("channels"):
                        cmd += [f"-ac:{index}", str(stream["channels"])]
        from .audio_fit import attach
        attach(cmd, plan, streams, 1)
        if plan.output_suffix in (".mp4", ".mov"):
            cmd += ["-movflags", "+faststart+use_metadata_tags"]
    if preflight:
        cmd += ["-frames:v", "8"]
    if first:
        cmd += ["-f", "null", os.devnull]
    else:
        cmd += [str(destination)]
    return cmd


def _run_encode(command, duration, progress, cancel, percent, cwd, label, telemetry=None, frame_total=None):
    estimator = ProgressEstimator(duration, clock=getattr(cancel, "active_clock", None), frame_total=frame_total)
    values = {}
    for line in _lines(command, cancel, percent, cwd):
        if "=" in line:
            key, value = line.split("=", 1)
            values[key] = value.strip()
        if line.startswith("progress="):
            data = estimator.update(values, label)
            progress(min(.999, data["fraction"]), label)
            if telemetry:
                telemetry(data)
            values = {}


def log_command(progress, phase, command):
    logger = getattr(progress, 'command', None)
    if logger:
        logger(phase, command)


def preflight_pipeline(plan, encoder, pixel, device, cancel, progress, cwd=None, sample_frames=8):
    def run():
        command = build_command(plan, None, encoder, pixel, device, plan.video_bitrate, preflight=True)
        command[command.index("-frames:v") + 1] = str(sample_frames)
        log_command(progress, '硬件预检', command)
        metrics = []
        _run_encode(command, plan.info.duration, lambda *args: None, cancel, plan.settings.resource_percent, cwd,
                    "硬件通路预检", metrics.append)
        return metrics
    try:
        return run()
    except Cancelled:
        raise
    except RuntimeError as exc:
        if 'Frame Dimension less than the minimum' in str(exc):
            raise
        if plan.settings.nvenc_split == "forced" and encoder in ("hevc_nvenc", "av1_nvenc") and device.get("nvenc_split") != "auto":
            device["nvenc_split"] = "auto"
            device["split_reason"] = "多 NVENC 分帧预检失败，恢复驱动自动模式：" + str(exc)[-500:]
            progress(0, device["split_reason"])
            try:
                return run()
            except Cancelled:
                raise
            except RuntimeError as retry:
                exc = retry
        if device.get("decode_pipeline") not in ("cuda", "qsv", "videotoolbox_vld"):
            raise
        # A decoder failure must not permanently disable multiple NVENC
        # engines. Retry the requested split policy with software frames.
        if plan.settings.nvenc_split == 'forced' and encoder in ('hevc_nvenc', 'av1_nvenc'):
            device.pop('nvenc_split', None)
        device["decode_pipeline"] = "cpu"
        device["decode_reason"] = f"硬解预检失败，保留 {encoder} 硬件编码，回退 CPU 解码：{str(exc)[-1500:]}"
        progress(0, device["decode_reason"])
        try:
            metrics = run()
            if device.get('nvenc_split', plan.settings.nvenc_split) == 'forced':
                device.pop('split_reason', None)
            return metrics
        except Cancelled:
            raise
        except RuntimeError as retry:
            if plan.settings.nvenc_split != 'forced' or encoder not in ('hevc_nvenc', 'av1_nvenc'):
                raise
            device['nvenc_split'] = 'auto'
            device['split_reason'] = 'CPU 解码下多 NVENC 分帧仍无法使用，恢复驱动自动：' + str(retry)[-500:]
            progress(0, device['split_reason'])
            return run()


def _fraction(value):
    try:
        return Fraction(str(value).replace(":", "/"))
    except (ValueError, ZeroDivisionError):
        return None


def _normalized_pixel(pix):
    return {"yuvj420p": "yuv420p", "yuvj422p": "yuv422p", "yuvj444p": "yuv444p"}.get(pix, pix)


def _rotation(stream):
    for side in stream.get("side_data_list", []):
        if "rotation" in side:
            return round(float(side["rotation"]) % 360, 3)
    return round(float(stream.get("tags", {}).get("rotate", 0)) % 360, 3)


def verify_properties(plan, output_info, *, check_encode_origin=False):
    failures = []
    if plan.settings.strict and output_info.raw.get("color_range_conflict"):
        failures.append("输出封装色彩范围与实际解码画面冲突")
    if check_encode_origin and not plan.settings.frame_rate:
        # Encoding shifts a positive input origin to zero and keeps negative
        # decoder preroll. A common mux shift is invisible to relative A/V tests.
        source_start = finite_number(plan.info.video.get("start_time"), None)
        output_start = finite_number(output_info.video.get("start_time"), None)
        if source_start is not None and output_start is not None:
            origin = max(0., finite_number(plan.info.raw.get("format", {}).get("start_time")))
            tolerance = max(.0021, float(_fraction(plan.info.video.get("time_base")) or 0),
                            float(_fraction(output_info.video.get("time_base")) or 0))
            if abs(source_start - origin - output_start) > tolerance:
                failures.append("视频播放起点在编码或封装时发生偏移")
    source_streams = _mapped_streams(plan)
    dest_streams = _media_streams(output_info)
    if len(source_streams) != len(dest_streams):
        failures.append("流数量改变")
    audio = {a["index"]: a for a in plan.audio_actions}
    for source, dest in zip(source_streams, dest_streams):
        if source.get("codec_type") != dest.get("codec_type"):
            failures.append(f"流 {source['index']} 的类型改变")
            continue
        primary = source["index"] == plan.info.video["index"]
        action = audio.get(source["index"], {"codec": "copy"})
        expected = plan.video_codec if primary else (source.get("codec_name") if action["codec"] == "copy" else {"libopus": "opus", "libmp3lame": "mp3"}.get(action["codec"], action["codec"]))
        if expected != dest.get("codec_name"):
            failures.append(f"流 {source['index']} 编码不符合计划")
        keys = []
        if source.get("codec_type") == "video":
            keys = ["width", "height", "color_range", "color_space", "color_transfer", "color_primaries", "chroma_location", "field_order"]
            expected_pixel = plan.settings.pixel_format if primary and plan.settings.pixel_format != "source" else source.get("pix_fmt")
            if _normalized_pixel(expected_pixel) != _normalized_pixel(dest.get("pix_fmt")):
                failures.append("视频像素格式或位深改变")
            if primary:
                expected_width, expected_height = output_dimensions(plan)
                if (expected_width, expected_height) != (dest.get("width"), dest.get("height")):
                    failures.append("输出分辨率不符合所选规格")
                keys = [k for k in keys if k not in ("width", "height")]
            for key in ("sample_aspect_ratio",):
                if _fraction(source.get(key)) and _fraction(source.get(key)) != _fraction(dest.get(key)):
                    failures.append(f"{key} 改变")
            if _rotation(source) != _rotation(dest):
                failures.append("旋转／方向元数据改变")
        if source.get("codec_type") == "audio":
            keys = ["sample_rate", "channels", "channel_layout"]
            if action["codec"] == "copy":
                keys += ["bits_per_raw_sample", "bits_per_sample"]
        for key in keys:
            original = source.get(key)
            if original not in (None, "unknown", "unspecified", "0", 0, "N/A") and str(original) != str(dest.get(key)):
                failures.append(f"流 {source['index']}：{key} 从 {original} 变为 {dest.get(key)}")
        for key in ("language", "title"):
            original = source.get("tags", {}).get(key)
            if original and dest.get("tags", {}).get(key) != original:
                failures.append(f"流 {source['index']} 的 {key} 标签改变")
        for key, value in source.get("disposition", {}).items():
            if bool(value) != bool(dest.get("disposition", {}).get(key, 0)):
                failures.append(f"流 {source['index']} 的 {key} disposition 改变")
    a_chapters = plan.info.raw.get("chapters", [])
    b_chapters = output_info.raw.get("chapters", [])
    if len(a_chapters) != len(b_chapters):
        failures.append("章节数量改变")
    for a, b in zip(a_chapters, b_chapters):
        for field in ("start_time", "end_time"):
            if abs(float(a.get(field, 0)) - float(b.get(field, 0))) > .002:
                failures.append("章节时间改变")
        if a.get("tags", {}).get("title") != b.get("tags", {}).get("title"):
            failures.append("章节标题改变")
    for key in ("title", "artist", "album", "comment", "description", "copyright", "creation_time"):
        original = plan.info.raw.get("format", {}).get("tags", {}).get(key)
        actual = output_info.raw.get("format", {}).get("tags", {}).get(key)
        if original and original != actual:
            # MP4 normalizes the textual date while preserving its instant.
            if key == "creation_time":
                from datetime import datetime
                try:
                    if datetime.fromisoformat(original.replace("Z", "+00:00")) == datetime.fromisoformat(actual.replace("Z", "+00:00")):
                        continue
                except (TypeError, ValueError, AttributeError):
                    pass
            failures.append(f"全局 {key} 元数据改变")
    for source, dest in zip(source_streams, dest_streams):
        if source.get("codec_type") != "audio":
            continue
        try:
            source_delta = float(source["start_time"]) - float(plan.info.video["start_time"])
            dest_delta = float(dest["start_time"]) - float(output_info.video["start_time"])
        except (KeyError, TypeError, ValueError):
            continue
        tolerance = .0021 if audio[source["index"]]["codec"] == "copy" else max(.04, 2048 / float(source.get("sample_rate", 48000)))
        if abs(source_delta - dest_delta) > tolerance:
            failures.append(f"音轨 {source['index']} 相对视频的同步偏移改变")
    expected_hdr = set(_hdr_params(plan.info))
    if expected_hdr and not expected_hdr.issubset(set(_hdr_params(output_info))):
        failures.append("HDR10 静态元数据未完整保留")
    # Container duration includes padding; decoded frame timestamps are checked separately.
    if abs(plan.info.duration - output_info.duration) > max(.15, 2 / max(1, float(_fraction(plan.info.video.get("avg_frame_rate")) or 25))):
        failures.append("时长变化超出音频封装容差")
    return failures


def _timestamps(path, stream_index, cancel, percent, verified_dynamic=False, expected_range=None):
    from .media import unsupported_side_data
    # ffprobe defaults to a single decoder thread, even when ffmpeg's
    # decoder uses automatic threading for the same stream.
    cmd = [_tool("ffprobe"), "-v", "error", "-threads", "auto", "-select_streams", str(stream_index),
           "-show_frames", "-show_entries", "frame=best_effort_timestamp_time,color_range:frame_side_data=side_data_type", "-of", "compact=p=0:nk=0", str(path)]
    for line in _lines(cmd, cancel, percent):
        if unsupported_side_data(line.lower(), verified_dynamic):
            raise RuntimeError("完整帧扫描发现当前不支持保留的动态 HDR／立体元数据，未发布输出。")
        match = re.search(r"(?:^|\|)best_effort_timestamp_time=([+-]?[\d.]+)", line)
        if match:
            if expected_range in ("tv", "pc"):
                decoded = re.search(r"(?:^|\|)color_range=(tv|pc)(?:\||$)", line)
                if decoded and decoded.group(1) != expected_range:
                    raise RuntimeError("逐帧检查发现画面色彩范围与封装标签冲突，未发布输出。")
            yield float(match.group(1))


def _verify_frames(plan, output_info, cancel, progress, telemetry=None):
    clock = getattr(cancel, "active_clock", time.monotonic)
    estimator = ProgressEstimator(plan.info.duration, clock=clock,
                                  frame_total=plan.info.packet_counts.get(plan.info.video["index"], 0))
    last_update = clock()
    expected_range = plan.info.video.get("color_range") if plan.settings.strict else None
    if plan.settings.frame_rate:
        count = sum(1 for _ in _timestamps(output_info.path, output_info.video["index"], cancel,
                                             plan.settings.resource_percent, expected_range=expected_range))
        expected = float(Fraction(plan.settings.frame_rate))
        if count < 1 or abs(count / max(.001, plan.info.duration) - expected) > max(1, expected * .08):
            raise RuntimeError("高级帧率转换的实际帧数校验失败。")
        return count
    extra = (getattr(plan, "dynamic_hdr", False), expected_range)
    source = _timestamps(plan.info.path, plan.info.video["index"], cancel, plan.settings.resource_percent, *extra)
    output = _timestamps(output_info.path, output_info.video["index"], cancel, plan.settings.resource_percent, *extra)
    first_a = first_b = None
    tolerance = max(.0021, float(_fraction(plan.info.video.get("time_base")) or 0), float(_fraction(output_info.video.get("time_base")) or 0))
    count = 0
    try:
        for a, b in itertools.zip_longest(source, output):
            _check_cancel(cancel)
            if a is None or b is None:
                raise RuntimeError("校验失败：编码前后帧数不同，未发布输出。")
            if first_a is None:
                first_a, first_b = a, b
            if abs((a - first_a) - (b - first_b)) > tolerance:
                raise RuntimeError(f"校验失败：第 {count + 1} 帧时间戳发生改变，未发布输出。")
            count += 1
            if clock() - last_update >= 1:
                progress(.96, f"完整校验 · 逐帧时间轴：{count:,} 帧")
                if telemetry:
                    telemetry(estimator.update({"frame": count}, "校验 · 逐帧时间轴"))
                last_update = clock()
    finally:
        source.close()
        output.close()
    if count == 0:
        raise RuntimeError("校验失败：未发现可解码的视频帧。")
    if telemetry:
        telemetry(estimator.update({"frame": count, "progress": "end"}, "校验 · 逐帧时间轴"))
    return count


def _frame_hashes(info, cancel, percent):
    command = [_tool("ffmpeg"), "-hide_banner", "-nostdin", "-v", "error", "-noautorotate", "-i", info.path,
               "-map", f"0:{info.video['index']}", "-fps_mode", "passthrough",
               "-c:v", "rawvideo", "-pix_fmt", info.video["pix_fmt"], "-f", "framemd5", "-"]
    for line in _lines(command, cancel, percent):
        if line and not line.startswith("#"):
            yield line.rsplit(",", 1)[-1].strip()


def _verify_lossless(plan, output_info, cancel, telemetry=None):
    if plan.settings.width or plan.settings.height or plan.settings.frame_rate or plan.settings.pixel_format != "source":
        return False
    source = _frame_hashes(plan.info, cancel, plan.settings.resource_percent)
    output = _frame_hashes(output_info, cancel, plan.settings.resource_percent)
    clock = getattr(cancel, "active_clock", time.monotonic)
    estimator = ProgressEstimator(plan.info.duration, clock=clock,
                                  frame_total=plan.info.packet_counts.get(plan.info.video["index"], 0))
    count, last_update = 0, clock()
    try:
        for a, b in itertools.zip_longest(source, output):
            if a is None or b is None or a != b:
                raise RuntimeError("无损校验失败：解码后的像素数据发生变化，未发布输出。")
            count += 1
            if telemetry and clock() - last_update >= 1:
                telemetry(estimator.update({"frame": count}, "校验 · 无损像素"))
                last_update = clock()
    finally:
        source.close()
        output.close()
    if telemetry:
        telemetry(estimator.update({"frame": count, "progress": "end"}, "校验 · 无损像素"))
    return True


def verify_copied(plan, output_info, indices, mapping, cancel):
    from .trackclock import TrackClock
    with TrackClock(plan.info, output_info, mapping, indices) as clocks:
        pct = plan.settings.resource_percent
        mapped = [mapping[i] for i in indices]
        if pct == 100 and len(indices) > 1 and plan.info.duration >= 120 and (os.cpu_count() or 1) >= 4:
            from concurrent.futures import ThreadPoolExecutor
            # Separate input/output spools. Both readers exit before TrackClock
            # closes its files, even on error or cancellation.
            with ThreadPoolExecutor(max_workers=1) as pool:
                reader = pool.submit(_packet_hashes, plan.info, indices, cancel, pct, clocks, False)
                dest = _packet_hashes(output_info, mapped, cancel, pct, clocks, True)
                source = reader.result()
        else:
            source = _packet_hashes(plan.info, indices, cancel, pct, clocks, False)
            dest = _packet_hashes(output_info, mapped, cancel, pct, clocks, True)
        for index in indices:
            if source.get(index) != dest.get(mapping[index]):
                raise RuntimeError(f"校验失败：要求原样保留的流 {index} 数据发生变化，未发布输出。")
        clocks.verify(cancel)


def _packet_hashes(info, indices, cancel, percent, clocks=None, out=False):
    if not indices:
        return {}
    hashes = {}
    selected = []
    if len(indices) == 1:
        selected = ["-select_streams", str(indices[0])]
    else:
        kinds = {s.get("codec_type") for s in info.streams if s["index"] in indices}
        if kinds == {"audio"} or kinds == {"subtitle"}:
            selected = ["-select_streams", "a" if kinds == {"audio"} else "s"]
    cmd = [_tool("ffprobe"), "-v", "error", *selected, "-show_packets", "-show_data_hash", "sha256",
           "-show_entries", "packet=stream_index,pts_time,duration_time,data_hash:packet_side_data=", "-of", "compact=p=0:nk=0", info.path]
    for line in _lines(cmd, cancel, percent):
        fields = dict(x.split("=", 1) for x in line.split("|") if "=" in x)
        if "stream_index" in fields:
            index = int(fields["stream_index"])
            if index in indices:
                if clocks:
                    clocks.add(out, index, fields.get("pts_time"), fields.get("duration_time"))
                digest = fields.get("data_hash", "")
                if not re.fullmatch(r"SHA256:[0-9a-fA-F]{64}", digest):
                    raise RuntimeError("保留轨道的数据包缺少有效内容哈希，未发布输出。")
                if index not in hashes:
                    hashes[index] = hashlib.sha256()
                hashes[index].update(digest.encode())
    return {k: v.hexdigest() for k, v in hashes.items()}


def _attachment_hashes(info, cancel, percent):
    attachments = [s for s in info.streams if s.get("codec_type") == "attachment"]
    hashes = {s["index"]: s.get("extradata_hash") for s in attachments}
    # MediaInfo objects produced by older versions lack the hash in their
    # header probe. Keep those callers working and reject an unprovable copy.
    if any(digest is None for digest in hashes.values()):
        command = [_tool("ffprobe"), "-v", "error", "-select_streams", "t",
                   "-show_streams", "-show_data_hash", "sha256", "-show_entries",
                   "stream=index,extradata_hash", "-of", "compact=p=0:nk=0", info.path]
        for line in _lines(command, cancel, percent):
            fields = dict(x.split("=", 1) for x in line.split("|") if "=" in x)
            if "index" in fields and "extradata_hash" in fields:
                hashes[int(fields["index"])] = fields["extradata_hash"]
    if any(not re.fullmatch(r"SHA256:[0-9a-fA-F]{64}", digest or "") for digest in hashes.values()):
        raise RuntimeError("附件缺少有效的 SHA-256 内容校验值，未发布输出。")
    return hashes


def run_job(plan, output_path: str, progress: Callable = lambda fraction, message: None,
            cancel: threading.Event | None = None, device: dict | None = None, telemetry=None):
    _check_cancel(cancel)
    if plan.errors:
        raise ValueError("\n".join(plan.errors))
    output = Path(output_path).resolve()
    if output == Path(plan.info.path).resolve() or (output.exists() and not plan.settings.resume_segments):
        raise ValueError("输出文件已存在或与原文件相同，请选择新文件名。")
    if output.suffix.lower() != plan.output_suffix:
        raise ValueError(f"计划封装为 {plan.output_suffix}，输出扩展名必须一致。")
    output.parent.mkdir(parents=True, exist_ok=True)
    journal = JobJournal(output)
    try:
        journal.write("开始", f"源文件：{plan.info.path}\n输出：{output}\n目标：{plan.target_bytes} 字节；模式：{plan.settings.mode}")
        if plan.passthrough:
            journal.write("说明", "已低于上限，直接复制并回读校验。")
        elif plan.settings.mode.startswith('split_'):
            journal.write("说明", "拆分仅复制全部原码流，全部分段校验后交付。")
        elif plan.settings.mode == "orient":
            journal.write("说明", "独立旋转与镜像，按源文件当前显示方向处理。")
        elif plan.settings.retiming:
            journal.write("说明", "按源文件的播放时间轴变速。单独变速优先复用原视频码流，组合任务按变速后的素材规划压缩。")
        elif plan.settings.resume_segments:
            journal.write("说明", "已启用断点续作。中断后保留已提交的视频段；恢复相同任务时验证并复用，合并校验后发布。")
        else:
            journal.write("说明", "每轮为完整重新编码；只在拟合、校验结束后发布成品，取消会清理本任务临时视频。预计剩余仅对应当前轮/阶段。")
        journal.write('设置', json.dumps(dataclasses.asdict(plan.settings), ensure_ascii=False))
        progress(0, f"任务日志：{journal.path}")

        def report(value, message):
            journal.progress(value, message)
            progress(value, message)

        report.command = lambda phase, command: journal.write('命令', phase + '\n' + json.dumps(command, ensure_ascii=False))
        report.log_path = str(journal.path)

        def metrics(data):
            data = dict(data, resource_percent=getattr(cancel, 'percent', plan.settings.resource_percent),
                        paused=getattr(cancel, 'paused', False))
            journal.metrics(data)
            if telemetry:
                telemetry(data)

        result = None
        if output.exists() and plan.settings.resume_segments and not plan.settings.mode.startswith("split_"):
            from .checkpoint import recover_publication
            result = recover_publication(plan, output, cancel, report)
        if result is None:
            result = _run_job(plan, output_path, report, cancel, device, metrics)
        result["log_path"] = str(journal.path)
        journal.write("成功", f"成品：{result['path']}；实际大小：{result['size']:,} 字节；报告：{result['report_path']}")
        return result
    except Exception as exc:
        was_cancelled = isinstance(exc, Cancelled) or bool(cancel and cancel.is_set())
        try:
            journal.write("取消" if was_cancelled else "失败", str(exc))
        except OSError:
            pass
        if isinstance(exc, OSError):
            # Preserve errno and specific types such as FileExistsError so
            # callers still recognize output races and disk failures.
            exc.activity_log_path = str(journal.path)
            raise
        kind = Cancelled if was_cancelled else ValueError if isinstance(exc, ValueError) else RuntimeError
        raise kind(f"{exc}\n任务日志：{journal.path}") from exc
    finally:
        journal.close()


def _run_job(plan, output_path: str, progress: Callable, cancel=None, device=None, telemetry=None):
    if plan.settings.mode == "orient":
        from .orientation_job import run_orientation_job
        return run_orientation_job(plan, output_path, progress, cancel, telemetry)
    if plan.settings.mode.startswith('split_'):
        from .splitter import run_split
        return run_split(plan, output_path, progress, cancel, telemetry)
    if plan.settings.retiming:
        from .speed_job import run_speed_job
        return run_speed_job(plan, output_path, progress, cancel, device, telemetry)
    job_started = stage_started = time.perf_counter()
    stages = {}

    def finish_stage(name):
        # Non-overlapping wall times include pauses, throttling and all retries.
        nonlocal stage_started
        now = time.perf_counter()
        stages[name] = stages.get(name, 0.) + (now - stage_started)
        stage_started = now

    if plan.errors:
        raise ValueError("\n".join(plan.errors))
    plan = copy.deepcopy(plan)
    cancel = cancel or threading.Event()
    _check_cancel(cancel)
    output = Path(output_path).resolve()
    source = Path(plan.info.path).resolve()
    if source == output or output.exists():
        raise ValueError("输出文件已存在或与原文件相同，请选择新文件名。")
    if output.suffix.lower() != plan.output_suffix:
        raise ValueError(f"计划封装为 {plan.output_suffix}，输出扩展名必须一致。")
    output.parent.mkdir(parents=True, exist_ok=True)
    source_stat = source.stat()
    fingerprint = plan.info.raw.get("source_fingerprint")
    if fingerprint and (source_stat.st_size != fingerprint["size"] or source_stat.st_mtime_ns != fingerprint["mtime_ns"]):
        raise RuntimeError("源文件在分析后发生变化，请重新添加并分析。")
    target = plan.target_bytes if plan.settings.mode == "size" else None
    if target is not None and target < 1:
        raise ValueError("目标大小必须大于零。")
    if plan.passthrough:
        from .delivery import deliver_copy
        return deliver_copy(plan, output, cancel, progress)
    if plan.settings.resize_engine == "libplacebo" and (plan.settings.width or plan.settings.height):
        require_media_filter("libplacebo", cancel)
    # Packet side data alone can miss mid-stream HEVC SEI on FFprobe-only hosts.
    # The full validation path checks decoded frames unless the output is retimed.
    if (plan.settings.strict and plan.info.video.get("codec_name") == "hevc"
            and plan.info.packet_index.get("scanner") != "native"):
        from .validation import validation_mode
        if validation_mode(plan) == "fast" or plan.settings.frame_rate:
            progress(0, "未启用原生扫描器，逐帧检查 HEVC 原片的动态 HDR 信息…")
            count = sum(1 for _ in _timestamps(plan.info.path, plan.info.video["index"], cancel,
                                                plan.settings.resource_percent))
            if not count:
                raise RuntimeError("未读取到有效的 HEVC 画面，无法验证动态 HDR 信息。")
    encoder, pixel, chosen_device = choose_encoder(plan, device)
    chosen_device = select_pipeline(plan, encoder, chosen_device)
    records = []
    warnings = list(plan.notes)
    if any(a["codec"] not in ("copy", "drop") for a in plan.audio_actions):
        message = "音频转码 · 该格式不支持硬件加速（当前 FFmpeg 音频路径），使用 CPU 软解软编。"
        warnings.append(message)
        progress(0, message)
    if (chosen_device.get("kind") == "cpu" and plan.settings.acceleration == "auto"
            and plan.settings.encoder == "auto" and device is None):
        message = "该格式不支持硬件加速（当前设备及输出规格），自动使用 CPU 软解软编。"
        warnings.append(message)
        progress(0, message)
    if _hdr_params(plan.info):
        warnings.append("HDR10 静态元数据按数值校验；Matroska HEVC 分别保留封装与码流元数据。")
    configuration = None
    if plan.settings.acceleration == "parallel":
        from .parallel import prepare
        configuration = prepare(plan, cancel, progress)
        warnings.append(configuration["note"])
        encoder, pixel, chosen_device = configuration["devices"][0]
    label = " + ".join(d[0] for d in configuration["devices"]) if configuration and configuration["segments"] else encoder
    progress(0, f"准备：{label} · {pixel} · 按所选视频规格编码")
    with ExitStack() as resources:
        checkpoint = None
        work = None if plan.settings.resume_segments else resources.enter_context(
            tempfile.TemporaryDirectory(prefix=".frameshrink-", dir=output.parent))
        try:
            if not plan.settings.resume_segments and target and encoder.endswith("_nvenc") and use_vbv(plan) and not (
                    configuration and configuration["segments"]):
                chosen_device = dict(chosen_device, bounded_vbr=True)
            # Parallel preparation already tested every selected pipeline.
            # A fallback to continuous encoding can change the VBR settings.
            if not (configuration and configuration["segments"]):
                preflight_pipeline(plan, encoder, pixel, chosen_device, cancel, progress, work)
        except RuntimeError as exc:
            if isinstance(exc, Cancelled):
                raise
            if plan.settings.encoder != "auto" or device is not None or encoder == SOFTWARE[plan.video_codec]:
                raise
            warnings.append(f"该格式不支持硬件加速，自动切换 CPU 软解软编。{str(exc)[-500:]}")
            encoder = SOFTWARE[plan.video_codec]
            pixel = _pixel_for(encoder, plan.info.video["pix_fmt"] if plan.settings.pixel_format == "source" else plan.settings.pixel_format)
            chosen_device = select_pipeline(plan, encoder, {"kind": "cpu", "index": 0})
            progress(0, f"该格式不支持硬件加速，已切换 CPU 软解软编（{encoder}）")
        warnings.append(chosen_device["decode_reason"])
        finish_stage("prepare_and_preflight")
        if chosen_device.get("split_reason"):
            warnings.append(chosen_device["split_reason"])
        progress(0, "视频通路：" + chosen_device["decode_reason"])
        if encoder.endswith('_nvenc'):
            effective = chosen_device.get('nvenc_split', plan.settings.nvenc_split)
            lossless = plan.settings.mode == 'quality' and plan.settings.quality == 0
            progress(0, f'NVIDIA 编码引擎策略：{"无损模式不分帧" if lossless else effective}；预设 {plan.settings.preset}；运行时间预算 {getattr(cancel, "percent", plan.settings.resource_percent)}%。')
        from . import audio_fit
        if plan.audio_policy == "lossless":
            if work is None:
                work = resources.enter_context(tempfile.TemporaryDirectory(prefix=".fs-audio-", dir=output.parent))
            audio_fit.prepare(plan, work, progress, cancel)
        if plan.settings.resume_segments:
            from .checkpoint import Checkpoint
            from .parallel import prepare_single
            if not configuration or not configuration["segments"]:
                configuration = prepare_single(plan, (encoder, pixel, chosen_device), progress)
            checkpoint = resources.enter_context(Checkpoint.for_job(plan, output, configuration, cancel=cancel, progress=progress))
            configuration["checkpoint"] = checkpoint
            work = str(checkpoint.workdir)
            progress(0, f"断点目录：{checkpoint.directory}")
        workdir = Path(work)
        dynamic = None
        if plan.dynamic_hdr:
            from .dynamic_hdr import Metadata
            progress(0., "按显示时间索引动态 HDR 消息…")
            dynamic = resources.enter_context(Metadata(workdir, cancel, plan.settings.resource_percent))
            dynamic.read_source(plan.info.path)
        calibration = checkpoint.calibration if checkpoint else None
        if calibration is None and plan.audio_policy == "lossless":
            calibration = dict(status="measured_audio", bitrate=plan.video_bitrate)
        if calibration is None:
            calibration = calibrate(plan, encoder, pixel, chosen_device, bool(configuration and configuration["segments"]),
                                    work, cancel, progress)
            if checkpoint:
                checkpoint.save_calibration(calibration)
        if calibration.get("bounded_vbr") is False:
            chosen_device["bounded_vbr"] = False
            progress(0, "三处试编均显著低于预算，采用可变码率以充分利用复杂场景所需空间。")
        if chosen_device.get("bounded_vbr") and plan.info.duration < MIN_SECONDS:
            message = "保留音轨占目标一半以上，使用原预算内的 NVENC 码率缓冲区，减少整片重试。"
            warnings.append(message)
            progress(0, message)
        bitrate = int(calibration["bitrate"])
        if checkpoint:
            bitrate = checkpoint.initial_bitrate(bitrate)
        best = None
        best_size = 0
        best_actions = None
        best_join = None
        low_bitrate = None
        high_bitrate = None
        attempts = max(1, min(12, plan.settings.max_attempts)) if target else 1
        fit_fraction = 1 - max(.002, min(.25, plan.settings.size_tolerance))
        if plan.settings.fit_strategy not in ("first_below", "close"):
            raise ValueError("未知大小拟合策略")
        expected_frames = (math.ceil(plan.info.duration * float(Fraction(plan.settings.frame_rate))) if plan.settings.frame_rate
                           else plan.info.packet_counts.get(plan.info.video["index"]))
        # Aim below the cap, then measure real mux overhead instead of relying on estimates.
        for attempt in range(attempts):
            finish_stage("first_pass_planning" if attempt == 0 else "size_decisions")
            _check_cancel(cancel)
            if checkpoint:
                bitrate = checkpoint.fit_bitrate(attempt, bitrate, plan.audio_actions)
            if best is not None and getattr(cancel, "finish", threading.Event()).is_set():
                progress(.90, "提前结束拟合，开始校验已得到的候选结果")
                break
            # A previous candidate can be retained when the next encode is interrupted.
            fit_cancel = FitControl(cancel) if isinstance(cancel, TaskControl) else cancel
            if isinstance(cancel, TaskControl):
                cancel.fitting = True
            free = shutil.disk_usage(workdir).free
            estimated = target or max(plan.info.size, plan.estimated_bytes)
            required = max(16 * 1024**2, int(estimated * (3.2 if configuration and configuration["segments"] else 2.15)))
            if not checkpoint and free < required:
                if best is not None:
                    warnings.append("剩余磁盘空间不足以继续拟合，校验并交付已有低于目标的候选。")
                    break
                raise RuntimeError(f"输出盘空间不足：可用 {free:,} 字节，当前轮建议至少 {required:,} 字节。")
            attempt_path = workdir / f"attempt-{attempt}{plan.output_suffix}"
            use_parallel = bool(configuration and configuration["segments"])
            two_pass = bool(target and encoder in SOFTWARE.values() and not use_parallel)
            phase = f"第 {attempt + 1} 次拟合" if target else "最高画质编码"
            finish_stage("size_decisions")
            try:
                if two_pass:
                    first_cmd = build_command(plan, None, encoder, pixel, chosen_device, bitrate, 1, f"stats-{attempt}")
                    log_command(progress, phase + ' · 分析', first_cmd)
                    _run_encode(first_cmd, plan.info.duration, lambda p, s: progress(p * .40, phase + " · 分析"), fit_cancel, plan.settings.resource_percent, work, phase + " · 分析", telemetry, expected_frames)
                if use_parallel:
                    from .parallel import encode_attempt
                    command = encode_attempt(plan, attempt_path, bitrate, work, configuration, fit_cancel, progress, attempt, telemetry)
                else:
                    command = build_command(plan, attempt_path, encoder, pixel, chosen_device, bitrate, 2 if two_pass else 0, f"stats-{attempt}")
                    log_command(progress, phase, command)
                    _run_encode(command, plan.info.duration,
                                lambda p, s: progress((.40 + p * .50) if two_pass else p * .90, phase + f" · {encoder}"),
                                fit_cancel, plan.settings.resource_percent, work, phase + f" · {encoder}", telemetry, expected_frames)
            except InsufficientSpace:
                if best is None:
                    raise
                warnings.append("剩余磁盘空间不足，开始交付此前低于目标的候选。")
                break
            except Cancelled:
                if best is None or cancel.is_set() or not getattr(cancel, "finish", threading.Event()).is_set():
                    raise
                progress(.90, "已停止后续拟合，开始校验此前低于目标的候选结果")
                break
            finally:
                finish_stage("encode_and_mux")
                if isinstance(cancel, TaskControl):
                    cancel.fitting = False
            from .matroska import preserve_container_hdr
            if dynamic:
                progress(.90, "按画面显示时间回填动态 HDR 消息…")
                dynamic.restore(plan.info, attempt_path)
            elif plan.video_codec == "hevc" and _hdr_params(plan.info) and (encoder not in SOFTWARE.values() or
                    configuration and any(d[0] not in SOFTWARE.values() for d in configuration["devices"])):
                from .hdr import restore_bitstream_hdr
                progress(.90, "保留 HEVC 码流 HDR 元数据与 Matroska 索引…")
                restore_bitstream_hdr(plan.info, attempt_path, lambda: _check_cancel(cancel))
            if preserve_container_hdr(plan.info.path, attempt_path):
                progress(.90, "已分别保留源封装 HDR 元数据与码流 HDR 元数据")
            finish_stage("hdr_metadata")
            size = attempt_path.stat().st_size
            records.append({"attempt": attempt + 1, "video_bitrate": bitrate, "bytes": size,
                            "within_target": target is None or size < target, "command": command})
            progress(.90, f"实测 {size:,} 字节" + (f" / 目标 {target:,} 字节" if target else ""))
            if not target:
                best, best_size = attempt_path, size
                break
            accept_size = size < target and (plan.settings.fit_strategy == "first_below" or size >= target * fit_fraction)
            check_audio_share = plan.audio_policy == "proportional" and bool(plan.info.audios)
            # A byte cap is measured by stat(). Read every packet here only if the
            # audio share or a subsequent bitrate calculation actually needs it.
            if check_audio_share or not accept_size:
                measured = probe(str(attempt_path), exact=True, cancel=cancel)
                video_payload = measured.packet_sizes.get(measured.video["index"], 0)
                overhead_and_other = size - video_payload
            if check_audio_share:
                measured, adjustments = audio_fit.refit(plan, attempt_path, measured, progress, cancel, telemetry)
                if adjustments:
                    records[-1]["before_audio_bytes"] = size
                    size = attempt_path.stat().st_size
                    records[-1].update(audio_adjustments=adjustments, bytes=size, within_target=size < target)
                    video_payload = measured.packet_sizes.get(measured.video["index"], 0)
                    overhead_and_other = size - video_payload
                    accept_size = size < target and (plan.settings.fit_strategy == "first_below" or size >= target * fit_fraction)
                    progress(.91, f"音频占比已达标 · 实测 {size:,} 字节，视频未重新编码")
            if size < target:
                low_bitrate = bitrate
                if size > best_size:
                    if best is not None:
                        best.unlink(missing_ok=True)
                    best, best_size = attempt_path, size
                    best_join = command.get("encoder_join_seconds") if use_parallel else None
                    best_actions = copy.deepcopy(plan.audio_actions)
                    if isinstance(cancel, TaskControl):
                        cancel.candidate = True
                    progress(.90, f"候选可用：{size / target:.2%} · 低于目标")
                else:
                    attempt_path.unlink(missing_ok=True)
                # Very easy content can undershoot despite high bitrate. Stop if plateau.
                if accept_size:
                    break
                if high_bitrate:
                    next_bitrate = (bitrate + high_bitrate) // 2
                elif video_payload > 0:
                    next_bitrate = int(bitrate * max(1.02, min(4.0, (target * fit_fraction - overhead_and_other) / video_payload)))
                else:
                    break
            else:
                high_bitrate = bitrate
                attempt_path.unlink(missing_ok=True)
                if low_bitrate is not None:
                    next_bitrate = (low_bitrate + bitrate) // 2
                elif video_payload > 0 and target > overhead_and_other:
                    if plan.info.duration >= MIN_SECONDS:
                        next_bitrate = measured_retry_bitrate(bitrate, target, overhead_and_other, video_payload)
                    else:
                        next_bitrate = int(bitrate * (target * .985 - overhead_and_other) / video_payload)
                else:
                    raise RuntimeError("保留的音轨／其他流与封装开销已超过目标，无法在当前规则内完成。请调整音频策略或增大目标。")
                if plan.info.duration < MIN_SECONDS:
                    next_bitrate = min(next_bitrate, int(bitrate * .96))
            if next_bitrate < 1000 or abs(next_bitrate - bitrate) < max(100, bitrate * .003):
                break
            if checkpoint:
                from .parallel import small_overshoot_repair
                improving = attempt == 0 or (configuration.get("repair") and size < records[-2]["bytes"])
                configuration["repair"] = (small_overshoot_repair(command, size, target, bitrate)
                                           if improving and attempt < attempts - 2 and plan.settings.fit_strategy == "first_below" else None)
                if configuration["repair"]:
                    count = len(configuration["repair"]["rates"])
                    progress(.90, f"成品略超上限，下轮调整 {count} 个分段的码率，复用其余已完成段。")
            bitrate = next_bitrate
        finish_stage("size_decisions")
        if best is None:
            raise RuntimeError(f"在 {attempts} 次拟合内未得到小于目标的有效文件，未发布超限结果。请增大目标或调整音频策略。")
        if isinstance(cancel, TaskControl):
            cancel.candidate = False
        if best_actions is not None:
            plan.audio_actions = best_actions
        from .validation import validation_mode, verify_packets, verify_samples
        check_mode = validation_mode(plan)
        progress(.92, "正在校验媒体属性…" + ("长视频采用省时校验：完整数据包时间轴、保留轨道与解码抽检。" if check_mode == "fast" else "采用完整逐帧校验。"))
        output_info = probe(str(best), exact=False, cancel=cancel)
        if dynamic:
            progress(.92, "逐包回读核对动态 HDR 消息…")
            dynamic.verify(best)
        failures = verify_properties(plan, output_info, check_encode_origin=True)
        if failures and plan.settings.strict:
            raise RuntimeError("默认保留规则校验未通过，未发布输出：\n" + "\n".join(failures))
        warnings.extend(failures)
        mapped = _mapped_streams(plan)
        mapping = {src["index"]: dst["index"] for src, dst in zip(mapped, _media_streams(output_info))}
        copy_indexes = [s["index"] for s in mapped if s["index"] in plan.copy_indexes]
        copy_indexes += [a["index"] for a in plan.audio_actions if a["codec"] == "copy"]
        if any(i not in mapping for i in copy_indexes):
            raise RuntimeError("成品缺失应保留的轨道，无法校验。")
        lossless_audio = audio_fit.verify_samples(plan, best, mapping, cancel, progress)
        frames, packets, windows = None, None, []
        lossless_verified = None
        finish_stage("media_properties")
        if check_mode == "fast":
            if plan.settings.frame_rate:
                raise ValueError("更改帧率时请使用自动或完整校验。")
            packets = verify_packets(plan, output_info, copy_indexes, mapping, cancel, progress, telemetry)
            finish_stage("timeline_and_copied_streams")
            windows = verify_samples(plan, output_info, chosen_device, cancel, progress, telemetry)
            if best_join is not None:
                from .validation import verify_encoder_join
                progress(.98, "核对 NVENC 与 QSV 交界处的解码帧和时间戳…")
                windows.append(verify_encoder_join(output_info, best_join, cancel, plan.settings.resource_percent))
            finish_stage("decode_samples")
            warnings.append("省时校验检查全片数据包时间轴与保留轨道，仅对指定位置解码抽检；未逐帧验证全片解码或无损像素。")
        else:
            frames = _verify_frames(plan, output_info, cancel, progress, telemetry)
            finish_stage("frame_timestamps")
            if plan.settings.mode == "quality" and plan.settings.quality == 0:
                progress(.97, "验证无损编码前后的逐帧像素数据…")
                lossless_verified = _verify_lossless(plan, output_info, cancel, telemetry)
                finish_stage("lossless_pixels")
            decode = [_tool("ffmpeg"), "-hide_banner", "-nostdin", "-v", "error", "-xerror", "-err_detect", "explode",
                      "-noautorotate", "-i", str(best), "-map", "0:v?", "-map", "0:a?", "-progress", "pipe:1", "-nostats", "-f", "null", os.devnull]
            _run_encode(decode, output_info.duration, lambda *args: None, cancel, plan.settings.resource_percent,
                        None, "校验 · 完整解码", telemetry)
            finish_stage("full_decode")
        if copy_indexes and check_mode == "full":
            progress(.98, "验证保留音轨、字幕和其他流的数据一致性…")
            # Attachments are verified by extradata below.
            packet_indexes = [s['index'] for s in plan.info.streams
                              if s['index'] in copy_indexes and s.get('codec_type') != 'attachment']
            verify_copied(plan, output_info, packet_indexes, mapping, cancel)
        attachments = [s["index"] for s in plan.info.streams if s.get("codec_type") == "attachment"]
        if attachments:
            source_extras = _attachment_hashes(plan.info, cancel, plan.settings.resource_percent)
            output_extras = _attachment_hashes(output_info, cancel, plan.settings.resource_percent)
            for index in attachments:
                if source_extras.get(index) != output_extras.get(mapping[index]):
                    raise RuntimeError("附件二进制数据校验失败，未发布输出。")
        _check_cancel(cancel)
        current_stat = source.stat()
        if (source_stat.st_size, source_stat.st_mtime_ns) != (current_stat.st_size, current_stat.st_mtime_ns):
            raise RuntimeError("原文件在处理期间发生改变，请重新分析。")
        if target and best.stat().st_size >= target:
            raise RuntimeError("最终大小检查失败，未发布输出。")
        report = {"version": 1, "source": str(source), "output": str(output), "bytes": best_size,
                  "target_bytes": target, "fill_ratio": best_size / target if target else None,
                  "encoder": " + ".join(d[0] for d in configuration["devices"]) if configuration and configuration["segments"] else encoder, "device": chosen_device, "frames_verified": frames,
                  "parallel_devices": [d[2] for d in configuration["devices"]] if configuration else [],
                  "parallel_speed_estimates": configuration.get("speed_estimates", []) if configuration else [],
                  "decode_pipeline": chosen_device.get("decode_pipeline", "cpu"),
                  "validation_mode": check_mode, "packets_verified": packets, "decode_samples": windows,
                  "strict": plan.settings.strict, "audio": plan.audio_actions,
                  "audio_pipeline": [{"index": a["index"], "codec": a["codec"],
                                      "decode": "none" if a["codec"] in ("copy", "drop") else "cpu",
                                      "encode": "none" if a["codec"] in ("copy", "drop") else "cpu"}
                                     for a in plan.audio_actions],
                  "checks": {"size": True, "decode": True, "full_decode": check_mode == "full", "timestamps": True, "properties": not failures,
                             "copied_audio_packets": True, "lossless_audio_tracks": lossless_audio, "dynamic_hdr_packets": dynamic.count if dynamic else 0, "lossless_pixels": lossless_verified}, "attempts": records, "notes": warnings,
                  "settings": dataclasses.asdict(plan.settings)}
        report["first_pass_calibration"] = calibration
        if checkpoint:
            report["recovered_warnings"] = failures
        report['log_path'] = getattr(progress, 'log_path', None)
        if getattr(cancel, "watch_item", None):
            report["watch_item"] = cancel.watch_item
        report_path = output.with_name(output.name + ".report.json")
        if report_path.exists():
            raise RuntimeError("校验报告文件已存在，请选择新的输出名称。")
        # Exclusive creation prevents races and never replaces an existing user file.
        finish_stage("final_checks")
        created_output = created_report = False
        try:
            def record_timings():
                report["timings"] = {"source_probe_seconds": plan.info.raw.get("probe_wall_seconds"),
                                     "job_to_publication_seconds": stage_started - job_started,
                                     "stage_wall_seconds": dict(stages)}
            if checkpoint:
                record_timings()
                checkpoint.stage_publication(best, report)
            publication = publish_verified(best, output, cancel)
            created_output = True
            report['publication'] = publication
            finish_stage("publish_media")
            record_timings()
            if checkpoint:
                checkpoint.publish_report(report)
            else:
                fp = report_path.open("x", encoding="utf-8")
                created_report = True
                with fp:
                    json.dump(report, fp, ensure_ascii=False, indent=2)
        except BaseException:
            if created_output and output.exists():
                output.unlink()
            if created_report and report_path.exists():
                report_path.unlink()
            raise
        if checkpoint:
            checkpoint.complete()
        progress(1, f"完成：{best_size:,} 字节" + (f" · 目标使用率 {best_size / target:.2%}" if target else ""))
        return {"path": str(output), "size": best_size, "target_bytes": target, "report_path": str(report_path),
                "warnings": failures, "checks": report["checks"], "validation_mode": check_mode,
                "frames_verified": frames, "packets_verified": packets}


def publish_verified(candidate, output, cancel=None):
    """Publish on the same volume without a full copy or replacing user files."""
    _check_cancel(cancel)
    if hasattr(cancel, "check_source"):
        cancel.check_source()
    try:
        os.link(candidate, output)
        return 'hardlink'
    except FileExistsError:
        raise
    except OSError:
        if os.name == 'nt':
            # Windows rename is atomic and refuses an existing destination.
            try:
                os.rename(candidate, output)
                return 'rename'
            except FileExistsError:
                raise
            except OSError:
                pass
    if shutil.disk_usage(output.parent).free < candidate.stat().st_size + 1024**2:
        raise RuntimeError('文件系统不支持直接交付，且剩余空间不足以复制已校验的成品。')
    from .checkpoint import publish_exclusive_file
    # Keep a partial copy private even if the machine restarts during the copy.
    # The candidate already lives on the output volume inside the job workspace.
    temporary = tempfile.NamedTemporaryFile(prefix=".delivery-", dir=candidate.parent, delete=False)
    temporary_path = Path(temporary.name)
    try:
        with temporary as dest, candidate.open('rb') as src:
            while chunk := src.read(8 * 1024 * 1024):
                _check_cancel(cancel)
                dest.write(chunk)
            dest.flush()
            os.fsync(dest.fileno())
        _check_cancel(cancel)
        if hasattr(cancel, "check_source"):
            cancel.check_source()
        publish_exclusive_file(temporary_path, output)
        return 'copy'
    finally:
        temporary_path.unlink(missing_ok=True)
