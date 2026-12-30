"""Frame-exact independent segments with original audio remuxed once.

Each segment uses its own encoder and includes sequence headers. Final output
still passes the engine's frame, pixel, decode, media and size checks. Decoder
work may be duplicated, so speedup is content/device dependent.
"""
from concurrent.futures import ThreadPoolExecutor, as_completed
from bisect import bisect_left, bisect_right
from collections import deque
from pathlib import Path
import os
import threading
import time
import shutil
from .pipeline import select_pipeline


def prepare_single(plan, selected, progress):
    """Partition using the already analysed source and exactly the selected device."""
    index = plan.info.packet_index
    if plan.settings.frame_rate:
        raise ValueError("断点续作需要保留原帧率，请恢复源帧率或关闭断点续作。")
    if (not index or index.get("error") or not index.get("frames")
            or plan.info.video.get("codec_name") not in ("h264", "hevc", "av1")):
        raise RuntimeError("当前素材缺少可靠的可续作帧索引，请关闭断点续作以连续编码。")
    segments = partition(index, 1, plan.settings.parallel_chunk_seconds, plan.settings.scene_budget and bool(plan.target_bytes))
    if not segments:
        raise RuntimeError("找不到可独立编码的时间范围，请关闭断点续作以连续编码。")
    note = f"断点续作使用 {selected[0]} · {len(segments)} 段，完成各段后写入恢复记录。"
    progress(0., note)
    return {"devices": [selected], "speed_estimates": [1.], "segments": segments,
            "frames": index["frames"], "first_time": index["first_time"], "note": note}


def prepare(plan, cancel, progress):
    from . import engine as e
    devices = []
    speeds = []
    requested = set(plan.settings.selected_devices)
    candidates = []
    for device in e.capabilities().get("devices", []):
        if not requested and device.get("kind") == "cpu":
            continue
        if not device.get("usable") or (requested and f"{device['kind']}:{device['index']}" not in requested):
            continue
        encoder = e.SOFTWARE[plan.video_codec] if device["kind"] == "cpu" else f"{plan.video_codec}_{device['kind']}"
        if encoder not in device.get("encoders", []):
            continue
        if plan.settings.mode == "quality" and plan.settings.quality == 0 and (device["kind"] in ("qsv", "amf", "videotoolbox") or (plan.video_codec == "av1" and device["kind"] != "cpu")):
            continue
        candidates.append((device, encoder))

    def check(candidate):
        device, encoder = candidate
        e._check_cancel(cancel)
        try:
            resolved, pixel, chosen = e.choose_encoder(plan, device)
            chosen = select_pipeline(plan, resolved, chosen)
            progress(0, f"并行设备预检：{resolved} · {chosen['decode_reason']}")
            metrics = e.preflight_pipeline(plan, resolved, pixel, chosen, cancel, progress, sample_frames=128)
            last_metric = metrics[-1] if metrics else {}
            speed = max(1., last_metric.get("frame", 1) / max(.01, last_metric.get("elapsed_seconds", 1)))
            return (resolved, pixel, chosen), speed
        except e.Cancelled:
            raise
        except RuntimeError as exc:
            progress(0, f'并行排除设备 {device.get("name", encoder)}：{str(exc)[-1500:]}')
            return None

    # Probe independent pipelines under the same concurrency cap as encoding.
    # map preserves device order even when a slower probe finishes last.
    concurrency = max(1, min(plan.settings.workers, len(candidates)))
    with ThreadPoolExecutor(max_workers=concurrency, thread_name_prefix="video-probe") as pool:
        for result in pool.map(check, candidates):
            if result is not None:
                selected, speed = result
                devices.append(selected)
                speeds.append(speed)
    if not devices:
        raise RuntimeError("选择的设备无法共同保留当前视频格式。请使用自动或 CPU。")
    workers = min(max(1, plan.settings.workers), len(devices))
    if len(devices) > workers:
        priority = sorted(range(len(devices)), key=speeds.__getitem__, reverse=True)[:workers]
        devices, speeds = [devices[i] for i in priority], [speeds[i] for i in priority]
    if len(devices) < 2:
        return {"devices": devices, "segments": [], "note": "只有一个兼容执行设备或并行数为 1，使用完整视频编码。"}
    index = plan.info.packet_index
    if (not index or index.get('error') or not index.get('frames') or
            plan.info.video.get('codec_name') not in ('h264', 'hevc', 'av1')):
        note = '没有可靠的单帧数据包索引，使用单设备编码；不会为并行再解码扫描整片。'
        progress(0, note)
        fastest = max(range(len(devices)), key=lambda i: speeds[i])
        return {'devices': [devices[fastest]], 'segments': [], 'note': note}
    segments = partition(index, len(devices), plan.settings.parallel_chunk_seconds, plan.settings.scene_budget and bool(plan.target_bytes))
    if len(segments) < 2:
        note = '没有合适的分段边界，使用单设备编码；避免长 GOP 重复解码。'
        progress(0, note)
        fastest = max(range(len(devices)), key=lambda i: speeds[i])
        return {'devices': [devices[fastest]], 'segments': [], 'note': note}
    pipeline_notes = [device["decode_reason"] for _, _, device in devices]
    progress(0, f'并行索引已就绪：复用初次分析，{len(segments)} 段；显卡从两端领取，完成后继续领取。')
    return {"devices": devices, "segments": segments, "first_time": index['first_time'], "frames": index['frames'],
            "speed_estimates": speeds,
            "note": "复用数据包索引，按关键帧分段；设备完成后动态领取下一段，快卡处理更多。按所选模式校验。" + "；".join(pipeline_notes)}


