"""Retiming in playback time, with packet copying whenever the frame cap permits."""
from __future__ import annotations

from contextlib import closing
import copy
from fractions import Fraction
import heapq
import itertools
import math
from pathlib import Path
import re
import tempfile

from . import engine
from .isobmff import chapter_stream_indices
from .matroska import preserve_container_hdr
from .media import COMPLEX_VIDEO_METADATA, finite_number, probe
from .planner import Plan, Settings, positive_ratio
from .splitter import _escape


def _rate(stream):
    for key in ("avg_frame_rate", "r_frame_rate"):
        try:
            return positive_ratio(stream.get(key), "帧率")
        except ValueError:
            pass
    return None


def _is_picture(stream):
    return stream.get("codec_type") == "video" and not stream.get("disposition", {}).get("attached_pic")


def _origin(info):
    # A negative format start commonly represents codec pre-roll. Keep zero
    # (the first visible picture and chapter) fixed rather than promoting
    # pre-roll into a new leading gap in every track.
    return max(0., finite_number(info.raw.get("format", {}).get("start_time")))


def _needs_cap(info, stream, speed, cap, cancel, percent):
    if cap is None or not _is_picture(stream):
        return False
    index = stream["index"]
    limit = float(speed / cap)
    tick = float(Fraction(stream["time_base"]))
    nominal = _rate(stream)
    # CFR recordings on millisecond clocks alternate short/long intervals.
    # If their declared rate itself exceeds the cap, it always binds.
    if nominal and nominal * speed > cap:
        return True
    minimum = limit - min(tick, limit * .2) - 0.000001
    times = info.packet_index.get("timestamps") if index == info.video["index"] else None
    if times is not None and len(times):
        return any(b - a < minimum for a, b in zip(times, itertools.islice(times, 1, None)))
    # Long files can outgrow the in-memory PTS index. Inspect packets rather
    # than using average FPS as a guess at the fastest section of a VFR track.
    with closing(_packet_rows(info, index, cancel, percent, False)) as rows:
        heap, previous = [], None
        for row in rows:
            heapq.heappush(heap, float(row["pts_time"]))
            if len(heap) > 256:
                stamp = heapq.heappop(heap)
                if previous is not None and stamp - previous < minimum:
                    return True
                previous = stamp
        for stamp in sorted(heap):
            if previous is not None and stamp - previous < minimum:
                return True
            previous = stamp
    return False


def _chapter_file(info, folder, speed):
    chapters = copy.deepcopy(info.raw.get("chapters", []))
    if not chapters:
        return None, chapters
    # FFmpeg's chapter API uses the playback timeline even when the media
    # streams have a nonzero format start; preserve their relation to time zero.
    lines = [";FFMETADATA1"]
    for ch in chapters:
        lines.extend(("[CHAPTER]", "TIMEBASE=1/1000000"))
        for field in ("start", "end"):
            stamp = Fraction(ch[field]) * Fraction(ch["time_base"]) / speed
            ticks = round(stamp * 1_000_000)
            ch[field + "_time"] = str(ticks / 1_000_000)
            lines.append(f"{field.upper()}={ticks}")
        lines.extend(f"{_escape(k)}={_escape(v)}" for k, v in ch.get("tags", {}).items())
    path = folder / "chapters.ffmeta"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path, chapters


