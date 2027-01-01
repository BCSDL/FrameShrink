"""Full-stream checks. Use the native verifier for supported MKV or do the entire FFprobe pass."""
from collections import defaultdict
from contextlib import closing
from itertools import chain
import math
import re
import struct
import tempfile
import time
from xml.etree.ElementTree import XMLPullParser

from . import engine as e
from .media import finite_number

# Per-packet presentation time, duration, and boundary exception flags. The payload
# hashes are compared in stream order, not mux interleave order.
_PACKET = struct.Struct("<ddB32s")
_TICK = .0021
_FRAME = struct.Struct("<d")
_ENTRIES = (
    "packet=stream_index,pts_time,duration_time,flags,data_hash:"
    "packet_side_data=side_data_type,skip_samples,discard_padding:"
    "frame=stream_index,media_type,pts_time,width,height,pix_fmt,color_range,color_space,"
    "color_primaries,color_transfer,chroma_location,sample_aspect_ratio,interlaced_frame,"
    "top_field_first,sample_fmt,sample_rate,channels,channel_layout,crop_top,crop_bottom,crop_left,crop_right:"
    "frame_side_data"
)


class PacketCheck:
    def __init__(self, stack):
        self.stack = stack
        self.logs = {}
        self.reading = False

    def begin_output(self):
        self.reading = True
        for log in self.logs.values():
            log.seek(0)

    def checkpoint(self):
        return {key: log.tell() for key, log in self.logs.items()}

    def restore(self, positions):
        # Unsupported metadata may be encountered *after* thousands of packets.
        # Discard this input's prefix, or rewind expected data on output.
        for key, log in list(self.logs.items()):
            if key not in positions:
                self.logs.pop(key).close()
                continue
            log.seek(positions[key])
            if not self.reading:
                log.truncate()

    def _exchange(self, key, layout, *expected):
        if not self.reading:
            if key not in self.logs:
                self.logs[key] = self.stack.enter_context(tempfile.SpooledTemporaryFile(max_size=256 * 1024))
            self.logs[key].write(layout.pack(*expected))
            return None
        data = self.logs[key].read(layout.size) if key in self.logs else b""
        if len(data) != layout.size:
            raise RuntimeError(f"成品轨道 #{key[1]} 多出了数据包或画面。")
        return layout.unpack(data)

    def packet(self, index, stamp, duration, digest, priming, tail):
        flags = int(priming) | (int(tail) << 1)
        old = self._exchange(("packet", index), _PACKET, stamp, duration, flags, digest)
        if old is not None:
            pts, span, flags, payload = old
            if digest != payload:
                raise RuntimeError(f"成品轨道 #{index} 在 {stamp:.6f} 秒处数据包内容或顺序发生变化。")
            # A negative AAC priming packet is retained, but a MOV/MP4 muxer may
            # shorten it and the preceding tail packet to keep DTS monotonic.
            tolerance = span + _TICK if flags & 1 else _TICK
            if (abs(stamp - pts) > tolerance or
                    (abs(duration - span) > _TICK and not (flags and duration <= span + _TICK))):
                raise RuntimeError(f"成品轨道 #{index} 时间轴变化。起点 {pts:.6f} → {stamp:.6f} 秒，"
                                   f"包时长 {span:.6f} → {duration:.6f} 秒。")

    def frame(self, index, stamp):
        old = self._exchange(("frame", index), _FRAME, stamp)
        if old is not None and abs(old[0] - stamp) > _TICK:
            raise RuntimeError(f"成品轨道 #{index} 解码帧时间戳发生变化。")

    def finish(self):
        for (_, index), log in self.logs.items():
            if log.read(1):
                raise RuntimeError(f"成品轨道 #{index} 缺少源文件的数据包或画面。")


def _records(info, cancel):
    # XML keeps side data with the correct packet even when compact text wraps.
    cmd = [e._tool("ffprobe"), "-v", "error", "-err_detect", "explode",
           "-show_packets", "-show_frames", "-show_data_hash", "sha256",
           "-show_entries", _ENTRIES, "-of", "xml", info.path]
    parser = XMLPullParser(["start", "end"])
    parents = []
    with closing(e._lines(cmd, cancel, getattr(cancel, "percent", 100), fail_on_stderr=True)) as lines:
        # Expat may buffer the final frame until EOF, notably for a display
        # matrix that spans multiple lines. Drain events after close as well.
        for line in chain(lines, (None,)):
            if line is None:
                parser.close()
            else:
                parser.feed(line + "\n")
            for event, element in parser.read_events():
                if event == "start":
                    parents.append(element)
                else:
                    parents.pop()
                    if element.tag in {"packet", "frame", "subtitle"}:
                        parents[-1].remove(element)
                        yield element


