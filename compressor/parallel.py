"""Frame-exact independent segments with original audio remuxed once.

Each segment uses its own encoder and includes sequence headers. Final output
still passes the engine's frame, pixel, decode, media and size checks. Decoder
work may be duplicated, so speedup is content/device dependent.
"""
from concurrent.futures import ThreadPoolExecutor, as_completed
from bisect import bisect_left, bisect_right
from collections import deque
from pathlib import Path
import threading
import time
from .pipeline import select_pipeline


def prepare(plan, cancel, progress):
    from . import engine as e
    devices = []
    speeds = []
    pipeline_notes = []
    requested = set(plan.settings.selected_devices)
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
        try:
            resolved, pixel, chosen = e.choose_encoder(plan, device)
            chosen = select_pipeline(plan, resolved, chosen)
            progress(0, f"并行设备预检：{resolved} · {chosen['decode_reason']}")
            metrics = e.preflight_pipeline(plan, resolved, pixel, chosen, cancel, progress, sample_frames=128)
            pipeline_notes.append(chosen["decode_reason"])
            devices.append((resolved, pixel, chosen))
            last_metric = metrics[-1] if metrics else {}
            speeds.append(max(1., last_metric.get("frame", 1) / max(.01, last_metric.get("elapsed_seconds", 1))))
        except e.Cancelled:
            raise
        except RuntimeError as exc:
            progress(0, f'并行排除设备 {device.get("name", encoder)}：{str(exc)[-1500:]}')
            continue
    if not devices:
        raise RuntimeError("选择的设备无法共同保留当前视频格式。请使用自动或 CPU。")
    workers = min(max(1, plan.settings.workers), len(devices))
    devices = devices[:workers]
    speeds = speeds[:workers]
    if len(devices) < 2:
        return {"devices": devices, "segments": [], "note": "只有一个兼容执行设备或并行数为 1，使用完整视频编码。"}
    index = plan.info.packet_index
    if (not index or index.get('error') or not index.get('frames') or
            plan.info.video.get('codec_name') not in ('h264', 'hevc', 'av1')):
        note = '没有可靠的单帧数据包索引，使用单设备编码；不会为并行再解码扫描整片。'
        progress(0, note)
        fastest = max(range(len(devices)), key=lambda i: speeds[i])
        return {'devices': [devices[fastest]], 'segments': [], 'note': note}
    segments = partition(index, len(devices), plan.settings.parallel_chunk_seconds)
    if len(segments) < 2:
        note = '没有合适的分段边界，使用单设备编码；避免长 GOP 重复解码。'
        progress(0, note)
        fastest = max(range(len(devices)), key=lambda i: speeds[i])
        return {'devices': [devices[fastest]], 'segments': [], 'note': note}
    progress(0, f'并行索引已就绪：复用初次分析，{len(segments)} 段；显卡从两端领取，完成后继续领取。')
    return {"devices": devices, "segments": segments, "first_time": index['first_time'], "frames": index['frames'],
            "speed_estimates": speeds,
            "note": "复用数据包索引，按关键帧分段；设备完成后动态领取下一段，快卡处理更多。按所选模式校验。" + "；".join(pipeline_notes)}


def partition(index, workers, chunk_seconds):
    """Prefer random-access boundaries; short clips may trim a shared GOP."""
    first, end, count = index['first_time'], index['end_time'], index['frames']
    span = end - first
    if span <= 0 or count < 2:
        return []
    keys = index['keyframes']
    key_times = [k[1] for k in keys]
    stamps = index.get('timestamps')
    quantum = max(span / 10_000, min(chunk_seconds, span / (workers * 2)))
    boundaries = [(0, first)]
    target = first + quantum
    while target < end:
        k = bisect_left(key_times, target)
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