def partition(index, workers, chunk_seconds, scenes=False):
    """Prefer random-access boundaries; short clips may trim a shared GOP."""
    first, end, count = index['first_time'], index['end_time'], index['frames']
    span = end - first
    if span <= 0 or count < 2:
        return []
    keys = index['keyframes']
    key_times = [k[1] for k in keys]
    stamps = index.get('timestamps')
    quantum = max(span / 10_000, min(chunk_seconds, span / (workers * 2)))
    histogram = index.get("video_bytes_per_second") if scenes else None
    def change(i):
        t = round(key_times[i])
        before = histogram.get(t - 1, 0) + histogram.get(t - 2, 0)
        after = histogram.get(t, 0) + histogram.get(t + 1, 0)
        return abs(after - before) / max(before + after, 1)

    boundaries = [(0, first)]
    target = first + quantum
    while target < end:
        k = bisect_left(key_times, target)
        if histogram:
            window = min(6., quantum * .2)
            lo = bisect_left(key_times, target - window)
            hi = bisect_right(key_times, min(target + window, end - quantum * .25))
            if lo < hi:
                strongest = max(range(lo, hi), key=change)
                if change(strongest) > .25:
                    k = strongest
        if k < len(keys):
            cut = keys[k]
        elif stamps is not None and span <= 120:
            pos = bisect_left(stamps, target)
            cut = (pos, stamps[pos]) if pos < count else (count, end)
        else:
            break
        if 0 < cut[0] < count and cut[1] > boundaries[-1][1]:
            boundaries.append(cut)
        target = max(target + quantum, cut[1] + quantum)
    boundaries.append((count, end))
    segments = []
    for (start, stamp), (stop, stop_time) in zip(boundaries, boundaries[1:]):
        previous_key = max(0, bisect_right(key_times, stamp) - 1)
        seek_frame, seek_time = keys[previous_key] if keys else (0, first)
        segments.append({'start': start, 'end': stop, 'time': stamp, 'duration': stop_time - stamp,
                         'seek_frame': seek_frame, 'seek_time': seek_time})
    return segments


