"""Bounded packet verification and explicitly scoped decode sampling."""
import hashlib
import heapq
import itertools
import math
import os
from pathlib import Path
import tempfile
import time

from .pipeline import decode_options


def validation_mode(plan):
    mode = plan.settings.validation_mode
    if mode not in ("auto", "full", "fast"):
        raise ValueError("未知校验模式")
    if mode != "auto":
        return mode
    lossless = plan.settings.mode == "quality" and plan.settings.quality == 0
    return "fast" if plan.info.duration >= 600 and not lossless and not plan.settings.frame_rate else "full"


def _packets(info, retained, hashes, cancel, percent, hash_payload=True, clock_data=None, out=False, verified_dynamic=False):
    from .media import unsupported_side_data
    from . import engine as e
    command = [e._tool("ffprobe"), "-v", "error", "-show_packets",
               "-show_entries", "packet=stream_index,pts_time,duration_time,data_hash:packet_side_data=side_data_type",
               "-of", "compact=p=0:nk=0", info.path]
    if hash_payload:
        command[1:1] = ['-show_data_hash', 'sha256']
    heap, previous = [], None
    def ordered():
        nonlocal previous
        value = heapq.heappop(heap)
        if previous is not None and value < previous:
            raise RuntimeError("数据包重排超出省时校验范围，请在高级菜单选择完整校验。")
        previous = value
        return value
    video_index = info.video["index"]
    for line in e._lines(command, cancel, percent):
        metadata = line.lower()
        if unsupported_side_data(metadata, verified_dynamic):
            raise RuntimeError("发现未支持的动态 HDR／立体元数据，未发布输出。")
        fields = dict(p.split("=", 1) for p in line.split("|") if "=" in p)
        if "stream_index" not in fields:
            continue
        index = int(fields["stream_index"])
        if index in retained:
            if clock_data:
                clock_data.add(out,index,fields.get("pts_time"),fields.get("duration_time"))
            if "data_hash" not in fields:
                raise RuntimeError("保留轨道缺少数据包哈希，未发布输出。")
            if index not in hashes:
                hashes[index] = hashlib.sha256()
            hashes[index].update(fields["data_hash"].encode())
        if index == video_index:
            try:
                stamp = float(fields["pts_time"])
                if not math.isfinite(stamp):
                    raise ValueError()
            except (KeyError, ValueError):
                raise RuntimeError("视频数据包缺少有效时间戳，请选择完整校验。")
            heapq.heappush(heap, stamp)
            if len(heap) > 256:
                yield ordered()
    while heap:
        yield ordered()


def _copied_hashes(info, indices, cancel, percent, clock_data, out):
    """Hash only retained packet payloads; never hash the re-encoded video."""
    from . import engine as e
    attachments = {s['index'] for s in info.streams if s.get('codec_type') == 'attachment'}
    indices = [i for i in indices if i not in attachments]
    if not indices:
        return {}
    command = [e._tool('ffmpeg'), '-hide_banner', '-nostdin', '-v', 'error', '-noautorotate', '-copyts', '-i', info.path]
    for index in indices:
        command += ['-map', f'0:{index}']
    command += ['-c', 'copy', '-f', 'framehash', '-hash', 'sha256', '-']
    result, bases = {}, {}
    from fractions import Fraction
    for line in e._lines(command, cancel, percent):
        if line.startswith('#tb '):
            key, tb = line[4:].split(':', 1)
            bases[int(key)] = float(Fraction(tb.strip()))
        if line.startswith('#') or not line.strip():
            continue
        fields = line.split(',')
        if len(fields) < 6:
            raise RuntimeError('保留轨道哈希输出无法解析，未发布成品。')
        stream = int(fields[0])
        digest = fields[5].strip()
        if not 0 <= stream < len(indices) or len(digest) != 64 or any(c not in '0123456789abcdef' for c in digest):
            raise RuntimeError('保留轨道数据包缺少有效哈希。')
        index = indices[stream]
        scale = bases.get(stream, 1.)
        clock_data.add(out, index, int(fields[2])*scale, int(fields[3])*scale)
        if index not in result:
            result[index] = hashlib.sha256()
        result[index].update(('SHA256:' + digest).encode())
    return result


