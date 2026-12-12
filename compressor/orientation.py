"""Rotate or reflect a displayed picture without changing its playback clock."""
from __future__ import annotations

import copy
from contextlib import closing
from fractions import Fraction
import hashlib
import itertools
from pathlib import Path
import re
import struct

from . import engine
from .matroska import preserve_container_hdr
from .media import COMPLEX_VIDEO_METADATA, finite_number, probe
from .planner import Plan, Settings


# QuickTime transforms use row vectors. Multiplication on the right applies
# an operation to the current display, including any reflection already there.
IDENTITY = (1, 0, 0, 1)
ROTATIONS = {
    0: IDENTITY, 90: (0, 1, -1, 0), 180: (-1, 0, 0, -1), 270: (0, -1, 1, 0),
}
MIRRORS = {"none": IDENTITY, "horizontal": (-1, 0, 0, 1), "vertical": (1, 0, 0, -1)}
FILTERS = {
    IDENTITY: "null", ROTATIONS[90]: "transpose=clock", ROTATIONS[180]: "hflip,vflip",
    ROTATIONS[270]: "transpose=cclock", MIRRORS["horizontal"]: "hflip",
    MIRRORS["vertical"]: "vflip", (0, 1, 1, 0): "transpose=clock,hflip",
    (0, -1, -1, 0): "transpose=cclock,hflip",
}
QUICKTIME = {".mp4", ".m4v", ".mov"}
ENCODERS = {"h264": "libx264", "hevc": "libx265", "av1": "libaom-av1",
            "vp9": "libvpx-vp9", "ffv1": "ffv1"}


def _compose(first, second):
    a, b, c, d = first
    e, f, g, h = second
    return a * e + b * g, a * f + b * h, c * e + d * g, c * f + d * h


