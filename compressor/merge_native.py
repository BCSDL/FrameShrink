"""Read FSV1, a bounded stream from the isolated libavcodec verifier.

The helper checks every decoded frame locally. Video PTS and *all* packet
hashes still go through the same PacketCheck ledger as the FFprobe backend.
"""
from collections import defaultdict
from contextlib import closing
import math
import time

from . import engine, native_scan
from .media import finite_number


_VIDEO = ("width", "height", "pix_fmt", "sample_aspect_ratio", "interlaced_frame",
          "top_field_first", "color_range", "color_space", "color_primaries", "color_transfer",
          "chroma_location", "crop_top", "crop_bottom", "crop_left", "crop_right")
_SIDE = {
    "Mastering display metadata": ("red_x", "red_y", "green_x", "green_y", "blue_x", "blue_y",
                                   "white_point_x", "white_point_y", "min_luminance", "max_luminance"),
    "Content light level metadata": ("max_content", "max_average"),
    "H.26[45] User Data Unregistered SEI message": (),
}


def _require(ok):
    if not ok:
        raise ValueError("原生全片校验数据不完整或格式错误，已停止交付。")


def _read(lines, info, progress, check, offset):
    start = finite_number(info.raw["format"].get("start_time"))
    counts, frames, side, specs = defaultdict(int), defaultdict(int), defaultdict(dict), {}
    n, last, fraction = 0, 0., 0.
    ended = unsupported = priming = False
    for row in lines:
        _require(not ended and not unsupported)
        if row == "UNSUPPORTED":
            unsupported = True
            continue
        if row == "END":
            ended = True
            continue
        kind, key, *fields = row.split("|")
        i = int(key)
        _require(0 <= i < len(info.streams) and key == str(i))
        stream = info.streams[i]
        video = stream["codec_type"] == "video"
        if kind in ("P", "F"):
            _require(key not in specs and len(fields) == (1 if kind == "F" else 4))
            pts = float(fields[0]) - start
            _require(math.isfinite(pts))
            if kind == "F":
                _require(video and len(fields) == 1)
                frames[i] += 1
                if check:
                    check.frame(i, pts + offset)
                continue
            _, span, flags, payload = fields
            span = 0. if span == "N/A" else float(span)
            _require(math.isfinite(span) and flags in ("0", "1", "4", "5") and len(payload) == 64)
            digest = bytes.fromhex(payload)
            _require(len(digest) == 32)
            if video and not counts[i] and not int(flags) & 1:
                raise ValueError(f"视频轨道 #{i} 未从独立关键帧开始。")
            if not video and int(flags) & 4 and pts < 0:
                priming = True
            if check:
                check.packet(i, pts + offset, span, digest, False, False)
            counts[i] += 1
            n += 1
            if n % 128 == 1 and time.monotonic() - last >= .35:
                last = time.monotonic()
                fraction = max(fraction, min(.999, pts / info.duration))
                progress(fraction, f"原生全片检查 · 已检查 {n:,} 个数据包")
        elif kind == "T":
            packets, decoded, typ, *values = fields
            _require(key not in specs and counts[i] == int(packets) > 0 and int(decoded) > 0)
            attrs = {"stream_index": key, "media_type": stream["codec_type"]}
            if video:
                _require(typ == "V" and frames[i] == int(decoded) and len(values) == len(_VIDEO) and all(values))
                attrs.update(zip(_VIDEO, values))
            else:
                _require(typ == "A" and len(values) == 4)
                fmt, channels, layout, rate = values
                _require(fmt and int(rate) == int(stream["sample_rate"]) and int(channels) == stream["channels"])
                attrs.update(sample_fmt=fmt, channels=channels)
                if layout:
                    attrs["channel_layout"] = layout
            specs[key] = attrs
        elif kind == "S":
            label, *values = fields
            _require(key in specs and label in _SIDE and label not in side[key]
                     and len(values) == len(_SIDE[label]) and all(values))
            attrs = dict(zip(_SIDE[label], values), side_data_type=label)
            side[key][label] = tuple(sorted(attrs.items()))
        else:
            _require(False)
    if unsupported:
        return False
    _require(ended and len(specs) == len(info.streams))
    info.packet_counts.update(counts)
    if priming:
        info.raw["merge_priming"] = True
    info.raw["merge_frames"] = {"帧": specs, "附加信息": dict(side)}
    return True


def try_scan(info, progress, cancel, check, offset):
    if info.suffix != ".mkv" or not info.video or info.packet_counts or info.raw.get("merge_chapter_streams"):
        return False
    if any(s.get("codec_name") != {"audio": "pcm_f32le", "video": "hevc"}.get(s["codec_type"])
           or s.get("disposition", {}).get("attached_pic") for s in info.streams):
        return False
    cmd = native_scan.command(info.path)
    if not cmd:
        return False
    cmd.insert(1, "--verify-merge")
    before = check.checkpoint() if check else None
    progress(0., "原生全片检查数据包与解码帧…")
    with closing(engine._lines(cmd, cancel, getattr(cancel, "percent", 100), fail_on_stderr=True)) as lines:
        try:
            header = next(lines)
        except (StopIteration, OSError, RuntimeError):
            # A legacy packet-only helper exits before emitting its first line.
            engine._check_cancel(cancel)
            header = "UNSUPPORTED"
        if header != "UNSUPPORTED":
            _require(header == "FSV1")
            if _read(lines, info, progress, check, offset):
                engine._check_cancel(cancel)
                progress(1., f"原生全片校验完成 · {sum(info.packet_counts.values()):,} 个数据包")
                return True
    if check:
        check.restore(before)
    progress(0., "当前轨道或附加信息需兼容检查，正在用 FFprobe 从头全量复核…")
    return False