def verify_packets(plan, output_info, copy_indexes, mapping, cancel, progress, telemetry=None):
    from . import engine as e
    from .trackclock import TrackClock
    with TrackClock(plan.info, output_info, mapping, copy_indexes) as clocks:
        count = _verify_packets(plan, output_info, copy_indexes, mapping, cancel, progress, telemetry, clocks)
        clocks.verify(cancel)
        return count


def _verify_packets(plan, output_info, copy_indexes, mapping, cancel, progress, telemetry, clocks):
    from . import engine as e
    original_hashes, output_hashes = {}, {}
    percent = plan.settings.resource_percent
    index = plan.info.packet_index
    cached = index.get('timestamps') if not index.get('error') else None
    reuse = cached is not None and len(cached) == plan.info.packet_counts.get(plan.info.video['index'])
    source = iter(cached) if reuse else _packets(plan.info, set(copy_indexes), original_hashes, cancel, percent, clock_data=clocks, verified_dynamic=getattr(plan, "dynamic_hdr", False))
    output = _packets(output_info, set() if reuse else {mapping[i] for i in copy_indexes}, output_hashes,
                      cancel, percent, hash_payload=not reuse, clock_data=clocks, out=True, verified_dynamic=getattr(plan, "dynamic_hdr", False))
    if reuse:
        progress(.93, '省时校验：复用源数据包时间轴，仅对原样保留轨道计算哈希。')
    tolerance = max(.0021, float(e._fraction(plan.info.video.get("time_base")) or 0),
                    float(e._fraction(output_info.video.get("time_base")) or 0))
    total = plan.info.packet_counts.get(plan.info.video["index"], 0)
    clock = getattr(cancel, "active_clock", time.monotonic)
    began, last, count = clock(), clock(), 0
    first_a = first_b = None
    def update(finished=False):
        elapsed = max(.001, clock() - began)
        fraction = 1. if finished else min(.999, count / total) if total else 0
        progress(.93 + .035 * fraction, f"省时校验 · 完整数据包时间轴：{count:,}" + (f" / {total:,}" if total else ""))
        if telemetry:
            eta = 0 if finished else math.ceil(elapsed * (1 - fraction) / fraction) if elapsed >= 3 and fraction > .001 else None
            telemetry({"phase": "校验 · 数据包时间轴与保留轨道", "frame": count, "unit": "包", "fps": count / elapsed,
                       "eta_seconds": eta, "elapsed_seconds": elapsed, "fraction": fraction, "finished": finished})
    try:
        for a, b in itertools.zip_longest(source, output):
            e._check_cancel(cancel)
            if a is None or b is None:
                raise RuntimeError("校验失败：编码前后视频数据包数量不同，未发布输出。")
            if first_a is None:
                first_a, first_b = a, b
            if abs((a - first_a) - (b - first_b)) > tolerance:
                raise RuntimeError(f"校验失败：第 {count + 1} 个视频数据包时间戳改变，未发布输出。")
            count += 1
            if clock() - last >= 1:
                update()
                last = clock()
    finally:
        if hasattr(source, 'close'):
            source.close()
        output.close()
    if not count:
        raise RuntimeError("校验失败：没有视频数据包，未发布输出。")
    if reuse and copy_indexes:
        progress(.963, '校验原样保留轨道：只计算音轨、字幕和其他保留流的包哈希，不计算主视频哈希。')
        targets = [mapping[i] for i in copy_indexes]
        payload = sum(plan.info.packet_sizes.get(i, 0) for i in copy_indexes)
        if payload >= 64 * 1024**2 and getattr(cancel, "percent", percent) == 100:
            # The two readers have independent stream IDs and clock files.
            # Wait for both before verifying or closing the clock spool.
            from concurrent.futures import ThreadPoolExecutor
            with ThreadPoolExecutor(max_workers=1, thread_name_prefix="source-hash") as pool:
                source_task = pool.submit(_copied_hashes, plan.info, copy_indexes, cancel, percent, clocks, False)
                output_hashes = _copied_hashes(output_info, targets, cancel, percent, clocks, True)
                original_hashes = source_task.result()
        else:
            original_hashes = _copied_hashes(plan.info, copy_indexes, cancel, percent, clocks, False)
            output_hashes = _copied_hashes(output_info, targets, cancel, percent, clocks, True)
    for index in copy_indexes:
        a, b = original_hashes.get(index), output_hashes.get(mapping[index])
        if (a.hexdigest() if a else None) != (b.hexdigest() if b else None):
            raise RuntimeError(f"校验失败：要求原样保留的流 {index} 数据发生变化，未发布输出。")
    update(True)
    return count