def _linear(values):
    if (len(values) == 9 and values[2] == values[5] == 0 and values[8] == 1 << 30
            and all(values[k] % 65536 == 0 for k in (0, 1, 3, 4))):
        mat = tuple(values[k] // 65536 for k in (0, 1, 3, 4))
        if mat in FILTERS:
            return mat
    raise ValueError("源文件含倾斜、非直角旋转、缩放或透视显示矩阵，无法精确旋转。")


def _translation(matrix, w, h):
    a, b, c, d = matrix
    return -min(0, a * w) - min(0, c * h), -min(0, b * w) - min(0, d * h)


def _matrix_values(side):
    rows = [line.split(":", 1)[1] for line in side.get("displaymatrix", "").splitlines() if ":" in line]
    return tuple(int(n) for row in rows for n in row.split())


def _orientation(stream):
    for side in stream.get("side_data_list", []):
        if side.get("side_data_type", "").lower() == "display matrix":
            values = _matrix_values(side)
            orientation = _linear(values)
            if any(values[6:8]):
                sar = engine._fraction(stream.get("sample_aspect_ratio")) or 1
                w, h = stream["width"] * 65536, stream["height"] * 65536
                if values[6:8] not in (_translation(orientation, w, h), _translation(orientation, round(sar*w), h)):
                    raise ValueError("源文件包含自定义轨道平移，无法保证画面位置。")
            return orientation
    angle = Fraction(str(stream.get("tags", {}).get("rotate", 0)))
    if angle % 90:
        raise ValueError("源视频使用非直角旋转标记，无法精确旋转。")
    return ROTATIONS[int(-angle) % 360]


def _target(info, settings):
    angle, mirror = settings.orientation_rotation, settings.orientation_mirror
    if type(angle) is not int or angle not in ROTATIONS or mirror not in MIRRORS:
        raise ValueError("请选择 0°、90°、180°、270° 和有效镜像方向。")
    return _compose(_compose(_orientation(info.video), ROTATIONS[angle]), MIRRORS[mirror])


def geometry(info, settings):
    if not info.video:
        raise ValueError("源文件没有可旋转的视频轨。")
    method = settings.orientation_method
    if method not in {"pixels", "metadata"}:
        raise ValueError("请选择实际画面或显示标记。")
    if method == "metadata" and info.suffix not in QUICKTIME:
        raise ValueError("仅改显示标记支持 MP4、M4V 和 MOV；此文件请选择实际画面。")
    if info.suffix not in QUICKTIME | {".mkv", ".webm"}:
        raise ValueError("当前支持 MP4、M4V、MOV、MKV 和 WebM 封装。")
    if sum(s["codec_type"] == "video" and not s.get("disposition", {}).get("attached_pic")
           for s in info.streams) != 1:
        raise ValueError("当前旋转与镜像支持一条主视频轨，可保留封面、音轨和字幕。")
    original = _orientation(info.video)
    for side in info.raw.get("video_frame_side_data", []):
        if "displaymatrix" in side and _linear(_matrix_values(side)) != original:
            raise ValueError("源文件的帧内方向和轨道方向不一致，无法使用统一的旋转变换。")
    target = _target(info, settings)
    video = info.video
    w, h = video["width"], video["height"]
    if method == "pixels" and (target != IDENTITY or original != IDENTITY and info.suffix not in QUICKTIME):
        if video.get("codec_name") not in ENCODERS:
            raise ValueError(f"暂时无法以 {video.get('codec_name')} 进行可校验的无损旋转。")
        if video.get("field_order") not in (None, "unknown", "progressive"):
            raise ValueError("实体旋转暂不支持隔行视频，请使用兼容容器的显示标记。")
        if not target[0] and re.search("422|440|411|410", video.get("pix_fmt", "")):
            raise ValueError("此像素格式的水平与垂直色度采样不对称，无法在原像素格式下无损交换宽高。")
        if info.raw.get("frame_probe_warning") or info.packet_index.get("error") == "发现未支持的视频附加元数据":
            raise ValueError("检测到无法验证的视频附加元数据，无法保证实体旋转后的完整性。")
        if any(token in str(info.side_data).lower() for token in COMPLEX_VIDEO_METADATA):
            raise ValueError("动态 HDR、立体或球面视频的附加数据暂不支持实体旋转。")
    return (w, h) if target[0] else (h, w)


def _boxes(fp, start, stop):
    while start < stop:
        if stop - start < 8:
            raise ValueError("MP4/MOV 轨道目录不完整。")
        fp.seek(start)
        length, kind = struct.unpack(">I4s", fp.read(8))
        header = 8
        if length == 1:
            if stop - start < 16:
                raise ValueError("MP4/MOV 扩展长度不完整。")
            length, = struct.unpack(">Q", fp.read(8))
            header = 16
        elif length == 0:
            length = stop - start
        if not header <= length <= stop - start:
            raise ValueError("MP4/MOV 轨道范围无效。")
        yield kind, start + header, start + length
        start += length


def _track_header(fp, size, track_id):
    for kind, moov, end in _boxes(fp, 0, size):
        if kind != b"moov":
            continue
        for tag, trak, limit in _boxes(fp, moov, end):
            if tag != b"trak":
                continue
            for atom, body, stop in _boxes(fp, trak, limit):
                if atom != b"tkhd" or stop - body < 84:
                    continue
                fp.seek(body)
                version = fp.read(1)
                if version not in (b"\0", b"\1"):
                    continue
                offset = body + (40 if version == b"\0" else 52)
                if offset + 44 > stop:
                    continue
                fp.seek(body + (12 if version == b"\0" else 20))
                if struct.unpack(">I", fp.read(4))[0] == track_id:
                    fp.seek(offset)
                    return offset, struct.unpack(">9i2I", fp.read(44))
    raise ValueError("无法定位源文件主视频轨的 QuickTime 显示矩阵。")


def _movie_timescale(info):
    with open(info.path, "rb") as fp:
        for kind, moov, end in _boxes(fp, 0, info.size):
            if kind != b"moov":
                continue
            for kind, body, stop in _boxes(fp, moov, end):
                if kind != b"mvhd":
                    continue
                fp.seek(body)
                version = fp.read(1)
                offset = body + (20 if version == b"\1" else 12)
                if version in (b"\0", b"\1") and offset + 4 <= stop:
                    fp.seek(offset)
                    scale, = struct.unpack(">I", fp.read(4))
                    if 0 < scale <= 2**31 - 1:
                        return scale
    raise ValueError("无法读取源 MP4/MOV 的电影时间刻度。")


def _mov_timing(info, slot):
    # The sample table, the last displayed frame and the movie edit can end
    # at three different times for VFR video with B frames. Keep all three
    # when the lossless encoder emits packets entirely in display order.
    scale = 1_000_000
    options = []
    video = info.video
    first = info.packet_index.get("first_time")
    last = info.packet_index.get("last_pts_time")
    tail = info.packet_index.get("last_duration_time")
    rate = engine._fraction(video.get("avg_frame_rate"))
    count = info.packet_counts.get(video["index"])
    declared_count = video.get("nb_frames")
    complete = (not info.packet_index.get("error") and count
                and (declared_count in (None, "N/A") or str(declared_count) == str(count)))
    if complete and first is not None and last is not None and tail and rate and video.get("duration_ts") is not None:
        tb = Fraction(video["time_base"])
        span = round(last / tb) + round(tail / tb) - round(first / tb)
        track_ticks = int(video["duration_ts"])
        # In MOV the average frame rate is sample count divided by the total
        # decode duration, which can exceed the visible span after B reordering.
        sample_ticks = round(count / (rate * tb))
        if sample_ticks > span:
            lead = (sample_ticks - span) * tb
            dts = f"if(eq(N,0),min(DTS,PTS-round(({lead})/TB)),DTS)"
            options += [f"-bsf:{slot}", f"setts=pts=PTS:dts='{dts}':duration=DURATION"]
        if track_ticks != span and track_ticks != sample_ticks:
            # The input movie edit, rather than the sample table, determines
            # duration_ts. Keep its original rounding at the movie time scale.
            scale = _movie_timescale(info)
    return [*options, "-movie_timescale", str(scale)]


def _matrix_patch(info, target):
    with open(info.path, "rb") as fp:
        offset, header = _track_header(fp, info.size, int(str(info.video["id"]), 0))
    source = _linear(header[:9])
    if source != _orientation(info.video):
        raise ValueError("影片和轨道同时包含额外变换，无法单独修改轨道矩阵。")
    a, b, c, d = target
    x, y = 0, 0
    if header[6] or header[7]:
        # Some phone recordings anchor the transformed bounding box at (0,0).
        # Its width and height are already expressed in 16.16 presentation units.
        w, h = header[9:]
        if header[6:8] != _translation(source, w, h):
            raise ValueError("源文件包含自定义轨道平移，无法保证单独修改后的位置。")
        x, y = _translation(target, w, h)
    replacement = struct.pack(">9i", a * 65536, b * 65536, 0, c * 65536, d * 65536, 0, x, y, 1 << 30)
    return offset, replacement


def _copy(info, path, patch, progress, cancel):
    checksum = hashlib.sha256()
    pos = 0
    with open(info.path, "rb") as src, path.open("xb") as dst:
        while block := src.read(4 * 1024 * 1024):
            engine._check_cancel(cancel)
            if patch:
                offset, data = patch
                left, right = max(pos, offset), min(pos + len(block), offset + len(data))
                if left < right:
                    block = block[:left - pos] + data[left-offset:right-offset] + block[right - pos:]
            checksum.update(block)
            dst.write(block)
            pos += len(block)
            progress(.49 * pos / info.size, "复制原始码流和封装数据")
    verified = hashlib.sha256()
    pos = 0
    with path.open("rb") as fp:
        while block := fp.read(4 * 1024 * 1024):
            engine._check_cancel(cancel)
            verified.update(block)
            pos += len(block)
            progress(.49 + .49 * pos / info.size, "校验成品全部字节")
    if verified.digest() != checksum.digest() or pos != info.size:
        raise RuntimeError("复制的媒体内容校验失败。")


def _encoder_options(info, slot):
    codec = info.video["codec_name"]
    encoder = ENCODERS[codec]
    hdr = engine._hdr_params(info)
    if hdr and codec != "hevc":
        raise ValueError("带静态 HDR10 元数据的实体旋转目前支持 HEVC。")
    arguments = {"h264": [("preset", "medium"), ("qp", "0")],
                 "hevc": [("preset", "medium"), ("x265-params", ":".join(["lossless=1", "log-level=error", *hdr]))],
                 "av1": [("cpu-used", "6"), ("crf", "0"), ("b", "0")],
                 "vp9": [("lossless", "1"), ("b", "0")], "ffv1": []}
    opts = [f"-c:{slot}", encoder]
    for key, value in arguments[codec]:
        opts += [f"-{key}:{slot}", value]
    for key, flag in (("color_space", "colorspace"), ("color_range", "color_range"),
                      ("color_transfer", "color_trc"), ("color_primaries", "color_primaries"),
                      ("chroma_location", "chroma_sample_location")):
        if info.video.get(key) not in (None, "unknown", "unspecified", "reserved"):
            opts += [f"-{flag}:{slot}", info.video[key]]
    return encoder, opts


def _encode(info, dest, transform, settings, progress, cancel, telemetry):
    video = info.video
    streams = engine._media_streams(info)
    slot = next(i for i, s in enumerate(streams) if s["index"] == video["index"])
    cmd = [engine._tool("ffmpeg"), "-v", "warning", "-hide_banner", "-nostdin", "-n", "-xerror",
           "-progress", "pipe:1", "-nostats", "-copyts", "-noautorotate", f"-display_rotation:{video['index']}",
           "0", "-i", info.path]
    for stream in streams:
        cmd += ["-map", f"0:{stream['index']}"]
    cmd += ["-c", "copy", "-copytb", "1", "-map_metadata", "0", "-map_chapters", "0", "-avoid_negative_ts", "disabled"]
    for i, stream in enumerate(streams):
        disposition = "+".join(k for k, v in stream.get("disposition", {}).items() if v)
        cmd += [f"-map_metadata:s:{i}", f"0:s:{stream['index']}", f"-disposition:{i}", disposition or "0"]
    encoder, options = _encoder_options(info, slot)
    cmd += [*options, f"-filter:{slot}", FILTERS[transform], f"-fps_mode:{slot}", "passthrough",
            f"-enc_time_base:{slot}", "demux", f"-pix_fmt:{slot}", "+" + video["pix_fmt"]]
    if info.suffix in QUICKTIME:
        # mov_text extradata already includes its original sample-entry boxes.
        # A generated second btrt box changes the copied subtitle description.
        cmd += ["-movflags", "+faststart+use_metadata_tags", "-write_btrt", "0", *_mov_timing(info, slot)]
        if video.get("codec_tag_string") in ("hvc1", "hev1", "avc1", "av01"):
            cmd += [f"-tag:{slot}", video["codec_tag_string"]]
    cmd.append(str(dest))
    from .orientation_hw import encoding_command
    cmd, encoder = encoding_command(info, cmd, slot, settings, cancel, progress, encoder)
    engine.log_command(progress, "旋转与镜像", cmd)
    engine._run_encode(cmd, info.duration, lambda f, s: progress(.65 * f, s), cancel, settings.resource_percent,
                       None, "旋转与镜像 · 实体画面", telemetry, info.packet_counts.get(video["index"]))
    preserve_container_hdr(info.path, dest)
    return encoder


def _frames(info, transform, cancel, percent):
    # A raw-video hash covers all planes at the original bit depth. Use the
    # demuxer's time base so VFR and high-rate samples retain their own PTS.
    cmd = [engine._tool("ffmpeg"), "-nostdin", "-v", "error", "-xerror", "-copyts", "-noautorotate",
           "-i", info.path, "-map", f"0:{info.video['index']}", "-vf", FILTERS[transform],
           "-fps_mode", "passthrough", "-enc_time_base", "demux", "-pix_fmt", "+" + info.video["pix_fmt"],
           "-c:v", "rawvideo", "-f", "framehash", "-hash", "sha256", "-"]
    timebase = None
    for line in engine._lines(cmd, cancel, percent):
        if line.startswith("#tb 0:"):
            timebase = Fraction(line.split(":", 1)[1].strip())
        elif line and not line.startswith("#"):
            if timebase is None:
                raise RuntimeError("像素校验缺少视频时间基。")
            _, _, pts, duration, size, digest = line.split(",")
            yield int(pts) * timebase, int(duration) * timebase, int(size), digest.strip()


def _validate(info, out, transform, settings, progress, cancel):
    expected = copy.copy(info)
    expected.streams = [dict(s) for s in engine._media_streams(info)]
    # Positive start times in some Matroska duration fields include the origin.
    expected.duration = finite_number(info.raw.get("format", {}).get("duration"), info.duration)
    video = expected.video
    video["width"], video["height"] = geometry(info, settings)
    sar = engine._fraction(video.get("sample_aspect_ratio"))
    if sar and not transform[0]:
        video["sample_aspect_ratio"] = str(1 / sar)
    video["side_data_list"] = [s for s in video.get("side_data_list", []) if s.get("side_data_type") != "Display Matrix"]
    video["tags"] = {k: v for k, v in video.get("tags", {}).items() if k != "rotate"}
    plan = Plan(expected, Settings(), video["codec_name"], 0, [{"index": a["index"], "codec": "copy"} for a in expected.audios],
                [], None, 0, [], [], 0, info.suffix)
    errors = engine.verify_properties(plan, out)
    if errors or _orientation(out.video) != IDENTITY:
        raise RuntimeError("旋转成品规格校验失败：" + "；".join(errors or ["残留显示变换"]))
    percent = settings.resource_percent
    frames = 0
    tolerance = max(Fraction(info.video["time_base"]), Fraction(out.video["time_base"]))
    total = max(1, info.packet_counts.get(video["index"], 0))
    with closing(_frames(info, transform, cancel, percent)) as src, closing(_frames(out, IDENTITY, cancel, percent)) as dst:
        for i, (a, b) in enumerate(itertools.zip_longest(src, dst), 1):
            if a is None or b is None or a[2:] != b[2:] or abs(a[0] - b[0]) > tolerance:
                raise RuntimeError(f"第 {i} 帧的时间戳或旋转后的解码像素校验失败。")
            frames += 1
            if i == 1 or i % 256 == 0:
                progress(.65 + .27 * min(1, i / total), f"逐帧校验旋转画面 · {i:,} 帧")
    if not frames:
        raise RuntimeError("没有可校验的画面。")
    # For VFR the next displayed PTS determines each interval. A decoder may
    # report a nominal frame duration or the gap to that next PTS after lossless
    # re-encoding. The final frame has no successor, so check its end explicitly.
    if abs((a[0] + a[1]) - (b[0] + b[1])) > tolerance:
        raise RuntimeError("旋转后最后一帧的播放结束时间发生改变。")
    if info.suffix in QUICKTIME and all(s.get("duration_ts") is not None for s in (video, out.video)):
        before = int(video["duration_ts"]) * Fraction(video["time_base"])
        after = int(out.video["duration_ts"]) * Fraction(out.video["time_base"])
        if abs(after - before) > tolerance:
            raise RuntimeError("旋转后的视频轨道时长发生改变。")
    progress(.93, "校验原音轨、字幕、章节和其他保留轨道")
    from .retime import _packet_rows
    counts = {}
    for original, result in zip(engine._media_streams(info), engine._media_streams(out)):
        if original["index"] == video["index"]:
            continue
        if original.get("extradata_hash") != result.get("extradata_hash"):
            raise RuntimeError(f"流 {original['index']} 的附加数据改变。")
        if original["codec_type"] == "attachment":
            continue
        index = original["index"]
        tolerance_s = max(float(Fraction(original["time_base"])), float(Fraction(result["time_base"]))) + .000002
        n = 0
        with closing(_packet_rows(info, index, cancel, percent, True)) as src, closing(
                _packet_rows(out, result["index"], cancel, percent, True)) as dst:
            for a, b in itertools.zip_longest(src, dst):
                if not a or not b or not a.get("data_hash") or a["data_hash"] != b.get("data_hash"):
                    raise RuntimeError(f"保留轨道 {index} 的包数量或内容改变。")
                for field in ("pts_time", "duration_time"):
                    x, y = a.get(field, "N/A"), b.get(field, "N/A")
                    if x != y and ("N/A" in (x, y) or abs(float(x) - float(y)) > tolerance_s):
                        raise RuntimeError(f"保留轨道 {index} 的播放时间改变。")
                n += 1
        if info.exact_sizes and n != info.packet_counts.get(index, 0):
            raise RuntimeError(f"保留轨道 {index} 的数据包缺少可比较的时间戳。")
        counts[str(index)] = n
    return frames, counts


def orient_media(info, destination, settings, progress, cancel, telemetry=None):
    """Create a verified private candidate. Publication belongs to the job layer."""
    dest = Path(destination)
    if dest.exists() or dest.suffix.lower() != info.suffix:
        raise ValueError("旋转与镜像需要同封装的新文件。")
    size = geometry(info, settings)
    target = _target(info, settings)
    original = _orientation(info.video)
    tagged = settings.orientation_method == "metadata"
    copy_video = tagged or target == IDENTITY and (original == IDENTITY or info.suffix in QUICKTIME)
    frames = packets = None
    if copy_video:
        patch = _matrix_patch(info, target) if target != original else None
        _copy(info, dest, patch, progress, cancel)
        out = probe(dest, ffprobe=engine._tool("ffprobe"), exact=False, cancel=cancel)
        if _orientation(out.video) != target:
            raise RuntimeError("显示矩阵与所选方向不一致。")
        encoder = "copy"
        checks = {"properties": True, "file_bytes_verified": True, "changed_field": "tkhd.matrix" if patch else None}
        packets = info.packet_counts.get(info.video["index"])
    else:
        encoder = _encode(info, dest, target, settings, progress, cancel, telemetry)
        out = probe(dest, ffprobe=engine._tool("ffprobe"), exact=False, cancel=cancel)
        frames, counts = _validate(info, out, target, settings, progress, cancel)
        checks = {"properties": True, "transformed_pixels": True, "timestamps": True, "copied_packets": counts}
    return {"method": settings.orientation_method, "rotation": settings.orientation_rotation,
            "mirror": settings.orientation_mirror, "display_dimensions": list(size),
            "encoded_dimensions": [out.video["width"], out.video["height"]], "encoder": encoder,
            "video_copy": copy_video, "checks": checks, "frames_verified": frames, "packets_verified": packets}
