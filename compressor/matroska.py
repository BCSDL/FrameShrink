"""Preserve original container HDR floats without rewriting movie payloads.

Only an already-created temporary Matroska file is patched. Element lengths,
seek positions and media bytes stay unchanged; enclosing CRCs are recalculated.
Schema: ietf-wg-cellar/matroska-specification, MasteringMetadata (0x55D0).
"""
from pathlib import Path
import struct
import zlib

LIMIT = 8 * 1024 * 1024


def _vint(data, pos, identifier=False):
    if pos >= len(data) or data[pos] == 0:
        raise ValueError("无效 EBML 元素")
    width = 1
    while not data[pos] & (0x80 >> (width - 1)):
        width += 1
    if width > (4 if identifier else 8) or pos + width > len(data):
        raise ValueError("EBML 元素头不完整")
    raw = int.from_bytes(data[pos:pos + width], "big")
    value = raw if identifier else raw & ((1 << (7 * width)) - 1)
    return value, width


def _elements(data, start, end):
    pos = start
    while pos < min(end, len(data)):
        identifier, n = _vint(data, pos, True)
        size, m = _vint(data, pos + n)
        body = pos + n + m
        stop = end if size == (1 << (7 * m)) - 1 else body + size
        if stop <= pos:
            raise ValueError("无效 EBML 元素长度")
        yield identifier, pos, body, stop
        pos = stop


def _mastering(data):
    for ident, _, body, stop in _elements(data, 0, len(data)):
        if ident != 0x18538067:
            continue
        for t, _, a, b in _elements(data, body, stop):
            if t != 0x1654AE6B:
                continue
            # Tracks are bounded header data, never read an unbounded Cluster.
            if b > len(data):
                raise ValueError("Matroska 轨道头超过安全读取上限")
            for entry, _, e, f in _elements(data, a, b):
                if entry != 0xAE:
                    continue
                children = list(_elements(data, e, f))
                kind = next((int.from_bytes(data[x:y], "big") for k, _, x, y in children if k == 0x83), None)
                if kind != 1:
                    continue
                for video, _, v, w in children:
                    if video != 0xE0:
                        continue
                    for colour, _, c, d in _elements(data, v, w):
                        if colour != 0x55B0:
                            continue
                        light = {k: (x, y) for k, _, x, y in _elements(data, c, d) if k in (0x55BC, 0x55BD)}
                        for hdr, _, h, i in _elements(data, c, d):
                            if hdr == 0x55D0:
                                return light | {k: (x, y) for k, _, x, y in _elements(data, h, i)}, [(a, b), (e, f), (v, w), (c, d), (h, i)]
                        if light:
                            return light, [(a, b), (e, f), (v, w), (c, d)]
                return {}, []
    return {}, []


def preserve_container_hdr(source, temporary_output):
    if Path(source).suffix.lower() != ".mkv" or Path(temporary_output).suffix.lower() != ".mkv":
        return False
    with open(source, "rb") as fp:
        original = fp.read(LIMIT)
    src, _ = _mastering(original)
    if not src:
        return False
    with open(temporary_output, "rb") as fp:
        encoded = bytearray(fp.read(LIMIT))
    dest, ancestors = _mastering(encoded)
    crcs = []
    for a, b in ancestors:
        for ident, start, x, y in _elements(encoded, a, b):
            if ident == 0xBF:
                if y - x != 4:
                    raise ValueError("无效 Matroska CRC 长度")
                crc = zlib.crc32(encoded[a:start] + encoded[y:b])
                order = next((o for o in ("little", "big") if crc.to_bytes(4, o) == encoded[x:y]), None)
                if order is None:
                    raise ValueError("临时 Matroska 轨道头 CRC 已无效")
                crcs.append((a, b, start, x, y, order))
    changed = False
    for ident, (a, b) in src.items():
        if not 0x55D1 <= ident <= 0x55DA and ident not in (0x55BC, 0x55BD):
            continue
        if ident not in dest:
            raise ValueError("输出缺少原始 HDR 封装字段，无法按原规格交付")
        x, y = dest[ident]
        if ident in (0x55BC, 0x55BD):
            replacement = int.from_bytes(original[a:b], "big").to_bytes(y - x, "big")
        else:
            if b - a not in (4, 8) or y - x not in (4, 8):
                raise ValueError("未知 HDR 浮点字段长度")
            value = struct.unpack(">f" if b - a == 4 else ">d", original[a:b])[0]
            replacement = struct.pack(">f" if y - x == 4 else ">d", value)
        changed |= encoded[x:y] != replacement
        encoded[x:y] = replacement
    if not changed:
        return False
    for a, b, start, x, y, order in reversed(crcs):
        encoded[x:y] = zlib.crc32(encoded[a:start] + encoded[y:b]).to_bytes(4, order)
    # Only overwrite the existing Tracks bytes, not media payloads or source.
    a, b = ancestors[0]
    with open(temporary_output, "r+b") as fp:
        fp.seek(a)
        fp.write(encoded[a:b])
    return True
