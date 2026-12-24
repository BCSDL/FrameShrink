"""Independently audit an OBS mobile split with ffprobe and full FFmpeg decode.

Validate the encoded payload in *track order*, including all audio packets,
and the original inter-track offset and timestamps, not just summed durations.
"""
from pathlib import Path
import subprocess

from tools import iphone_obs_trial as obs


def packets(path):
    command = ["ffprobe", "-v", "error", "-show_packets", "-show_data_hash", "sha256",
               "-show_entries", "packet=stream_index,pts_time,size,flags,data_hash",
               "-of", "compact=p=0:nk=0", str(path)]
    with subprocess.Popen(command, stdout=subprocess.PIPE, text=True, encoding="utf8") as proc:
        try:
            for row in proc.stdout:
                data = dict(s.split("=", 1) for s in row.strip().split("|") if "=" in s)
                if not data:
                    continue
                yield (int(data["stream_index"]), round(float(data["pts_time"]) * 1_000_000),
                       int(data["size"]), data["data_hash"], "K" in data["flags"])
        finally:
            proc.stdout.close()
            if proc.wait(timeout=60):
                raise ValueError("ffprobe 未能完整读取媒体包")


def audit(source: Path, folder: Path, cap: int, micros: int) -> dict:
    _, video, tracks = obs.inventory(source)
    spec = [video, *tracks]
    hdr = obs.trial._probe_hdr10(source, 0)
    streams = [[] for _ in spec]
    for i, pts, size, digest, _ in packets(source):
        streams[i].append((pts, size, digest))
    counts = [0] * len(spec)
    results = []
    parts = sorted(folder.iterdir())
    if not parts or [p.name for p in parts] != [f"part-{i+1:05d}.mkv" for i in range(len(parts))]:
        raise ValueError("拆分目录不完整")
    for path in parts:
        duration, v, audio = obs.inventory(path)
        size = path.stat().st_size
        if (cap and size >= cap) or (micros and round(duration * 1e6) > micros):
            raise ValueError(f"{path.name} 超限")
        for a, b in zip(spec, [v, *audio], strict=True):
            keys = ("codec_name", "width", "height", "pix_fmt", "profile", "color_range",
                    "color_space", "color_primaries", "color_transfer", "sample_rate", "channels",
                    "bits_per_sample", "channel_layout", "sample_fmt", "disposition")
            if any(a.get(k) != b.get(k) for k in keys) or any(
                a.get("tags", {}).get(k) != b.get("tags", {}).get(k) for k in ("title", "language")
            ):
                raise ValueError(f"{path.name} 轨道规格改变")
        if not hdr or obs.trial._probe_hdr10(path, 0) != hdr:
            raise ValueError(f"{path.name} HDR10 参数改变")
        video_count = 0
        offset = None
        for i, pts, n, digest, key in packets(path):
            if i == 0:
                if not video_count and not key:
                    raise ValueError("分段未从关键帧起始")
                video_count += 1
            ref_pts, ref_size, ref_hash = streams[i][counts[i]]
            counts[i] += 1
            if offset is None:
                offset = ref_pts - pts
            if abs(ref_pts - pts - offset) > 1000 or (n, digest) != (ref_size, ref_hash):
                raise ValueError(f"{path.name} 第 {i} 轨包 {counts[i]} 时间或内容变化")
        if not video_count or obs.trial._full_decode(path, all_audio=True) != video_count:
            raise ValueError("分段独立解码失败")
        results.append(dict(bytes=size, seconds=duration, frames=video_count))
    if counts != list(map(len, streams)):
        raise ValueError("有遗漏的媒体包")
    return dict(parts=results, packet_counts=counts, payload_and_timeline_match=True,
                independent_decode=True, hdr10=True)