def _subtitle_check(info, streams, cancel, percent):
    # Plain text cues carry timing in their container. Some subtitle codecs
    # can additionally carry timed commands inside each individual packet.
    supported = {"mov_text", "ass", "ssa", "subrip", "webvtt", "text"}
    inspect = []
    for s in streams:
        if s["codec_type"] == "data":
            raise RuntimeError("该数据轨可能包含独立时码，暂不能安全变速。")
        if s["codec_type"] != "subtitle":
            continue
        codec = s["codec_name"]
        if codec not in supported:
            raise RuntimeError(f"字幕 {codec} 尚无可靠的内部时间变换，无法保证字幕同步。")
        if codec in ("mov_text", "ass", "ssa", "webvtt"):
            inspect.append(s)
    for s in inspect:
        command = [engine._tool("ffprobe"), "-v", "error", "-select_streams", str(s["index"]),
                   "-show_packets", "-show_data", "-show_entries", "packet=data",
                   "-of", "compact=p=0:nk=0", info.path]
        for line in engine._lines(command, cancel, percent):
            if "data=" not in line:
                continue
            # Compact writer embeds escaped newlines in the FFprobe hex dump.
            chunks = re.findall(r"(?:^|\\n)[0-9a-fA-F]+: ((?:[0-9a-fA-F]{2,4} ?){1,8})", line)
            raw = bytes.fromhex(" ".join(chunks))
            if s["codec_name"] == "mov_text":
                pos = 2 + int.from_bytes(raw[:2], "big")
                if len(raw) < 2 or pos > len(raw):
                    raise RuntimeError("无法解析 MP4 字幕，不能确认其内部时间。")
                while pos < len(raw):
                    length = int.from_bytes(raw[pos:pos + 4], "big")
                    if length < 8 or pos + length > len(raw) or raw[pos + 4:pos + 8] not in {
                            b"styl", b"hlit", b"hclr", b"href", b"tbox", b"blnk", b"frcd"}:
                        raise RuntimeError("MP4 字幕含卡拉 OK、滚动或未知时间指令，暂不支持变速。")
                    pos += length
            elif s["codec_name"] in ("ass", "ssa"):
                if re.search(rb"\\(?:[kK](?:[fo t])?\d|t\s*\(|fad(?:e)?\s*\(|move\s*\()", raw, re.I):
                    raise RuntimeError("ASS 字幕含逐字、移动或动画时间，暂不支持其变速。")
            elif re.search(rb"<(?:\d+:)?\d\d:\d\d\.\d{3}>", raw):
                raise RuntimeError("WebVTT 含逐字时间戳，暂不支持其变速。")


def _audio_duration(stream):
    duration = finite_number(stream.get("duration"))
    if duration > 0:
        return duration
    # Matroska's DURATION tag gives the absolute track end timestamp.
    match = re.fullmatch(r"(\d+):(\d+):([\d.]+)", stream.get("tags", {}).get("DURATION", ""))
    if match:
        end = 3600 * int(match[1]) + 60 * int(match[2]) + float(match[3])
        return max(0., end - finite_number(stream.get("start_time")))
    return 0.


def _audio_options(info, stream, slot, speed, pitch, audio_engine="atempo"):
    codec = stream["codec_name"]
    encoder = {"opus": "libopus", "mp3": "libmp3lame", "vorbis": "libvorbis"}.get(codec, codec)
    sr = int(stream["sample_rate"])
    duration = _audio_duration(stream)
    if duration:
        samples = round(duration * sr / float(speed))
        if not 1 <= samples < 2**63:
            raise ValueError("此倍速超出音轨可表示的采样范围。")
    filters = ["asetpts=PTS-STARTPTS", "aresample=async=1:first_pts=0"]
    if pitch:
        shifted = round(sr * speed)
        if not 1 <= shifted < 2**31:
            raise ValueError("此倍速超出 FFmpeg 可表示的变调采样率。")
        filters += [f"asetrate={shifted}", f"aresample={sr}"]
        # asetrate takes integers; preserve the requested tempo for arbitrary fractions.
        remaining = float(speed * sr / shifted)
    else:
        remaining = float(speed)
    if remaining != 1:
        count = max(1, math.ceil(abs(math.log2(remaining))))
        step = min(2, max(.5, remaining ** (1 / count)))
        # Split ratios outside [0.5, 2] for both backends. Leave the pitch-following
        # path alone, including its correction for integer sample rates.
        if not pitch and audio_engine == "rubberband":
            filters += [f"rubberband=tempo={step:.17g}:pitch=1:pitchq=quality:channels=together"] * count
        else:
            filters += [f"atempo={step:.17g}"] * count
    if duration:
        filters += [f"apad=whole_len={samples}", f"atrim=end_sample={samples}"]
    start = (finite_number(stream.get("start_time")) - _origin(info)) / float(speed)
    filters += [f"asetpts=N/SR/TB+({start:.15g})/TB"]
    opts = [f"-c:{slot}", encoder, f"-filter:{slot}", ",".join(filters), f"-ar:{slot}", str(sr)]
    if codec in {"aac", "mp3", "ac3", "eac3", "opus", "vorbis", "mp2"}:
        bitrate = int(finite_number(stream.get("bit_rate")))
        if not bitrate and duration and info.stream_bytes(stream):
            bitrate = round(8 * info.stream_bytes(stream) / duration)
        if bitrate:
            opts += [f"-b:{slot}", str(bitrate)]
    return opts