def encode_attempt(plan, destination, bitrate, work, configuration, cancel, progress, attempt, telemetry=None):
    from . import engine as e
    directory = Path(work)
    segments = configuration["segments"]
    done = {}
    counts = {}
    lock = threading.RLock()
    pending = deque(range(len(segments)))
    assignments = {}
    observed = {}
    allocated_rates, active, completed_bytes = {}, {}, {}
    video_budget = bitrate * sum(s['duration'] for s in segments) / 8
    local_cancel = threading.Event()
    estimator = e.ProgressEstimator(configuration["frames"], clock=getattr(cancel, "active_clock", None))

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
        if plan.video_codec in ('h264', 'hevc') or encoder.endswith("_qsv"):
            # Independent backends emit different parameters and reorder depths.
            # Drain each independent segment before the next sequence headers
            # arrive; otherwise delayed B pictures can be lost at a join.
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
                frames = sum(item["frame"] for item in counts.values())
                complete = len(counts) == len(segments) and all(item["finished"] for item in counts.values())
                fps = sum(item["fps"] for item in counts.values() if not item["finished"])
                values = {"frame": frames, "out_time_us": frames * 1_000_000, "fps": fps,
                          "progress": "end" if complete else "continue"}
                if telemetry:
                    telemetry(estimator.update(values, f"第 {attempt + 1} 次拟合 · 并行编码"))
        try:
            e._run_encode(command, segment["duration"], report, joint, plan.settings.resource_percent, work, "", metrics,
                          segment["end"] - segment["start"])
        except BaseException:
            local_cancel.set()
            raise
        return path, command

    paths = [None] * len(segments)
    commands = []
    def work_device(rank, selected):
        while True:
            e._check_cancel(joint)
            with lock:
                if not pending:
                    return
                index = pending.popleft() if rank % 2 == 0 else pending.pop()
                assignments[index] = selected[2]['kind'] + ':' + str(selected[2].get('index', 0))
                rate = bitrate
                if plan.target_bytes and completed_bytes:
                    expected = sum(allocated_rates[i] * segments[i]['duration'] / 8 for i in completed_bytes)
                    ratio = max(1., sum(completed_bytes.values()) / max(1., expected))
                    committed = sum(allocated_rates[i] * segments[i]['duration'] / 8 for i in active) * ratio
                    remaining = sum(segments[i]['duration'] for i in pending) + segments[index]['duration']
                    available = video_budget - sum(completed_bytes.values()) - committed
                    # Only reduce later chunks if measured output threatens the
                    # budget; never chase unused space by re-encoding good chunks.
                    if ratio > 1.005 or available < bitrate * remaining / 8:
                        rate = max(1000, min(bitrate, int(available * 8 / max(.001, remaining) / ratio * .99)))
                allocated_rates[index] = rate
                active[index] = True
            try:
                path, command = encode_segment(index, segments[index], selected, rate)
            except BaseException:
                local_cancel.set()
                raise
            with lock:
                paths[index] = path
                completed_bytes[index] = path.stat().st_size
                active.pop(index)
                commands.append({'segment': index, 'command': command})
                metric = counts.get(index, {})
                observed[assignments[index]] = metric.get('fps', 0)

    ranked = sorted(enumerate(configuration['devices']), key=lambda p: configuration['speed_estimates'][p[0]], reverse=True)
    with ThreadPoolExecutor(max_workers=len(ranked), thread_name_prefix="video-segment") as pool:
        futures = [pool.submit(work_device, rank, selected) for rank, (_, selected) in enumerate(ranked)]
        for future in as_completed(futures):
            future.result()
    manifest = directory / f"segments-{attempt}.ffconcat"
    source_start = float(plan.info.raw.get("format", {}).get("start_time", 0) or 0)
    # Paths are generated filenames with no apostrophes or user-controlled text.
    manifest.write_text("ffconcat version 1.0\n" + "".join(
        f"file '{path.name}'\ninpoint {segment['time'] - source_start:.9f}\nduration {segment['duration']:.9f}\n"
        for path, segment in zip(paths, segments)), encoding="utf-8")
    offset = configuration["first_time"] - source_start
    command = [e._tool("ffmpeg"), "-hide_banner", "-nostdin", "-y", "-v", "warning", "-progress", "pipe:1", "-nostats",
               "-copyts", "-start_at_zero", "-noautorotate", "-i", plan.info.path,
               "-itsoffset", str(offset), "-f", "concat", "-safe", "0", "-i", str(manifest)]
    streams = e._mapped_streams(plan)
    actions = {action["index"]: action for action in plan.audio_actions}
    for stream in streams:
        command += ["-map", "1:0" if stream["index"] == plan.info.video["index"] else f"0:{stream['index']}"]
    command += ["-c", "copy", "-map_metadata", "0", "-map_chapters", "0"]
    for i, stream in enumerate(streams):
        command += [f"-map_metadata:s:{i}", f"0:s:{stream['index']}",
                    f"-disposition:{i}", "+".join(k for k, v in stream.get("disposition", {}).items() if v) or "0"]
        action = actions.get(stream["index"], {"codec": "copy"})
        if stream.get("codec_type") == "audio" and action["codec"] != "copy":
            command += [f"-c:{i}", action["codec"], f"-b:{i}", str(action["bitrate"]),
                        f"-ar:{i}", str(stream["sample_rate"]), f"-ac:{i}", str(stream["channels"])]
    if plan.output_suffix in (".mp4", ".m4v", ".mov"):
        command += ["-movflags", "+faststart+use_metadata_tags"]
    command += [str(destination)]
    e.log_command(progress, '合并分段与音轨', command)
    e._run_encode(command, plan.info.duration, lambda p, m: progress(.86 + p * .04, "合并视频并保留原音轨"), cancel,
                  plan.settings.resource_percent, work, "")
    for path in paths:
        path.unlink(missing_ok=True)
    return {"commands": [item['command'] for item in sorted(commands, key=lambda item: item['segment'])],
            "mux_command": command, 'assignments': assignments, 'segments': segments,
            'observed_fps': observed, 'segment_bitrates': allocated_rates, 'index_reused': True}