def verify_encoder_join(info, join, cancel, percent):
    """Match decoded frames to packets across the single NVENC -> QSV handoff."""
    from . import engine as e
    origin = float(info.video.get("start_time") or 0)
    boundary = origin + join
    start, stop = max(origin, boundary - .5), boundary + .5
    command = [e._tool("ffprobe"), "-v", "error", "-threads", "4", "-err_detect", "explode",
               "-select_streams", str(info.video["index"]), "-read_intervals", f"{start:.9f}%{stop:.9f}",
               "-show_packets", "-show_frames", "-show_entries",
               "packet=pts_time:frame=pts_time:frame_side_data=:packet_side_data=",
               "-of", "compact=p=1:nk=0", info.path]
    packets, frames = [], []
    for line in e._lines(command, cancel, percent):
        kind, _, value = line.partition("|pts_time=")
        if kind not in ("packet", "frame"):
            continue
        try:
            stamp = float(value.split("|", 1)[0])
            if not math.isfinite(stamp):
                raise ValueError
        except ValueError:
            raise RuntimeError("双卡交界处缺少有效的显示时间戳。") from None
        if start <= stamp < stop:
            (packets if kind == "packet" else frames).append(stamp)
    if (not frames or frames[0] >= boundary or frames[-1] < boundary
            or frames != sorted(packets) or len(set(frames)) != len(frames)):
        raise RuntimeError("双卡交界处解码帧与视频包不一致，未发布输出。请尝试单卡编码。")
    return {"start_seconds": start, "duration_seconds": stop - start, "decoder": "cpu",
            "encoder_join_seconds": join, "frames_decoded": len(frames)}


def _cuda_sample_pair(path, device, starts, length, cancel, percent, phase, telemetry):
    from . import engine as e

    # -progress reports only the first output's frame count. Use each
    # output's own frame stats so an empty second window cannot pass.
    with tempfile.TemporaryDirectory(prefix="frameshrink-samples-") as temp:
        command = [e._tool("ffmpeg"), "-hide_banner", "-nostdin", "-v", "error", "-xerror",
                   "-init_hw_device", f"cuda=frameshrink_sample:{device['index']}", "-progress", "pipe:1", "-nostats"]
        outputs, counters = [], []
        for i, start in enumerate(starts):
            counter = Path(temp) / f"frames-{i}.txt"
            counters.append(counter)
            command += ["-err_detect", "explode", "-threads", "1", "-hwaccel", "cuda",
                        "-hwaccel_device", "frameshrink_sample", "-hwaccel_output_format", "cuda",
                        "-ss", str(start), "-noautorotate", "-i", path]
            outputs += ["-t", str(length), "-map", f"{i}:v?", "-map", f"{i}:a?",
                        "-stats_enc_post:v:0", str(counter), "-stats_enc_post_fmt:v:0", "{n}",
                        "-f", "null", os.devnull]
        e._run_encode(command + outputs, length, lambda *args: None, cancel, percent, None, phase, telemetry)
        counts = []
        for counter in counters:
            with counter.open("rb") as fp:
                count = 0
                for count, row in enumerate(fp, 1):
                    if row.strip() != str(count - 1).encode():
                        raise RuntimeError("解码抽检的逐窗口帧计数无效")
            if not count:
                raise RuntimeError("解码抽检没有解码到视频帧")
            counts.append(count)
        return counts