def _cap_options(info, stream, slot, speed, cap):
    codec = stream["codec_name"]
    if (info.packet_index.get("error") == "发现未支持的视频附加元数据" or
            any(word in str(info.side_data).lower() for word in COMPLEX_VIDEO_METADATA)):
        raise ValueError("当前动态 HDR／立体元数据无法在抽帧重编码时可靠保留。")
    # Use source timestamps for VFR. select drops frames, never generates
    # duplicates to fill sparse intervals. A cap at/above the peak is bypassed.
    cap_text = f"{cap.numerator}/{cap.denominator}"
    # Place the first picture from each occupied output time slot on its
    # slot boundary; entirely empty slots stay empty. This keeps VFR gaps
    # without a greedy step drifting at 120→90 or on millisecond MKV clocks.
    raw_tick = float(Fraction(stream["time_base"]) / speed)
    eps = min(.49, raw_tick * float(cap) / 2 + .0000011 * float(cap))
    grid = f"floor((t-start_t)*({cap_text})+{eps:.16g})"
    previous = f"floor((prev_selected_t-start_t)*({cap_text})+{eps:.16g})"
    expr = f"select='isnan(prev_selected_t)+gt({grid},{previous})'"
    place = f"setpts='STARTPTS+round(floor((T-STARTT)*({cap_text})+{eps:.16g})/(({cap_text})*TB))'"
    # Each selected frame covers one output slot. Relying on the encoder
    # to guess this interval can produce a zero-duration final MP4 sample
    # that decoders discard at the track's edit-list end.
    slot_timing = f"setts=pts=PTS:dts=DTS:duration=round(1/(({cap_text})*TB))"
    options = [f"-filter:{slot}", f"settb=1/1000000,setpts=round(PTS/({speed})),{expr},{place}",
               f"-fps_mode:{slot}", "passthrough", f"-enc_time_base:{slot}", "filter",
               f"-pix_fmt:{slot}", "+" + stream["pix_fmt"], f"-bsf:{slot}", slot_timing]
    hdr = engine._hdr_params(info)
    if hdr and (codec != "hevc" or stream["index"] != info.video["index"]):
        raise ValueError("限帧时当前仅支持保留主 HEVC 视频的 HDR10 静态元数据。")
    if codec == "h264":
        options += [f"-c:{slot}", "libx264", f"-preset:{slot}", "medium", f"-qp:{slot}", "0"]
    elif codec == "hevc":
        options += [f"-c:{slot}", "libx265", f"-preset:{slot}", "medium",
                    f"-x265-params:{slot}", ":".join(["lossless=1", "log-level=error", *hdr])]
    elif codec == "av1":
        options += [f"-c:{slot}", "libaom-av1", f"-cpu-used:{slot}", "6", f"-crf:{slot}", "0", f"-b:{slot}", "0"]
    elif codec == "vp9":
        options += [f"-c:{slot}", "libvpx-vp9", f"-lossless:{slot}", "1", f"-b:{slot}", "0"]
    elif codec == "ffv1":
        options += [f"-c:{slot}", "ffv1"]
    else:
        raise ValueError(f"超出指定帧率上限，暂不支持以原编码 {codec} 无损重编所选帧。")
    for key, flag in [("color_space", "colorspace"), ("color_range", "color_range"),
                      ("color_transfer", "color_trc"), ("color_primaries", "color_primaries"),
                      ("chroma_location", "chroma_sample_location")]:
        if stream.get(key) not in (None, "unknown", "unspecified", "reserved"):
            options += [f"-{flag}:{slot}", stream[key]]
    return options