def _frame_spec(element, base, side):
    attrs = dict(element.attrib)
    attrs.pop("pts_time", None)
    idx = attrs["stream_index"]
    previous = base.setdefault(idx, attrs)
    if attrs != previous:
        changed = sorted(k for k in attrs.keys() | previous.keys() if attrs.get(k) != previous.get(k))
        raise ValueError(f"轨道 #{idx} 在片内改变了帧规格，涉及 {', '.join(changed)}。")
    for item in element.findall("./side_data_list/side_data"):
        kind = item.get("type", "")
        fields = tuple(sorted((x.get("key", ""), x.get("value", "")) for x in item))
        if not kind:
            kind = dict(fields).get("side_data_type", "")
        # Dynamic metadata values vary with the picture. Compare their presence
        # and format, and verify the actual encoded bytes in the packet pass.
        if any(x in kind.lower() for x in ("hdr10+", "2094", "vivid", "dovi", "dolby vision", "dynamic hdr")):
            fields = tuple((k, v) for k, v in fields if k in {"application_version", "application_identifier", "profile"})
        previous = side[idx].setdefault(kind, fields)
        if previous != fields:
            raise ValueError(f"轨道 #{idx} 在片内改变了附加规格 {kind}。")


def _aac_tail_span(record, stream, span):
    # Some MOV demuxers report the final AAC packet including padding, others
    # report the already-trimmed duration. Only trim if both the explicit sample
    # count and the track's own edit endpoint independently agree.
    item = record.find("./side_data_list/side_data/side_datum[@key='discard_padding']")
    if item is None:
        return span
    samples = finite_number(item.get("value"))
    rate = finite_number(stream.get("sample_rate"))
    if not (0 < samples <= 4096 and rate > 0):
        return span
    playable = span - samples / rate
    endpoint = finite_number(stream.get("start_time")) + finite_number(stream.get("duration"), math.nan)
    pts = finite_number(record.get("pts_time"), math.nan)
    if playable > 0 and abs(pts + playable - endpoint) <= .5 / rate + .000002:
        return playable
    return span


def scan(info, progress, cancel, check=None, offset=0., *, output=False):
    if output:
        check.begin_output()
    from .merge_native import try_scan
    e._check_cancel(cancel)
    if try_scan(info, progress, cancel, check, offset):
        info.verification_backend = "libavcodec"
        return
    info.verification_backend = "ffprobe"
    streams = {s["index"]: s for s in info.streams}
    chapters = info.raw["merge_chapter_streams"]
    base, side, frames = {}, defaultdict(dict), defaultdict(int)
    counts = info.packet_counts
    start = finite_number(info.raw["format"].get("start_time"))
    last, n, fraction = 0., 0, 0.
    progress(0, "全片检查数据包与解码帧…")
    with closing(_records(info, cancel)) as records:
        for record in records:
            if record.tag == "subtitle":
                continue
            fields = record.attrib
            idx = int(fields["stream_index"])
            if idx in chapters:
                continue
            stream = streams[idx]
            video = stream["codec_type"] == "video"
            if stream.get("disposition", {}).get("attached_pic"):
                raise ValueError(f"轨道 #{idx} 是独立封面，无法保证合并后完整保留。")
            stamp = finite_number(fields.get("pts_time"), math.nan) - start
            if record.tag == "packet":
                digest = fields.get("data_hash", "")
                flags = fields.get("flags", "")
                if not math.isfinite(stamp) or not re.fullmatch("SHA256:[0-9a-fA-F]{64}", digest) or "C" in flags:
                    raise ValueError(f"轨道 #{idx} 存在损坏、无时间戳或无法核实内容的数据包。")
                if stream["codec_type"] == "audio" and "D" in flags and stamp < 0:
                    info.raw["merge_priming"] = True
                if video and idx not in counts and "K" not in flags:
                    raise ValueError(f"视频轨道 #{idx} 未从独立关键帧开始。")
                if any(x.get("type") in {"New Extradata", "Param Change", "Parameter Change"}
                       for x in record.findall("./side_data_list/side_data")):
                    raise ValueError(f"轨道 #{idx} 在片内更换了编码参数。")
                span = finite_number(fields.get("duration_time"))
                if check:
                    aac = stream["codec_name"] == "aac" and info.suffix in {".mov", ".mp4", ".m4v"}
                    if aac:
                        span = _aac_tail_span(record, stream, span)
                    preroll = min(.1, max(0., span))
                    check.packet(idx, stamp + offset, span, bytes.fromhex(digest[7:]),
                                 aac and -preroll - _TICK <= stamp < 0 and idx not in counts and "D" in flags,
                                 aac and span <= .1 and stamp + span >= info.duration - _TICK)
                counts[idx] = counts.get(idx, 0) + 1
                n += 1
                if n % 128 == 1 and time.monotonic() - last >= .35:
                    last = time.monotonic()
                    fraction = max(fraction, min(.999, stamp / info.duration))
                    progress(fraction, f"已检查 {n:,} 个数据包")
            else:
                _frame_spec(record, base, side)
                frames[idx] += 1
                if video:
                    if not math.isfinite(stamp):
                        raise ValueError(f"视频轨道 #{idx} 缺少可核对的帧时间戳。")
                    if check:
                        check.frame(idx, stamp + offset)
    for idx, stream in streams.items():
        if stream["codec_type"] in {"audio", "video"} and not (counts.get(idx) and frames[idx]):
            raise ValueError(f"轨道 #{idx} 缺少可核实的音视频数据。")
        if stream["codec_type"] == "attachment" and not stream.get("extradata_hash"):
            raise ValueError(f"附件轨道 #{idx} 无法验证。")
    info.raw["merge_frames"] = {"帧": base, "附加信息": dict(side)}
    e._check_cancel(cancel)
    progress(1., f"已检查 {n:,} 个数据包")