def small_overshoot_repair(command, measured, target, previous_bitrate):
    """Spend a small correction on the most expensive segments, limiting local quality changes."""
    sizes = command["segment_bytes"]
    if len(sizes) < 3 or measured < target or measured > target * 1.02:
        return None
    # VBR encoders may realise only part of a requested rate change.
    savings = (measured - target) * 2 + max(1, target // 400)
    segments = command["segments"]
    ordered = sorted(sizes, key=lambda i: sizes[i] / max(.001, segments[i]["duration"]), reverse=True)
    chosen = []
    weight = 0
    for index in ordered:
        chosen.append(index)
        weight += sizes[index]
        if weight * .12 >= savings:
            break
    if len(chosen) > len(sizes) // 2 or weight * .12 < savings:
        return None
    rates = {i: max(1000, int(command["segment_bitrates"][i] * (1 - savings / weight))) for i in chosen}
    return {"previous_bitrate": previous_bitrate, "rates": rates, "origins": command.get("segment_origins", {})}


def scene_weights(segments, histogram):
    """Use coded density as a proxy. Integrate fractional boundaries and conserve the budget."""
    import math
    if not histogram or len(segments) < 2:
        return [1.] * len(segments)
    rates = []
    for seg in segments:
        start, end = seg["time"], seg["time"] + seg["duration"]
        if end <= start or end - start > 604800:
            return [1.] * len(segments)
        size = sum(histogram.get(i, 0) * (min(i + 1., end) - max(float(i), start))
                   for i in range(math.floor(start), math.ceil(end)))
        rates.append((size / (end - start)) ** .35)
    if not all(rates):
        return [1.] * len(segments)
    low, high = 0., 2. / min(rates)
    for _ in range(48):
        scale = (low + high) / 2
        weights = [max(.72, min(1.35, scale * r)) for r in rates]
        if sum((w - 1.) * s["duration"] for w, s in zip(weights, segments)) > 0:
            high = scale
        else:
            low = scale
    return weights


def yield_tail(frames, speed, running):
    """Only leave the last chunk for a faster device if it is still working."""
    return speed > 0 and any(other > 0 and (remaining + frames) / other < .85 * frames / speed
                             for remaining, other in running)


def _nvenc_prefix(plan, configuration):
    """Only use reordered pictures in one uninterrupted NVENC prefix.

    Matroska uses the first segment's codec parameters. Reversing this
    order can cause the muxer to rewrite PTS at a QSV -> NVENC transition.
    Checkpoints and local repairs may preassign noncontiguous segments.
    """
    devices = configuration["devices"]
    return (plan.video_codec == "hevc" and plan.output_suffix == ".mkv"
            and plan.settings.mode == "size" and plan.settings.strict
            and not plan.dynamic_hdr and not plan.settings.resume_segments
            and not configuration.get("checkpoint") and not configuration.get("repair")
            and len(devices) == 2 and {d[0] for d in devices} == {"hevc_nvenc", "hevc_qsv"}
            and all(d[2].get("decode_pipeline") == ("cuda" if d[0] == "hevc_nvenc" else "qsv")
                    for d in devices)
            and all(s["start"] == s["seek_frame"] for s in configuration["segments"]))


def encode_attempt(plan, destination, bitrate, work, configuration, cancel, progress, attempt, telemetry=None):
    from . import engine as e
    directory = Path(work)
    segments = configuration["segments"]
    nvenc_prefix = _nvenc_prefix(plan, configuration)
    checkpoint = configuration.get("checkpoint")
    bucket = checkpoint.rate_directory(bitrate) if checkpoint else None
    done = {}
    counts = {}
    lock = threading.RLock()
    assignments = {}
    observed = {}
    allocated_rates, active, completed_bytes = {}, {}, {}
    weights = (scene_weights(segments, plan.info.packet_index.get("video_bytes_per_second"))
               if plan.target_bytes and plan.settings.scene_budget else [1.] * len(segments))
    if len(set(weights)) > 1:
        progress(0., f"按源视频各段码率估计复杂度，分配系数 {min(weights):.2f}–{max(weights):.2f}")
    video_budget = bitrate * sum(s['duration'] for s in segments) / 8
    local_cancel = threading.Event()
    paths = [None] * len(segments)
    origins = {}
    reused = []
    device_ids = {d["kind"] + ":" + str(d.get("index", 0)) for _, _, d in configuration["devices"]}
    repair = configuration.get("repair")
    if checkpoint:
        progress(0., "核对本轮断点分段的大小与 SHA-256 指纹…")
        for i, segment in enumerate(segments):
            e._check_cancel(cancel)
            frames = segment["end"] - segment["start"]
            if repair and i not in repair["rates"]:
                origin = repair["origins"].get(i, repair["previous_bitrate"])
                previous = checkpoint.rate_directory(origin)
                stored = checkpoint.lookup(previous, i, frames, device_ids)
            else:
                origin = bitrate
                stored = checkpoint.lookup(bucket, i, frames, device_ids)
                if stored and repair and stored[1]["rate"] != repair["rates"][i]:
                    stored = None
            if stored:
                origins[i] = origin
                paths[i], record = stored
                allocated_rates[i] = record["rate"]
                completed_bytes[i] = record["bytes"]
                assignments[i] = record["device"]
                done[i] = 1.
                counts[i] = {"frame": frames, "fps": 0., "finished": True}
                reused.append(i)
        progress(0., f"断点续作：复用 {len(reused)}/{len(segments)} 个已校验分段。")
    pending = deque(i for i, path in enumerate(paths) if path is None)
    if checkpoint:
        estimate = plan.target_bytes or max(plan.info.size, plan.estimated_bytes)
        missing_fraction = sum(segments[i]["duration"] for i in pending) / sum(s["duration"] for s in segments)
        hdr_copy = plan.output_suffix == ".mkv" and plan.video_codec == "hevc" and bool(e._hdr_params(plan.info))
        required = max(16 * 1024**2, int(estimate * (1.05 + missing_fraction + int(hdr_copy))))
        if shutil.disk_usage(directory).free < required:
            raise e.InsufficientSpace(f"输出盘空间不足，写入剩余分段、合并和校验预计还需 {required:,} 字节。")
    resumed_frames = sum(data["frame"] for data in counts.values())
    estimator = e.ProgressEstimator(configuration["frames"] - resumed_frames, clock=getattr(cancel, "active_clock", None))

    def update_metrics():
        if not telemetry:
            return
        frames = sum(item["frame"] for item in counts.values())
        complete = len(counts) == len(segments) and all(item["finished"] for item in counts.values())
        fps = sum(item["fps"] for item in counts.values() if not item["finished"])
        current = frames - resumed_frames
        values = {"frame": current, "out_time_us": current * 1_000_000, "fps": fps,
                  "progress": "end" if complete else "continue"}
        data = estimator.update(values, f"第 {attempt + 1} 次拟合 · 分段编码")
        telemetry(dict(data, frame=frames, fraction=frames / configuration["frames"]))

    if reused:
        progress(.86 * resumed_frames / configuration["frames"], f"已恢复 {resumed_frames:,} 帧")
        update_metrics()

    class CombinedCancel:
        def is_set(self):
            return cancel.is_set() or local_cancel.is_set()

        @property
        def paused(self):
            return getattr(cancel, "paused", False)

        @property
        def percent(self):
            return getattr(cancel, "percent", plan.settings.resource_percent)

        def active_clock(self):
            return cancel.active_clock() if hasattr(cancel, "active_clock") else time.monotonic()

        def wait_if_paused(self):
            while self.paused and not self.is_set():
                time.sleep(.05)

    joint = CombinedCancel()

    def encode_segment(index, segment, selected, segment_bitrate):
        encoder, pixel, device = selected
        path = directory / f"segment-{attempt}-{index}.mkv"
        command = e.build_command(plan, None, encoder, pixel, device, segment_bitrate, preflight=True)[:-5]
        # Contiguous trim preserves the nominal frame rate needed by QSV;
        # select instead makes it unknown. Both CUDA and QSV frames remain
        # on-device through these metadata-only filters.
        # Preserve source timestamps here. The concat demuxer normalizes each
        # segment by its stream start_time. setpts in FFmpeg 7.1 clears the
        # frame-rate hint required by QSV, so it must not be used on this path.
        if segment["seek_frame"] > 0:
            # Seek to the already scanned random-access frame, then trim only
            # its short prefix. Preserve absolute PTS with -copyts; never
            # seek directly to a non-keyframe or assume CFR.
            slot = command.index("-i")
            command[slot:slot] = ["-ss", f"{segment['seek_time']:.9f}", "-seek_timestamp", "1", "-noaccurate_seek"]
        source_start = float(plan.info.raw.get('format', {}).get('start_time', 0) or 0)
        select = f"trim=start={segment['time'] - source_start:.9f}:end={segment['time'] + segment['duration'] - source_start:.9f}"
        if "-filter:0" in command:
            slot = command.index("-filter:0") + 1
            command[slot] = select + "," + command[slot]
        else:
            command += ["-filter:0", select]
        if encoder == "libx265":
            slot = command.index("-x265-params:0") + 1
            command[slot] += ":repeat-headers=1:open-gop=0"
        allow_reorder = nvenc_prefix and encoder == "hevc_nvenc"
        if not allow_reorder and (plan.video_codec in ('h264', 'hevc') or encoder.endswith("_qsv")):
            # Independent backends emit different parameters and reorder depths.
            # Drain each independent segment before the next sequence headers
            # arrive; otherwise delayed B pictures can be lost at a join.
            if "-bf:0" not in command:
                command += ["-bf:0", "0"]
        if plan.video_codec == "hevc":
            # The concat demuxer keeps only the first stream's extradata.
            # Keep each backend's VPS/SPS/PPS in its own keyframe packets too.
            if "-bsf:0" in command:
                command[command.index("-bsf:0") + 1] += ",hevc_mp4toannexb,dump_extra=freq=keyframe"
            else:
                command += ["-bsf:0", "hevc_mp4toannexb,dump_extra=freq=keyframe"]
        command += ["-frames:v", str(segment["end"] - segment["start"]), str(path)]
        e.log_command(progress, f'并行轮 {attempt + 1} · 分段 {index + 1} · {encoder}', command)

        def report(value, message):
            with lock:
                done[index] = value
                overall = sum(done[i] * (segments[i]['end'] - segments[i]['start']) for i in done) / configuration['frames']
            progress(overall * .86, f"并行拟合 {attempt + 1} · 分段 {index + 1}/{len(segments)} · {encoder}")

        def metrics(data):
            with lock:
                counts[index] = data
                update_metrics()
        try:
            e._run_encode(command, segment["duration"], report, joint, plan.settings.resource_percent, None, "", metrics,
                          segment["end"] - segment["start"])
            if checkpoint:
                frames = segment["end"] - segment["start"]
                metric = counts.get(index, {})
                if not metric.get("finished") or metric.get("frame") != frames or path.stat().st_size <= 0:
                    raise RuntimeError(f"分段 {index + 1} 未完整输出预期的 {frames} 帧。")
                path = checkpoint.seal(path, bucket, index, frames, segment_bitrate, assignments[index])
                progress(.86 * sum(done[i] * (segments[i]["end"] - segments[i]["start"])
                                   for i in list(done)) / configuration["frames"],
                         f"已保存断点 · 分段 {index + 1}/{len(segments)} · {frames:,} 帧")
        except BaseException:
            local_cancel.set()
            raise
        return path, command

    commands = []
    def work_device(rank, selected):
        while True:
            e._check_cancel(joint)
            with lock:
                if not pending:
                    return
                if len(pending) == 1 and active:
                    final = segments[pending[0]]
                    active_speeds = ((max(0, segments[i]["end"] - segments[i]["start"] - counts.get(i, {}).get("frame", 0)),
                                      counts.get(i, {}).get("fps") or observed.get(assignments[i], 0)) for i in active)
                    name = selected[2]["kind"] + ":" + str(selected[2].get("index", 0))
                    if yield_tail(final["end"] - final["start"], observed.get(name, 0), active_speeds):
                        return
                index = pending.popleft() if rank % 2 == 0 else pending.pop()
                assignments[index] = selected[2]['kind'] + ':' + str(selected[2].get('index', 0))
                rate = max(1000, int(bitrate * weights[index])) if bitrate else bitrate
                if repair and index in repair["rates"]:
                    rate = repair["rates"][index]
                elif plan.target_bytes and completed_bytes:
                    expected = sum(allocated_rates[i] * segments[i]['duration'] / 8 for i in completed_bytes)
                    ratio = max(1., sum(completed_bytes.values()) / max(1., expected))
                    committed = sum(allocated_rates[i] * segments[i]['duration'] / 8 for i in active) * ratio
                    remaining = sum(segments[i]['duration'] * weights[i] for i in pending) + segments[index]['duration'] * weights[index]
                    available = video_budget - sum(completed_bytes.values()) - committed
                    # Only reduce later chunks if measured output threatens the
                    # budget; never chase unused space by re-encoding good chunks.
                    if ratio > 1.005 or available < bitrate * remaining / 8:
                        rate = max(1000, min(rate, int(available * 8 * weights[index] / max(.001, remaining) / ratio * .99)))
                allocated_rates[index] = rate
                active[index] = True
            try:
                path, command = encode_segment(index, segments[index], selected, rate)
            except BaseException:
                local_cancel.set()
                raise
            with lock:
                paths[index] = path
                origins[index] = bitrate
                completed_bytes[index] = path.stat().st_size
                active.pop(index)
                commands.append({'segment': index, 'command': command})
                metric = counts.get(index, {})
                observed[assignments[index]] = metric.get('fps', 0)

    ranked = list(enumerate(configuration['devices']))
    if nvenc_prefix:
        ranked.sort(key=lambda item: item[1][0] != "hevc_nvenc")
        progress(0., "HEVC 双卡分段：NVENC 从片头保留预设帧重排，QSV 从片尾领取。")
    else:
        ranked.sort(key=lambda item: configuration['speed_estimates'][item[0]], reverse=True)
    with ThreadPoolExecutor(max_workers=len(ranked), thread_name_prefix="video-segment") as pool:
        futures = [pool.submit(work_device, rank, selected) for rank, (_, selected) in enumerate(ranked)]
        for future in as_completed(futures):
            future.result()
    join = None
    if nvenc_prefix:
        # Both devices consume opposite ends of the same deque, so there
        # can only be one transition. Check the actual order before muxing.
        for i in range(1, len(segments)):
            if assignments[i] != assignments[i - 1]:
                if join is not None or not assignments[i].startswith("qsv:"):
                    raise RuntimeError("双卡分段顺序异常，无法安全拼接。")
                join = segments[i]["time"] - configuration["first_time"]
    manifest = directory / f"segments-{attempt}.ffconcat"
    source_start = float(plan.info.raw.get("format", {}).get("start_time", 0) or 0)
    # Checkpoint parts are siblings of the private run directory. Quote paths
    # as concat-demuxer tokens (POSIX style even on Windows).
    def manifest_name(path):
        return Path(os.path.relpath(path, manifest.parent)).as_posix().replace("'", "'\\''")

    manifest.write_text("ffconcat version 1.0\n" + "".join(
        f"file '{manifest_name(path)}'\ninpoint {segment['time'] - source_start:.9f}\nduration {segment['duration']:.9f}\n"
        for path, segment in zip(paths, segments)), encoding="utf-8")
    origin = max(0., source_start)
    offset = configuration["first_time"] - origin
    source_timing = ["-copyts", "-start_at_zero"] if source_start >= 0 else ["-copyts"]
    command = [e._tool("ffmpeg"), "-hide_banner", "-nostdin", "-y", "-v", "warning", "-progress", "pipe:1", "-nostats",
               *source_timing, "-noautorotate", "-i", plan.info.path,
               "-itsoffset", str(offset), "-f", "concat", "-safe", "0", "-i", str(manifest)]
    streams = e._mapped_streams(plan)
    actions = {action["index"]: action for action in plan.audio_actions}
    for stream in streams:
        command += ["-map", "1:0" if stream["index"] == plan.info.video["index"] else f"0:{stream['index']}"]
    command += ["-c", "copy", "-map_metadata", "0", "-map_chapters", "0"]
    if source_start < 0:
        command += ["-avoid_negative_ts", "disabled"]
    for i, stream in enumerate(streams):
        command += [f"-map_metadata:s:{i}", f"0:s:{stream['index']}",
                    f"-disposition:{i}", "+".join(k for k, v in stream.get("disposition", {}).items() if v) or "0"]
        action = actions.get(stream["index"], {"codec": "copy"})
        if stream.get("codec_type") == "audio" and action["codec"] != "copy" and "prepared_slot" not in action:
            command += [f"-c:{i}", action["codec"], f"-b:{i}", str(action["bitrate"]),
                        f"-ar:{i}", str(stream["sample_rate"]), f"-ac:{i}", str(stream["channels"])]
    from .audio_fit import attach
    attach(command, plan, streams, 2)
    if plan.output_suffix in (".mp4", ".m4v", ".mov"):
        command += ["-movflags", "+faststart+use_metadata_tags"]
    command += [str(destination)]
    e.log_command(progress, '合并分段与音轨', command)
    e._run_encode(command, plan.info.duration, lambda p, m: progress(.86 + p * .04, "合并视频并保留原音轨"), cancel,
                  plan.settings.resource_percent, None, "")
    if not checkpoint:
        for path in paths:
            path.unlink(missing_ok=True)
    return {"commands": [item['command'] for item in sorted(commands, key=lambda item: item['segment'])],
            "mux_command": command, 'assignments': assignments, 'segments': segments,
            'observed_fps': observed, 'segment_bitrates': allocated_rates, 'index_reused': True,
            'segment_bytes': completed_bytes, 'segment_origins': origins,
            'reused_segments': reused, 'nvenc_prefix': nvenc_prefix, 'encoder_join_seconds': join}
