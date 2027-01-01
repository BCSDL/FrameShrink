"""Estimate the first full hardware encode from bounded, independently sought windows."""
from __future__ import annotations

from bisect import bisect_left
import copy
import math
from pathlib import Path
from statistics import median
import time

from .media import finite_number
from .planner import _stream_duration


MIN_SECONDS = 600


def sample_windows(info):
    """Choose an indexed random-access point near the centre of each third."""
    index = info.packet_index
    keys = index.get("keyframes", [])
    if not info.exact_sizes or index.get("error") or not keys:
        return []
    origin = finite_number(info.raw.get("format", {}).get("start_time"))
    first = finite_number(index.get("first_time"), math.nan)
    duration = finite_number(index.get("end_time"), math.nan) - first
    if not math.isfinite(duration) or duration < MIN_SECONDS:
        return []
    seconds = min(12., max(6., duration * .006))
    count = info.packet_counts.get(info.video["index"])
    if not count:
        return []
    # At e.g. 4 fps a 6 s encode is shorter than NVENC's 32-frame
    # lookahead. Buy a longer window only when the full job can amortise
    # it; never scan minutes of a sparse stream for each measurement.
    minimum_seconds = 96 * duration / count
    seconds = max(seconds, minimum_seconds)
    if seconds > min(36., duration * .01):
        return []
    stamps = [t for _, t in keys]
    windows = []
    # Irregular spacing reduces the chance of measuring the same phase of a
    # repeating scene in all three thirds of a recording.
    for fraction in (.173, .507, .829):
        wanted = first + duration * fraction
        i = bisect_left(stamps, wanted)
        nearest = min(stamps[max(0, i - 1):i + 1], key=lambda t: abs(t - wanted))
        if abs(nearest - wanted) > min(30., duration / 12) or nearest < origin:
            return []
        windows.append((nearest - origin, seconds))
    return windows


def _measure(path, source_indexes, video_index, seconds, cancel, percent):
    """Use interior packet PTS; exclude encoder start-up and delayed final packets."""
    from . import engine

    streams = {idx: [] for idx in source_indexes}
    payload = 0
    # FFmpeg mux statistics may omit stream-copied audio. Read the finished
    # short container so each payload byte is counted exactly once.
    cmd = [engine._tool("ffprobe"), "-v", "error", "-show_packets", "-show_entries",
           "packet=stream_index,pts_time,size:packet_side_data=", "-of", "compact=p=0:nk=0", str(path)]
    for line in engine._lines(cmd, cancel, percent, timeout_seconds=20):
        fields = dict(field.split("=", 1) for field in line.split("|") if "=" in field)
        if "stream_index" not in fields:
            continue
        slot = int(fields["stream_index"])
        length = int(fields["size"])
        if not 0 <= slot < len(source_indexes) or length < 0:
            raise ValueError("抽样文件返回了无效的数据包记录")
        idx = source_indexes[slot]
        payload += length
        stamp = finite_number(fields.get("pts_time"), math.nan)
        if math.isfinite(stamp):
            streams[idx].append((stamp, length))
    video = sorted(streams[video_index])
    if len(video) < 8:
        raise ValueError("抽样视频有效帧数不足")
    origin = video[0][0]
    if not seconds - .5 <= video[-1][0] - origin <= seconds + .5:
        raise ValueError("抽样视频时间轴未覆盖预定窗口")
    rates = {}
    warmup = min(3., seconds / 3)
    for idx, records in streams.items():
        interior = sorted((t, n) for t, n in records
                          if origin + warmup <= t < origin + seconds - .2)
        if len(interior) < 4:
            continue
        start, end = interior[0][0], interior[-1][0]
        if end - start < (seconds - .2 - warmup) * .85:
            continue
        # Half-open timestamp range works with reordered packets and VFR.
        rates[idx] = 8 * sum(n for _, n in interior[:-1]) / (end - start)
    if video_index not in rates:
        raise ValueError("抽样视频的时间戳过于稀疏")
    return {"rates": rates, "mux_bytes_per_second": max(0, path.stat().st_size - payload) / seconds}


