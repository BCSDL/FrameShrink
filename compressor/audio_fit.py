"""Measured, per-job audio preparation and remux-only budget adjustments."""
from __future__ import annotations

import math
from pathlib import Path
from .media import finite_number, probe
from .planner import _rate_choice


def prepare(plan, work, progress, cancel):
    """Encode PCM once. The cached MKA keeps each track's original playback clock."""
    from . import engine as e
    actions = [a for a in plan.audio_actions if a["codec"] in ("flac", "wavpack")]
    size = 0
    if actions:
        path = Path(work) / "lossless.mka"
        cmd = [e._tool("ffmpeg"), "-v", "error", "-xerror", "-nostdin", "-n", "-copyts",
               "-i", plan.info.path, "-map_chapters", "-1", "-avoid_negative_ts", "disabled"]
        for slot, a in enumerate(actions):
            cmd.extend(["-map", f"0:{a['index']}", f"-c:{slot}", a["codec"]])
        cmd.extend(["-progress", "pipe:1", "-nostats", str(path)])
        e.log_command(progress, "测量无损音频", cmd)
        e._run_encode(cmd, plan.info.duration, lambda v, m: progress(.05 * v, m), cancel,
                      plan.settings.resource_percent, work, "无损音频压缩")
        measured = probe(path, exact=True, cancel=cancel)
        if len(measured.audios) != len(actions):
            raise RuntimeError("无损音轨数量不符。")
        for slot, a in enumerate(actions):
            a["prepared_slot"] = slot
            size += measured.stream_bytes(measured.audios[slot])
        plan.prepared_audio = path
        plan.prepared_origin = finite_number(measured.raw.get("format", {}).get("start_time"))
    if plan.target_bytes:
        raw = {a["index"] for a in plan.audio_actions if a["codec"] == "copy"} | set(plan.copy_indexes)
        size += sum(plan.info.stream_bytes(s) or 0 for s in plan.info.streams if s["index"] in raw)
        remaining = plan.target_bytes - size - plan.reserve_bytes
        if remaining < max(4096, plan.info.duration * 125):
            raise RuntimeError("实测无损音轨与保留轨道超过预算，请增大目标或明确选择其他音频策略。")
        plan.video_bitrate = int(remaining * 8 / plan.info.duration)
        progress(.05, f"无损音频及保留轨道 {size:,} 字节，视频预算 {plan.video_bitrate:,} bit/s")


def attach(cmd, plan, streams, inputs):
    """Insert MKA before output options, mapping only the converted PCM tracks."""
    path = getattr(plan, "prepared_audio", None)
    if path is None:
        return
    original_origin = finite_number(plan.info.raw.get("format", {}).get("start_time"))
    offset = plan.prepared_origin - original_origin if "-start_at_zero" in cmd else 0.
    first_map = cmd.index("-map")
    mapped = [i + 1 for i, item in enumerate(cmd) if item == "-map"]
    slots = {a["index"]: a["prepared_slot"] for a in plan.audio_actions if "prepared_slot" in a}
    for stream, position in zip(streams, mapped, strict=True):
        if stream["index"] in slots:
            cmd[position] = f"{inputs}:{slots[stream['index']]}"
    cmd[first_map:first_map] = ["-itsoffset", f"{offset:.9f}", "-i", str(path)]


def decoded_hashes(path, tracks, cancel, percent):
    """One demux pass per file even for six or more high-rate PCM tracks."""
    from . import engine as e
    cmd = [e._tool("ffmpeg"), "-v", "error", "-xerror", "-nostdin", "-i", str(path)]
    for slot, (idx, pcm) in enumerate(tracks):
        cmd.extend(["-map", f"0:{idx}", f"-c:a:{slot}", pcm])
    cmd += ["-f", "streamhash", "-hash", "sha256", "-"]
    return _sample_hashes(e._lines(cmd, cancel, percent), len(tracks))


def _sample_hashes(lines, count):
    """Accept classic streamhash or its v2 table for audio-only PCM outputs."""
    import re
    hashes = {}
    table = version = sha256 = False
    for row in lines:
        row = row.strip()
        if row.startswith("#") and not hashes:
            key, _, value = row.partition(":")
            if key == "#format":
                table = value.strip() == "stream checksums"
            elif key == "#version":
                version = value.strip() == "2"
            elif key == "#hash":
                sha256 = value.strip() == "SHA256"
            continue
        if table and version and sha256:
            match = re.fullmatch(r"(\d+),\s*[1-9]\d*,\s*([a-fA-F0-9]{64})"
                                 r"(?:, S=\d+(?:,\s*\d+,\s*[a-fA-F0-9]{64})+)?", row)
        else:
            match = re.fullmatch(r"(\d+),a,SHA256=([a-fA-F0-9]{64})", row)
        if not match or int(match[1]) in hashes:
            raise RuntimeError("无法取得无损音轨采样摘要。")
        hashes[int(match[1])] = match[2].lower()
    if set(hashes) != set(range(count)):
        raise RuntimeError("无损音轨采样摘要不完整。")
    return hashes