def _packet_rows(info, index, cancel, percent, hashes):
    command = [engine._tool("ffprobe"), "-v", "error", "-select_streams", str(index), "-show_packets",
               "-show_entries", "packet=pts_time,duration_time,data_hash:packet_side_data=", "-of", "compact=p=0:nk=0"]
    if hashes:
        command += ["-show_data_hash", "sha256"]
    for line in engine._lines(command + [info.path], cancel, percent):
        fields = dict(v.split("=", 1) for v in line.split("|") if "=" in v)
        if "pts_time" in fields:
            yield fields


def _verify(info, out, streams, chapters, speed, cap, limited, cancel, percent):
    original = copy.copy(info)
    original.raw = dict(info.raw, chapters=chapters)
    original.streams = [dict(s) for s in streams]
    origin = _origin(info)
    for stream in original.streams:
        if "start_time" in stream:
            stream["start_time"] = str((float(stream["start_time"]) - origin) / float(speed))
    original.duration = info.duration / float(speed)
    actual = copy.copy(out)
    excluded = chapter_stream_indices(out)
    actual.streams = [s for s in out.streams if s["index"] not in excluded]
    actions = [{"index": a["index"], "codec": "copy" if speed == 1 else a["codec_name"]}
               for a in original.audios]
    plan = Plan(original, Settings(), original.video["codec_name"], 0, actions, [], None, 0, [], [], 0, info.suffix)
    failures = engine.verify_properties(plan, actual)
    if failures:
        raise RuntimeError("倍速输出规格校验失败：" + "；".join(failures))
    packet_counts, frame_counts = {}, {}
    for source, result in zip(streams, actual.streams):
        i = source["index"]
        kind = source["codec_type"]
        if kind == "attachment":
            if source.get("extradata_hash") != result.get("extradata_hash"):
                raise RuntimeError("附件内容校验失败。")
            continue
        if kind == "audio" and speed != 1:
            old, new = _audio_duration(source), _audio_duration(result)
            if old and new and abs(new - old / float(speed)) > max(.09, 4096 / int(source["sample_rate"])):
                raise RuntimeError(f"音轨 {i} 时长与倍速不符。")
            continue
        if kind not in ("video", "audio", "subtitle"):
            continue
        tol = max(.000002, float(Fraction(result["time_base"]))) + .000002
        if i in limited:
            frame_counts[str(i)] = _check_cap(out, result, cap, tol, cancel, percent)
            continue
        n = 0
        pending = []
        previous = None
        def verify_order(pair):
            nonlocal previous
            if previous:
                if pair[0] < previous[0]:
                    raise RuntimeError("视频时间戳重排超出可验证范围。")
                if pair[0] > previous[0] and pair[1] <= previous[1]:
                    raise RuntimeError("变速后的不同原帧落在同一播放时刻。请降低倍速，或先使用更细时间基的兼容 MP4 源文件。")
            previous = pair
        with closing(_packet_rows(info, i, cancel, percent, True)) as src, closing(
                _packet_rows(out, result["index"], cancel, percent, True)) as dst:
            for a, b in itertools.zip_longest(src, dst):
                if a is None or b is None or not a.get("data_hash") or a["data_hash"] != b.get("data_hash"):
                    raise RuntimeError(f"流 {i} 第 {n + 1} 包的原始内容或包数量改变。")
                if not source.get("disposition", {}).get("attached_pic"):
                    expected = (float(a["pts_time"]) - origin) / float(speed)
                    if abs(float(b["pts_time"]) - expected) > tol:
                        raise RuntimeError(f"流 {i} 第 {n + 1} 包的变速时间戳不符：预期 {expected:.6f}，输出 {b['pts_time']}。")
                if _is_picture(source):
                    heapq.heappush(pending, (float(a["pts_time"]), float(b["pts_time"])))
                    if len(pending) > 256:
                        verify_order(heapq.heappop(pending))
                if kind == "subtitle":
                    for row in (a, b):
                        if not math.isfinite(finite_number(row.get("duration_time"), math.nan)):
                            raise RuntimeError(f"字幕 {i} 缺少可验证的结束时间。")
                    if abs(float(b["duration_time"]) - float(a["duration_time"]) / float(speed)) > tol:
                        raise RuntimeError(f"字幕 {i} 第 {n + 1} 条结束时间未按倍速对齐。")
                n += 1
        for pair in sorted(pending):
            verify_order(pair)
        if _is_picture(source) and not n:
            raise RuntimeError(f"视频轨 {i} 没有可验证的画面。")
        packet_counts[str(i)] = n
    return {"properties": True, "packet_counts_verified": packet_counts,
            "decoded_frame_counts": frame_counts, "chapters": len(chapters)}