def _sample(plan, encoder, pixel, device, offset, seconds, work, cancel, progress):
    from . import engine

    # Reuse the real encoder, muxer and mapped audio settings. Other tracks
    # (attachments in particular) have exact full-file byte counts already.
    sample = copy.copy(plan)
    sample.info = copy.copy(plan.info)
    vi = plan.info.video["index"]
    sample.info.streams = [s for s in engine._mapped_streams(plan)
                           if s["index"] == vi or s["codec_type"] == "audio"]
    ids = [s["index"] for s in sample.info.streams]
    path = Path(work) / ("calibration" + plan.output_suffix)
    cmd = engine.build_command(sample, path, encoder, pixel, device, plan.video_bitrate)
    # Reset only the sample's timestamp origin. Retaining absolute timestamps
    # after -ss can produce very large container edit lists on some muxers.
    cmd.remove("-copyts")
    if "-start_at_zero" in cmd:
        cmd.remove("-start_at_zero")
    pos = cmd.index("-i")
    cmd[pos:pos] = ["-ss", f"{offset:.9f}", "-t", f"{seconds:.6f}"]
    cmd[cmd.index("-map_chapters") + 1] = "-1"
    cmd[cmd.index("-map_metadata") + 1] = "-1"
    cmd[-1:-1] = ["-fs", str(128 * 1024**2)]
    engine.log_command(progress, "首轮码率抽样", cmd)
    try:
        for _ in engine._lines(cmd, cancel, plan.settings.resource_percent, work, timeout_seconds=45):
            pass
        return _measure(path, ids, vi, seconds, cancel, plan.settings.resource_percent)
    finally:
        path.unlink(missing_ok=True)


def _response(ratios, lower, upper):
    """Reject conflicting scenes. Limit extrapolation even if all three agree."""
    centre = median(ratios)
    spread = (max(ratios) - min(ratios)) / max(.001, centre)
    confidence = max(0., 1 - spread / .15)
    bounded = min(upper, max(lower, centre))
    return 1 + confidence * (bounded - 1), spread


def _video_budget(target, other, guard):
    # A copied track can consume almost the entire cap. Keep the cushion
    # proportional to the remaining video budget in that case.
    available = max(0., target - other)
    return available - min(target * guard, .05 * available)


def measured_retry_bitrate(rate, target, other, video_bytes):
    return int(rate * _video_budget(target, other, .007) / video_bytes)


def predict(plan, samples, nvenc_buffer=False):
    vi = plan.info.video["index"]
    requested = plan.video_bitrate
    ratios = [s["rates"][vi] / requested for s in samples]
    response, spread = _response(ratios, .985, 1.06)
    guard = min(.012, .006 + .04 * spread)
    index = plan.info.packet_index
    video_duration = index["end_time"] - index["first_time"]
    copied = sum((plan.info.stream_bytes(s) or 0) for s in plan.info.streams if s["index"] in plan.copy_indexes)
    other_packets = sum(plan.info.packet_counts.get(i, 0) for i in plan.copy_indexes)
    mux = round(median(s["mux_bytes_per_second"] for s in samples) * plan.info.duration) + 16 * other_packets
    audio = 0.
    actions = {a["index"]: a for a in plan.audio_actions}
    num_packets = plan.info.packet_counts.get(vi, 0) + other_packets
    for stream in plan.info.audios:
        idx = stream["index"]
        action = actions[idx]
        if action["codec"] == "copy":
            copied += plan.info.stream_bytes(stream) or 0
            num_packets += plan.info.packet_counts.get(idx, 0)
        elif action["codec"] != "drop":
            duration = _stream_duration(plan.info, stream)
            ratio = 1.
            if all(idx in s["rates"] for s in samples):
                ratio, _ = _response([s["rates"][idx] / action["bitrate"] for s in samples], .9, 1.15)
            audio += action["bitrate"] * duration / 8 * ratio
            # Re-encoding PCM changes the audio packet count.
            num_packets += max(100 * duration, plan.info.packet_counts.get(idx, 0))
    # Avoid multiplying a large fixed container header by the number of
    # windows that would fit in the whole movie.
    mux = max(4096, min(mux, int(64 * num_packets) + 65536))
    # An added ceiling can waste space when even the most demanding sample
    # falls well below budget and all three unbounded samples agree.
    use_buffer = nvenc_buffer and not (max(ratios) < .90 and spread < .10)
    if use_buffer:
        # A VBR encoder without a VBV ceiling can overshoot its requested
        # average for the entire recording. Allow a few seconds of bursts,
        # reserving one full buffer plus room for mux and audio variation.
        buffer_seconds = vbv_buffer_seconds(video_duration)
        guard = .004
        available = _video_budget(plan.target_bytes, copied + audio + mux, guard)
        rate = max(1000, int(available * 8 / (video_duration + buffer_seconds)))
        return {"bitrate": rate, "bounded_vbr": True, "maxrate": rate, "buffer_seconds": buffer_seconds,
                "video_response": response, "video_spread": spread, "safety_fraction": guard,
                "copied_bytes": copied, "encoded_audio_bytes": round(audio), "mux_bytes": mux}
    budget = _video_budget(plan.target_bytes, copied + audio + mux, guard)
    rate = max(1000, int(budget * 8 / video_duration / response))
    result = {"bitrate": rate, "video_response": response, "video_spread": spread, "safety_fraction": guard,
            "copied_bytes": copied, "encoded_audio_bytes": round(audio), "mux_bytes": mux}
    if nvenc_buffer:
        result["bounded_vbr"] = False
    return result


