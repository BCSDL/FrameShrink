"""Restore HEVC static HDR SEI in temporary Matroska video packets.

The encoder may preserve HDR only in the container. Keep the source frame
metadata too, even when it differs from the original container metadata.
No decoding/re-encoding occurs here. Cluster/Cue/Seek offsets and CRCs are
rebuilt while streaming bounded clusters; audio and other packet bytes survive.
"""
from bisect import bisect_right
from fractions import Fraction
from operator import itemgetter
from pathlib import Path
import struct
import zlib

from .matroska import _vint, _elements


def _header(ident, size, width):
    while size >= (1 << (7 * width)) - 1:
        width += 1
    return ident.to_bytes((ident.bit_length() + 7) // 8, "big") + ((1 << (7 * width)) | size).to_bytes(width, "big")


def _element(ident, payload, width=1):
    return _header(ident, len(payload), width) + payload


def _uint(value, width):
    return value.to_bytes(max(width, (value.bit_length() + 7) // 8, 1), "big")


def _tree(data, masters, convert):
    parts = []
    for ident, pos, body, end in _elements(data, 0, len(data)):
        old = data[body:end]
        replacement = convert(ident, old)
        payload = _tree(old, masters, convert) if replacement is None and ident in masters else old if replacement is None else replacement
        _, id_width = _vint(data, pos, True)
        _, size_width = _vint(data, pos + id_width)
        parts.append((ident, _element(ident, payload, size_width)))
    # CRC is a child element, covering all its parent's other bytes.
    rest = b"".join(p for ident, p in parts if ident != 0xBF)
    return b"".join(_element(0xBF, zlib.crc32(rest).to_bytes(4, "little")) if ident == 0xBF else p for ident, p in parts)


def _sei(info):
    entries = info.raw.get("video_frame_side_data", []) or info.video.get("side_data_list", [])
    payload = bytearray()
    types = set()
    for kind, code in (("Mastering display", 137), ("Content light", 144)):
        entry = next((v for v in entries if kind in v.get("side_data_type", "")), None)
        if not entry:
            continue
        if code == 137:
            coords = [round(float(Fraction(entry[c + '_' + a])) * 50000) for c in ("green", "blue", "red", "white_point") for a in ("x", "y")]
            body = struct.pack(">8H2I", *coords, round(float(Fraction(entry["max_luminance"])) * 10000),
                               round(float(Fraction(entry["min_luminance"])) * 10000))
        else:
            body = struct.pack(">2H", entry["max_content"], entry["max_average"])
        payload.extend(bytes((code, len(body))) + body)
        types.add(code)
    if not payload:
        return b"", types
    payload.append(0x80)
    # Prefix SEI, layer 0, temporal_id_plus1=1.
    return bytes((0x4E, 1)) + _escape_rbsp(payload), types


def _escape_rbsp(payload):
    escaped = bytearray()
    zeros = 0
    for value in payload:
        if zeros >= 2 and value <= 3:
            escaped.append(3)
            zeros = 0
        escaped.append(value)
        zeros = zeros + 1 if value == 0 else 0
    return bytes(escaped)


def _keep_sei_messages(nal, replace_types):
    """Remove replaced messages, retaining timing/user data even in a shared SEI NAL."""
    original = bytes(nal[2:]).replace(b"\x00\x00\x03", b"\x00\x00")
    if not original.endswith(b"\x80"):
        raise ValueError("无效 HEVC SEI 结束标记")
    end = len(original) - 1
    keep, pos = bytearray(), 0
    while pos < end:
        start = pos
        numbers = []
        for _ in range(2):  # payload type and payload size each use 0xff extension bytes
            value = 0
            while pos < end and original[pos] == 255:
                value += 255
                pos += 1
            if pos >= end:
                raise ValueError("无效 HEVC SEI 消息头")
            numbers.append(value + original[pos])
            pos += 1
        kind, size = numbers
        pos += size
        if pos > end:
            raise ValueError("无效 HEVC SEI 消息长度")
        if kind not in replace_types:
            keep.extend(original[start:pos])
    if len(keep) == end:
        return nal
    return bytes(nal[:2]) + _escape_rbsp(keep + b"\x80") if keep else b""


def _patched_nals(body, video_track, length_size, prefix, replace_types, dynamic=None):
    track, n = _vint(body, 0)
    if track != video_track:
        return None
    if len(body) < n + 3 or body[n + 2] & 6:
        raise ValueError("不支持视频 Block lacing")
    cursor = n + 3
    first_slice = None
    random_access = False
    sei_ranges = []
    while cursor < len(body):
        start = cursor
        length = int.from_bytes(body[cursor:cursor + length_size], "big")
        cursor += length_size
        if length < 2 or cursor + length > len(body):
            raise ValueError("无效 HEVC NAL 长度")
        kind = (body[cursor] >> 1) & 63
        if kind <= 31 and first_slice is None:
            first_slice = start
            random_access = 16 <= kind <= 23
        elif kind in (39, 40) and replace_types:
            sei_ranges.append((start, cursor, cursor + length))
        cursor += length
    extra = b""
    if dynamic is not None:
        if first_slice is None:
            raise ValueError("HEVC 数据包缺少画面，无法匹配动态 HDR。")
        extra = dynamic(length_size)
    if not random_access:
        if not extra:
            return None
        prefix, sei_ranges = b"", []
    if not prefix and not extra:
        return None
    # Keep VPS/SPS/PPS and unrelated SEI in order. Emit source static metadata
    # exactly once, immediately before the first random-access slice.
    edits = [(first_slice, first_slice, prefix + extra)]
    for start, begin, end in sei_ranges:
        nal = body[begin:end]
        kept = _keep_sei_messages(nal, replace_types)
        if kept is not nal:
            edits.append((start, end, len(kept).to_bytes(length_size, "big") + kept if kept else b""))
    chunks, cursor = [], 0
    for start, end, replacement in sorted(edits):
        chunks.extend((body[cursor:start], replacement))
        cursor = end
    chunks.append(body[cursor:])
    return chunks


def _patch_blocks(data, video_track, length_size, prefix, group=False, replace_types=(), dynamic=None):
    """Rebuild only modified Clusters/BlockGroups, keeping sparse cue shifts."""
    view = memoryview(data)
    result = bytearray()
    copied_to, shift = 0, 0
    changes = []
    crc = None
    for ident, pos, a, b in _elements(view, 0, len(view)):
        if b > len(view):
            raise ValueError("临时 Matroska 元素不完整")
        if ident == 0xBF:
            if b - a != 4 or crc is not None:
                raise ValueError("无效 Matroska CRC")
            crc = (pos + shift, a + shift, b + shift)
            continue
        if ident in (0xA3, 0xA1):
            body = view[a:b]
            chunks = _patched_nals(body, video_track, length_size, prefix, replace_types, dynamic)
            if chunks is None:
                continue
            new_size = sum(map(len, chunks))
        elif ident == 0xA0 and not group:
            body, nested = _patch_blocks(view[a:b], video_track, length_size, prefix, group=True, replace_types=replace_types, dynamic=dynamic)
            if not nested:
                continue
            chunks = (body,)
            new_size = len(body)
        else:
            continue
        width = a - pos - (ident.bit_length() + 7) // 8
        result.extend(view[copied_to:pos])
        result.extend(_header(ident, new_size, width))
        for chunk in chunks:
            result.extend(chunk)
        copied_to = b
        shift = len(result) - b
        # Cues address the start of an original child. Only growth at or
        # before that offset matters, even when the element size VINT widens.
        changes.append((b, shift))
    if not changes:
        return data, changes
    result.extend(view[copied_to:])
    if crc:
        pos, a, b = crc
        updated = memoryview(result)
        checksum = zlib.crc32(updated[b:], zlib.crc32(updated[:pos]))
        result[a:b] = checksum.to_bytes(4, "little")
    return result, changes


def restore_bitstream_hdr(info, path, check_cancel, dynamic=None):
    sei, replace_types = _sei(info)
    if (not sei and dynamic is None) or Path(path).suffix.lower() != ".mkv":
        return False
    path = Path(path)
    rewritten = path.with_name(path.name + ".hdr-stage")
    positions, cluster_shifts, seeks = {}, {}, []
    video_track = None
    length_size = 4
    owns_stage = False
    try:
        with path.open("rb") as src, rewritten.open("xb") as out:
            owns_stage = True
            def read_element():
                start = src.tell()
                head = src.read(12)
                if not head:
                    return None
                ident, n = _vint(head, 0, True)
                size, m = _vint(head, n)
                src.seek(start + n + m)
                return ident, size, m, start, n
            while (element := read_element()) is not None:
                ident, size, width, start, id_width = element
                if ident == 0x18538067:
                    original_base = src.tell()
                    out.write(ident.to_bytes(id_width, "big") + b"\x01" + b"\xff" * 7)
                    base = out.tell()
                    break
                out.write(ident.to_bytes(id_width, "big") + ((1 << (7 * width)) | size).to_bytes(width, "big") + src.read(size))
            else:
                raise ValueError("未找到 Matroska Segment")
            while (element := read_element()) is not None:
                check_cancel()
                ident, size, width, start, _ = element
                old_position = start - original_base
                positions[old_position] = out.tell() - base
                if size > 64 * 1024**2:
                    if ident in (0x1654AE6B, 0x1F43B675, 0x1C53BB6B, 0x114D9B74):
                        raise ValueError("临时 Matroska 结构元素超过 HDR 恢复的内存上限")
                    # Attachments can be large; copy opaque payloads in chunks.
                    out.write(_header(ident, size, width))
                    remaining = size
                    while remaining:
                        check_cancel()
                        chunk = src.read(min(1024**2, remaining))
                        if not chunk:
                            raise ValueError("临时 Matroska 元素不完整")
                        out.write(chunk)
                        remaining -= len(chunk)
                    continue
                data = src.read(size)
                if len(data) != size:
                    raise ValueError("临时 Matroska 元素不完整")
                if ident == 0x1654AE6B:
                    for entry, _, a, b in _elements(data, 0, len(data)):
                        if entry != 0xAE:
                            continue
                        fields = {k: data[x:y] for k, _, x, y in _elements(data, a, b)}
                        if int.from_bytes(fields.get(0x83, b"\0"), "big") == 1 and fields.get(0x86) == b"V_MPEGH/ISO/HEVC":
                            video_track = int.from_bytes(fields[0xD7], "big")
                            length_size = (fields[0x63A2][21] & 3) + 1
                            break
                elif ident == 0x1F43B675:
                    if video_track is None:
                        raise ValueError("HDR 恢复未找到目标 HEVC 轨道")
                    prefix = len(sei).to_bytes(length_size, "big") + sei if sei else b""
                    data, changes = _patch_blocks(data, video_track, length_size, prefix, replace_types=replace_types, dynamic=dynamic)
                    if changes:
                        cluster_shifts[old_position] = changes
                elif ident == 0x1C53BB6B:
                    def cue(kind, body):
                        if kind != 0xB7:
                            return None
                        fields = {k: body[a:b] for k, _, a, b in _elements(body, 0, len(body))}
                        old_cluster = int.from_bytes(fields.get(0xF1, b"\0"), "big")
                        def leaf(k, value):
                            if k == 0xF1:
                                return _uint(positions[old_cluster], len(value))
                            if k == 0xF0:
                                old_offset = int.from_bytes(value, "big")
                                changes = cluster_shifts.get(old_cluster, ())
                                i = bisect_right(changes, old_offset, key=itemgetter(0))
                                return _uint(old_offset + (changes[i - 1][1] if i else 0), len(value))
                            return None
                        return _tree(body, set(), leaf)
                    data = _tree(data, {0xBB}, cue)
                if ident == 0x114D9B74:
                    seeks.append((out.tell(), data, width))
                out.write(_header(ident, len(data), width))
                out.write(data)
            for offset, data, width in seeks:
                def seek(k, value):
                    if k == 0x53AC:
                        return _uint(positions[int.from_bytes(value, "big")], len(value))
                    return None
                replacement = _element(0x114D9B74, _tree(data, {0x4DBB}, seek), width)
                old_length = len(_element(0x114D9B74, data, width))
                if len(replacement) != old_length:
                    raise ValueError("SeekHead 预留长度不足以保留索引")
                out.seek(offset)
                out.write(replacement)
        rewritten.replace(path)
        return True
    finally:
        if owns_stage and rewritten.exists():
            rewritten.unlink()
