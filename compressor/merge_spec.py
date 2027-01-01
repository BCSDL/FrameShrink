"""Strict comparison of demuxed recording specifications, including unknown fields."""
from fractions import Fraction
from itertools import zip_longest
import json
import re

from .media import MediaInfo

# Ignore measured per-recording facts, never silently select a subset of stream keys.
_MEASURED = {
    "start_time", "start_pts", "duration", "duration_ts", "bit_rate", "max_bit_rate",
    "nb_frames", "nb_read_frames", "nb_read_packets",
}
_STATS = re.compile(r"(?:duration|bps|number_of_(?:frames|bytes)|_statistics_(?:writing_date_utc|tags|writing_app))"
                    r"(?:-[a-z]{3})?", re.I)
_LABELS = {
    "codec_name": "编码", "codec_type": "轨道类型", "profile": "编码档次", "level": "编码级别",
    "width": "宽度", "height": "高度", "color_space": "色彩空间", "color_range": "色彩范围",
    "color_transfer": "传递函数", "color_primaries": "色彩原色", "bits_per_raw_sample": "原始位深",
    "bits_per_sample": "采样位深", "pix_fmt": "像素格式", "rotation": "旋转角度",
    "r_frame_rate": "标称帧率", "avg_frame_rate": "平均帧率", "sample_aspect_ratio": "像素宽高比",
    "sample_rate": "采样率", "channel_layout": "声道布局", "channels": "声道数",
    "sample_fmt": "采样格式", "extradata_hash": "编码初始化数据 SHA-256",
    "language": "语言", "time_base": "时间基", "major_brand": "封装品牌", "displaymatrix": "显示矩阵",
    "side_data_list": "附加信息", "disposition": "轨道标志", "tags": "标签",
}


def _fields(record, *, container=False, remux=False):
    result = {}
    for k, value in record.items():
        if k in _MEASURED or (container and k in {"filename", "size", "probe_score"}):
            continue
        if k == "tags":
            tags = {name: v for name, v in value.items()
                    if name.lower() not in {"creation_time", "date", "com.apple.quicktime.creationdate"}
                    and not _STATS.fullmatch(name)}
            if remux and container:
                # The muxer writes its own identity and compatibility brands.
                for name in ("encoder", "ENCODER", "compatible_brands", "minor_version"):
                    tags.pop(name, None)
            if tags:
                result[k] = tags
            continue
        if k in {"r_frame_rate", "avg_frame_rate", "time_base", "sample_aspect_ratio", "display_aspect_ratio"}:
            try:
                value = str(Fraction(str(value).replace(":", "/")))
            except (ValueError, ZeroDivisionError):
                pass
        result[k] = value
    return result


def _changes(left, right, label):
    if left == right:
        return
    if isinstance(left, dict) and isinstance(right, dict):
        for key in sorted(left.keys() | right.keys()):
            name = _LABELS.get(key, key)
            a, b = left.get(key, "〈缺失〉"), right.get(key, "〈缺失〉")
            yield from _changes(a, b, f"{label} / {name}")
    elif isinstance(left, list) and isinstance(right, list):
        if len(left) != len(right):
            yield f"{label} / 数量　{len(left)} → {len(right)}"
        for i, (a, b) in enumerate(zip_longest(left, right, fillvalue={}), 1):
            yield from _changes(a, b, f"{label} [{i}]")
    else:
        def show(value):
            return json.dumps(value, ensure_ascii=False, sort_keys=True)[:320]
        for record in (left, right):
            if isinstance(record, list) and any(isinstance(v, dict) and "rotation" in v for v in record):
                label += " / 旋转角度"
                break
        yield f"{label}　{show(left)} → {show(right)}"


def _spec(info, remux):
    result = {
        "扩展名": info.suffix,
        "封装": info.format_name,
        "容器": _fields(info.raw.get("format", {}), container=True, remux=remux),
        "轨道总数": len(info.streams),
        "音轨数量": len(info.audios),
    }
    for i, stream in enumerate(info.streams):
        result[f"轨道 #{i}"] = _fields(stream, remux=remux)
    result["章节引用轨道"] = sorted(info.raw.get("merge_chapter_streams", ()))
    result["其他规格"] = {k: v for k, v in info.raw.items() if k not in {
        "format", "streams", "chapters", "source_fingerprint", "probe_wall_seconds",
        "merge_chapter_streams", "programs", "stream_groups", "video_frame_side_data", "merge_frames",
    }}
    for key, label in (("programs", "节目"), ("stream_groups", "轨道组"),
                       ("video_frame_side_data", "视频帧附加信息"), ("merge_frames", "全片帧规格")):
        if info.raw.get(key):
            result[label] = info.raw[key]
    return result


def differences(first: MediaInfo, other: MediaInfo, *, remux=False) -> list[str]:
    """Input comparisons are strict. Only output checks may ignore new muxer tags."""
    return list(_changes(_spec(first, remux), _spec(other, remux), "规格"))