def vbv_buffer_seconds(duration):
    return min(8., max(3., duration * .004))


def use_vbv(plan):
    """Leave the short-clip and sampled long-form policies unchanged."""
    duration = plan.info.duration
    if duration >= MIN_SECONDS:
        return True
    if not plan.target_bytes or not plan.info.exact_sizes or duration <= 0:
        return False
    # For medium recordings dominated by copied audio, one VBV buffer
    # fits inside the existing mux reserve. Avoid three extra trial encodes.
    seconds = vbv_buffer_seconds(duration)
    if seconds > duration * .02 or seconds * plan.video_bitrate / 8 > plan.reserve_bytes / 2:
        return False
    if not plan.audio_actions or not all(a["codec"] == "copy" for a in plan.audio_actions):
        return False
    copied = sum(plan.info.stream_bytes(s) or 0 for s in plan.info.audios)
    return copied * 2 >= plan.target_bytes


def calibrate(plan, encoder, pixel, device, parallel, work, cancel, progress):
    from . import engine

    result = {"status": "skipped", "planned_bitrate": plan.video_bitrate, "bitrate": plan.video_bitrate,
              "elapsed_seconds": 0., "samples": []}
    if not plan.target_bytes or plan.info.duration < MIN_SECONDS:
        result["reason"] = "无需长片目标大小抽样"
        return result
    if parallel or encoder in engine.SOFTWARE.values():
        result["reason"] = "分段任务使用实际分段反馈" if parallel else "软件编码使用全片双遍控率"
        return result
    windows = sample_windows(plan.info)
    if not windows:
        result["reason"] = "关键帧索引或帧密度无法在抽样预算内覆盖全片"
        return result
    clock = getattr(cancel, "active_clock", time.monotonic)
    started = clock()
    try:
        measurement_device = dict(device, bounded_vbr=False) if device.get("bounded_vbr") else device
        for offset, seconds in windows:
            engine._check_cancel(cancel)
            progress(0., f"首轮码率抽样 {len(result['samples']) + 1}/{len(windows)} · {offset:.1f} 秒处")
            sample = _sample(plan, encoder, pixel, measurement_device, offset, seconds, work, cancel, progress)
            result["samples"].append(dict(sample, offset_seconds=offset, duration_seconds=seconds))
        result.update(predict(plan, result["samples"], nvenc_buffer=encoder.endswith("_nvenc")), status="applied")
        progress(0., f"首轮码率校准 · {plan.video_bitrate:,} → {result['bitrate']:,} bit/s")
    except engine.Cancelled:
        raise
    except (RuntimeError, OSError, ValueError) as exc:
        result.update(status="fallback", reason=str(exc)[-1000:])
        progress(0., "码率抽样未完成，按原预算继续：" + result["reason"])
    result["elapsed_seconds"] = round(clock() - started, 3)
    return result