def _check_cap(out, stream, cap, tolerance, cancel, percent):
    # Encoders may emit B frames in decode order. Verify actual presentation
    # intervals from decoded frame timestamps, not the rounded nominal rate.
    prev = None
    count = 0
    for timestamp in engine._timestamps(out.path, stream["index"], cancel, percent):
        if prev is not None and timestamp - prev < float(1 / cap) - tolerance:
            raise RuntimeError("限帧成品出现超出上限的相邻画面。")
        prev = timestamp
        count += 1
    if not count:
        raise RuntimeError("限帧成品没有可解码的视频帧。")
    return count


def retime_media(info, destination, speed, *, max_fps=None, change_pitch=False, audio_engine="atempo",
                 progress=lambda fraction, message: None, cancel=None, percent=100, telemetry=None):
    """Create and verify a private candidate in the source container; caller publishes it."""
    speed = positive_ratio(speed, "倍速")
    cap = positive_ratio(max_fps, "帧率上限") if max_fps else None
    destination = Path(destination)
    if destination.suffix.lower() != info.suffix or destination.exists():
        raise ValueError("倍速候选文件需要新的路径，并使用原视频封装。")
    excluded = chapter_stream_indices(info)
    streams = [s for s in info.streams if s["index"] not in excluded]
    limited = {s["index"] for s in streams if _needs_cap(info, s, speed, cap, cancel, percent)}
    if audio_engine not in {"atempo", "rubberband"}:
        raise ValueError("未知的音频变速引擎。")
    active_engine = ("copy" if speed == 1 or not info.audios else
                     "asetrate" if change_pitch else audio_engine)
    if active_engine == "rubberband":
        engine.require_media_filter("rubberband", cancel)
    report = {"speed": str(speed), "source_duration": info.duration, "video_copy": not limited,
              "audio_engine": active_engine,
              "audio_mode": "copy" if speed == 1 else "follow_speed" if change_pitch else "preserve_pitch",
              "max_fps": str(cap) if cap else None, "streams": [s["index"] for s in streams]}
    if speed == 1 and not limited:
        with open(info.path, "rb") as src, destination.open("xb") as dst:
            while block := src.read(1024 * 1024):
                engine._check_cancel(cancel)
                dst.write(block)
        return dict(report, output_duration=info.duration, checks={"identical_file": True})
    _subtitle_check(info, streams, cancel, percent)
    with tempfile.TemporaryDirectory(dir=destination.parent, prefix="retime-meta-") as temp:
        metadata, chapters = _chapter_file(info, Path(temp), speed)
        input_options = ["-itsoffset", f"{-_origin(info):.12g}", "-noautorotate", "-i", info.path]
        command = [engine._tool("ffmpeg"), "-hide_banner", "-nostdin", "-n", "-v", "warning",
                   "-xerror", "-progress", "pipe:1", "-nostats", "-copyts", *input_options]
        audio_input = 0
        if speed != 1 and info.audios:
            # Audio stretching needs future samples before it emits packets.
            # Its demuxer must be able to advance independently of the copied
            # video's bounded queue, especially with sparse subtitle packets.
            # A second input reads the same source; no media is staged on disk.
            audio_input = 1
            command += input_options
        if metadata:
            command += ["-f", "ffmetadata", "-i", str(metadata)]
        for stream in streams:
            source = audio_input if stream["codec_type"] == "audio" else 0
            command += ["-map", f"{source}:{stream['index']}"]
        command += ["-c", "copy", "-copytb", "1", "-map_metadata", "0", "-map_chapters", str(1 + audio_input) if metadata else "-1",
                    "-avoid_negative_ts", "disabled"]
        factor = f"({speed.numerator}/{speed.denominator})"
        setts = f"setts=pts=round(PTS/{factor}):dts=round(DTS/{factor}):duration=round(DURATION/{factor})"
        copied_video = set()
        video_ordinal = 0
        for slot, stream in enumerate(streams):
            i = stream["index"]
            kind = stream["codec_type"]
            disposition = "+".join(k for k, v in stream.get("disposition", {}).items() if v)
            command += [f"-map_metadata:s:{slot}", f"0:s:{i}", f"-disposition:{slot}", disposition or "0"]
            if i in limited:
                command += _cap_options(info, stream, slot, speed, cap)
            elif _is_picture(stream) or kind == "subtitle":
                timing = setts
                if _is_picture(stream) and info.suffix in {".mp4", ".m4v", ".mov"} and _rate(stream):
                    # Some demuxed AVC packets have no duration. The MOV muxer
                    # otherwise fills the final sample with the *old* frame duration.
                    fps = _rate(stream)
                    nominal = f"1/(({fps})*TB)"
                    duration = f"round(if(gt(DURATION\\,0)\\,DURATION\\,{nominal})/{factor})"
                    timing = f"setts=pts=round(PTS/{factor}):dts=round(DTS/{factor}):duration={duration}"
                command += [f"-bsf:{slot}", timing]
                if _is_picture(stream):
                    copied_video.add(video_ordinal)
            elif kind == "audio" and speed != 1:
                command += _audio_options(info, stream, slot, speed, change_pitch, audio_engine)
            if kind == "video":
                video_ordinal += 1
        if info.suffix in (".mp4", ".mov", ".m4v"):
            command += ["-movie_timescale", "1000000", "-movflags", "+use_metadata_tags"]
        command.append(str(destination))
        engine.log_command(progress, "播放速度与音高", command)
        engine._run_encode(command, info.duration / float(speed), progress, cancel, percent, None,
                           "变速 · 处理时间轴和音轨", telemetry, info.packet_counts.get(info.video["index"]))
    if info.suffix in (".mkv", ".webm") and copied_video:
        from .matroska import scale_default_durations
        scale_default_durations(destination, speed, copied_video)
    preserve_container_hdr(info.path, destination)
    progress(.98, "校验变速后的画面、音轨、字幕与章节…")
    out = probe(destination, ffprobe=engine._tool("ffprobe"), exact=False, cancel=cancel)
    checks = _verify(info, out, streams, chapters, speed, cap, limited, cancel, percent)
    primary = str(info.video["index"])
    return dict(report, output_duration=out.duration, checks=checks,
                frames_verified=checks["decoded_frame_counts"].get(primary),
                packets_verified=checks["packet_counts_verified"].get(primary))