def verify_samples(plan, output_info, device, cancel, progress, telemetry=None):
    from . import engine as e
    from .hardware import device_options
    length = min(3., output_info.duration)
    end = max(0., output_info.duration - length)
    # Six 3-second windows cover the entire timeline when the movie lasts at
    # most 18s. Decode their union once, including the tail of very short clips.
    if output_info.duration <= 18.:
        starts, length = [0.], output_info.duration
    else:
        starts = [round(end * i / 5, 6) for i in range(6)]
    windows = []
    pair = (len(starts) > 1 and (device or {}).get("decode_pipeline") == "cuda"
            and sum(s.get("codec_type") == "video" for s in output_info.streams) == 1)
    def decode_window(command, phase):
        decoded = 0
        def metrics(data):
            nonlocal decoded
            decoded = max(decoded, data.get('frame', 0))
            if telemetry:
                telemetry(data)
        e._run_encode(command, length, lambda *args: None, cancel, plan.settings.resource_percent, None, phase, metrics)
        if decoded < 1:
            raise RuntimeError('解码抽检没有解码到视频帧，未发布输出。')
        return decoded
    for i, start in enumerate(starts):
        if i < len(windows):
            continue
        e._check_cancel(cancel)
        if pair and i + 1 < len(starts) and getattr(cancel, "percent", plan.settings.resource_percent) == 100:
            phase = f"校验 · 解码抽检 {i + 1}–{i + 2}/{len(starts)}"
            progress(.965 + .014 * i / len(starts), phase)
            try:
                counts = _cuda_sample_pair(output_info.path, device, starts[i:i + 2], length, cancel,
                                           plan.settings.resource_percent, phase, telemetry)
                windows.extend({"start_seconds": stamp, "duration_seconds": length, "decoder": "cuda",
                                "frames_decoded": count} for stamp, count in zip(starts[i:i + 2], counts))
                continue
            except e.Cancelled:
                raise
            except (OSError, RuntimeError):
                # Retry *both* windows individually, including the established
                # per-window CPU fallback, on OOM, older FFmpeg or decode errors.
                pair = False
                progress(.965 + .014 * i / len(starts), "双窗口抽检未通过，从本窗口起逐一检查。")
        progress(.965 + .014 * i / len(starts), f"省时校验 · 解码抽检 {i + 1}/{len(starts)} · {start:.1f} 秒处")
        args = device_options(device).get("input_args", []) if device and device.get("kind") != "cpu" else []
        base = [e._tool("ffmpeg"), "-hide_banner", "-nostdin", "-v", "error", "-xerror", "-err_detect", "explode"]
        tail = ["-ss", str(start), "-noautorotate", "-i", output_info.path, "-t", str(length),
                    "-map", "0:v?", "-map", "0:a?", "-progress", "pipe:1", "-nostats", "-f", "null", os.devnull]
        command = base + args + decode_options(device or {}) + tail
        decoder = (device or {}).get("decode_pipeline", "cpu")
        try:
            frames = decode_window(command, f"校验 · 解码抽检 {i + 1}/{len(starts)}")
        except e.Cancelled:
            raise
        except RuntimeError:
            if decoder == "cpu":
                raise
            progress(.965 + .014 * i / len(starts), "抽检的硬件解码路径失败，改用 CPU 检查该窗口；仍不通过则拒绝交付。")
            frames = decode_window(base + tail, f"校验 · CPU 解码抽检 {i + 1}/{len(starts)}")
            decoder = "cpu"
        windows.append({"start_seconds": start, "duration_seconds": length, "decoder": decoder, "frames_decoded": frames})
    return windows