def verify_samples(plan, output, mapping, cancel, progress):
    tracks = [(a["index"], "pcm_f32le" if a["codec"] == "wavpack" else "pcm_s32le")
              for a in plan.audio_actions if "prepared_slot" in a]
    if not tracks:
        return []
    progress(.92, f"同时核对 {len(tracks)} 条无损音轨解码采样…")
    percent = plan.settings.resource_percent
    original = decoded_hashes(plan.info.path, tracks, cancel, percent)
    encoded = decoded_hashes(output, [(mapping[i], pcm) for i, pcm in tracks], cancel, percent)
    for slot, (idx, _) in enumerate(tracks):
        if original[slot] != encoded[slot]:
            raise RuntimeError(f"第 {idx} 轨解码后的音频采样改变，未交付。")
    return [i for i, _ in tracks]


def _lower(plan, measured, size):
    """Solve audio/(non-audio+audio) <= original fraction. Never repeat an unchanged rate."""
    total = sum(plan.info.stream_bytes(s) or 0 for s in plan.info.audios)
    actual = [measured.stream_bytes(s) or 0 for s in measured.audios]
    amount = sum(actual)
    if amount * plan.info.size <= size * total:
        return False
    if len(actual) != len(plan.audio_actions) or total <= 0:
        raise RuntimeError("音频占比测量失败。")
    allowed = (size - amount) * total // max(1, plan.info.size - total)
    allowed = min(allowed, plan.target_bytes * total // plan.info.size)
    changed = False
    for a, s, used in zip(plan.audio_actions, plan.info.audios, actual, strict=True):
        budget = math.floor(allowed * .985 * (plan.info.stream_bytes(s) or 0) / total)
        if used <= budget:
            continue
        if a.get("bitrate"):
            duration = max(.001, finite_number(s.get("duration"), plan.info.duration))
            budget = min(budget, int((a["bitrate"] - 1) * duration / 8))
        choice = _rate_choice(s, budget, plan.info, plan.output_suffix)
        if choice and choice[1] < a.get("bitrate", math.inf):
            a.update(codec=choice[0], bitrate=choice[1], reason="按实际成品占比仅调整音频，复用视频。")
            changed = True
    if not changed:
        raise RuntimeError("音频仍超出原占比，已无更低的兼容档位。视频不会重复编码，请改用原声或调整目标。")
    return True


def refit(plan, candidate, measured, progress, cancel, telemetry):
    from . import engine as e
    from .matroska import preserve_container_hdr
    rounds = []
    streams = e._mapped_streams(plan)
    actions = {a["index"]: a for a in plan.audio_actions}
    while _lower(plan, measured, candidate.stat().st_size):
        e._check_cancel(cancel)
        if len(rounds) >= 8:
            raise RuntimeError("八轮独立音频调整后仍超出原占比，请更改音频策略。")
        phase = f"仅调整音频 · 第 {len(rounds)+1} 轮，视频原样复用"
        progress(.90, phase)
        # Always read video from the original candidate and audio from the source.
        result = candidate.with_name("audio-" + candidate.name)
        origin = max(0., finite_number(plan.info.raw.get("format", {}).get("start_time")))
        cmd = [e._tool("ffmpeg"), "-v", "error", "-xerror", "-nostdin", "-n", "-copyts",
               "-itsoffset", f"{-origin:.9f}", "-i", plan.info.path, "-i", str(candidate),
               "-c", "copy", "-map_metadata", "0", "-map_chapters", "0", "-avoid_negative_ts", "disabled"]
        for slot, s in enumerate(streams):
            index = s["index"]
            src = f"1:{slot}" if index == plan.info.video["index"] else f"0:{index}"
            cmd += ["-map", src, f"-map_metadata:s:{slot}", f"0:s:{index}", f"-disposition:{slot}",
                    "+".join(k for k, v in s.get("disposition", {}).items() if v) or "0"]
            a = actions.get(index)
            if a and a["codec"] != "copy":
                cmd += [f"-c:{slot}", a["codec"], f"-b:{slot}", str(a["bitrate"]),
                        f"-ar:{slot}", str(s["sample_rate"]), f"-ac:{slot}", str(s["channels"])]
        if plan.output_suffix in (".mp4", ".mov", ".m4v"):
            cmd += ["-movflags", "+faststart+use_metadata_tags"]
        cmd += ["-progress", "pipe:1", "-nostats", str(result)]
        e.log_command(progress, phase, cmd)
        e._run_encode(cmd, plan.info.duration, lambda p, m: progress(.90 + p*.015, m), cancel,
                      plan.settings.resource_percent, None, phase, telemetry)
        preserve_container_hdr(plan.info.path, result)
        measured = probe(str(result), exact=True, cancel=cancel)
        rounds.append({"bytes": result.stat().st_size, "command": cmd})
        # Only these private job files are ever replaced.
        result.replace(candidate)
    return measured, rounds
