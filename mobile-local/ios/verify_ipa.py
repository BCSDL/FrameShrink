"""Inspect a FrameShrink device build in memory, before personal signing."""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import plistlib
import re
import stat
import struct
import sys
import unicodedata
from xml.parsers.expat import ExpatError
from zipfile import BadZipFile, ZipFile
import zlib


APP = "Payload/FrameShrink.app/"
EXECUTABLE = APP + "FrameShrink"
INFO = APP + "Info.plist"
MAX_BYTES = 256 * 1024 * 1024


def _require(ok, reason):
    if not ok:
        raise ValueError(reason)


def _files(archive):
    entries = archive.infolist()
    _require(len(entries) <= 4096 and sum(e.file_size for e in entries) <= MAX_BYTES,
             "IPA exceeds the FrameShrink package size limit")
    seen, files, directories = set(), set(), set()
    for entry in entries:
        name = entry.filename
        _require(len(name) <= 1024 and name.count("/") <= 32, "Unexpected IPA path length")
        parts = name.removesuffix("/").split("/")
        key = unicodedata.normalize("NFC", name.removesuffix("/")).casefold()
        _require(entry.orig_filename == name and not re.search(r"[\\:\x00-\x1f]", name)
                 and all(part and not part.endswith((".", " ")) for part in parts)
                 and key not in seen, f"Unsafe or duplicate IPA entry: {name!r}")
        seen.add(key)
        ancestors = {key[:i] for i, c in enumerate(key) if c == "/"}
        _require(not files.intersection(ancestors) and (entry.is_dir() or key not in directories),
                 f"Conflicting file and directory: {name!r}")
        directories.update(ancestors)
        if not entry.is_dir():
            files.add(key)
        _require(name == "Payload/" or name.startswith(APP), f"Unexpected IPA entry: {name!r}")
        mode = entry.external_attr >> 16
        expected = stat.S_IFDIR if entry.is_dir() else stat.S_IFREG
        _require(stat.S_IFMT(mode) in (0, expected) and not entry.flag_bits & 1,
                 f"Link, special file or encrypted entry: {name!r}")
        if name == EXECUTABLE:
            _require(entry.create_system == 3 and mode & stat.S_IXUSR,
                     "FrameShrink is missing Unix executable permission")
        if name == INFO:
            _require(entry.file_size <= 1024 * 1024, "Oversized Info.plist")
        for part in parts[2:]:
            lower = part.casefold()
            _require(lower not in {"_codesignature", "coderesources", "tests", "fixtures", "frameshrinktests"}
                     and not lower.endswith((".mobileprovision", ".provisionprofile", ".p12", ".pfx", ".pem",
                                             ".xctest", ".xctestplan", ".app", ".appex", ".swift", ".sh", ".log",
                                             ".debug.dylib", ".mp4", ".mov", ".mkv", ".m4a", ".wav", ".srt", ".vtt")),
                     f"Unexpected signature, nested app or test file: {name!r}")
    _require({EXECUTABLE, INFO}.issubset(archive.namelist()), "Missing executable or Info.plist")
    _require(archive.testzip() is None, "IPA CRC validation failed")


def _check_linker_signature(blob):
    # A Mach-O may carry a linker-generated ad hoc CodeDirectory even when
    # Xcode signing is disabled. It must not carry a CMS developer signature.
    _require(len(blob) >= 12, "Truncated code signature")
    magic, length, count = struct.unpack_from(">III", blob)
    _require(magic == 0xFADE0CC0 and 12 + count * 8 <= length <= len(blob), "Bad signature header")
    primary = False
    for i in range(count):
        slot, offset = struct.unpack_from(">II", blob, 12 + i * 8)
        _require(12 + count * 8 <= offset <= length - 8, "Invalid signature offset")
        kind, size = struct.unpack_from(">II", blob, offset)
        _require(8 <= size <= length - offset, "Invalid signature size")
        _require(slot != 0x10000 and kind != 0xFADE0B01, "IPA already contains a CMS signature")
        if slot == 0 or kind == 0xFADE0C02:
            _require(kind == 0xFADE0C02 and size >= 16, "Invalid CodeDirectory")
            flags, = struct.unpack_from(">I", blob, offset + 12)
            _require(flags & 0x2, "IPA already signed by a developer")
            primary |= slot == 0
    _require(primary, "Missing ad hoc CodeDirectory")


def _check_binary(data, minimum):
    _require(len(data) >= 32, "Truncated Mach-O")
    magic, cpu, _, filetype, count, size = struct.unpack_from("<6I", data)
    _require((magic, cpu, filetype) == (0xFEEDFACF, 0x0100000C, 2), "Expected thin arm64 executable")
    cursor, end = 32, 32 + size
    _require(end <= len(data) and count <= size // 8, "Invalid load command table")
    platform_seen = ad_hoc = False
    for _ in range(count):
        _require(cursor + 8 <= end, "Truncated load command")
        cmd, length = struct.unpack_from("<II", data, cursor)
        _require(8 <= length <= end - cursor and length % 8 == 0, "Invalid load command length")
        if cmd == 0x32:  # LC_BUILD_VERSION distinguishes arm64 iPhones from arm64 simulators.
            _require(length >= 24 and not platform_seen, "Invalid LC_BUILD_VERSION")
            platform, minos, _, tools = struct.unpack_from("<4I", data, cursor + 8)
            _require(24 + 8 * tools == length, "Truncated LC_BUILD_VERSION tools")
            _require(platform == 2 and minos == minimum, "Expected iOS device platform and matching minimum OS")
            platform_seen = True
        elif cmd == 0x1D:  # LC_CODE_SIGNATURE
            _require(length == 16 and not ad_hoc, "Invalid LC_CODE_SIGNATURE")
            start, length_sig = struct.unpack_from("<II", data, cursor + 8)
            _require(end <= start and start + length_sig <= len(data), "Invalid code signature bounds")
            _check_linker_signature(memoryview(data)[start:start + length_sig])
            ad_hoc = True
        cursor += length
    _require(cursor == end and platform_seen, "Missing or malformed iOS LC_BUILD_VERSION")
    return "ad-hoc" if ad_hoc else "none"


def verify_ipa(path: Path, version: str | None = None) -> dict:
    """Return verified metadata without extracting executables or invoking Apple tools."""
    with Path(path).open("rb") as stream:
        _require(stream.seek(0, 2) <= MAX_BYTES, "Oversized IPA")
        stream.seek(0)
        digest = hashlib.sha256()
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
        try:
            with ZipFile(stream) as archive:
                _files(archive)
                meta = plistlib.loads(archive.read(INFO))
                binary = archive.read(EXECUTABLE)
                x264_notice = (APP + "x264-COPYING.txt" in archive.namelist()
                               and archive.getinfo(APP + "x264-COPYING.txt").file_size > 0)
                notices = all(APP + name in archive.namelist() and archive.getinfo(APP + name).file_size > 0
                              for name in ("FFmpeg-GPLv2.txt", "x265-COPYING.txt", "ENGINE-NOTICE.txt"))
        except (BadZipFile, zlib.error, EOFError, plistlib.InvalidFileException, ExpatError,
                NotImplementedError) as exc:
            raise ValueError("Invalid IPA archive or Info.plist") from exc
    _require(isinstance(meta, dict), "Invalid Info.plist")
    for key, expected in {"CFBundleIdentifier": "org.frameshrink.mobile", "CFBundlePackageType": "APPL",
                          "CFBundleExecutable": "FrameShrink", "DTPlatformName": "iphoneos",
                          "CFBundleSupportedPlatforms": ["iPhoneOS"]}.items():
        _require(meta.get(key) == expected, f"Unexpected {key}")
    actual = meta.get("CFBundleShortVersionString")
    build = meta.get("CFBundleVersion")
    minimum = meta.get("MinimumOSVersion")
    _require(isinstance(actual, str) and re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", actual)
             and (version is None or version == actual), "Incorrect IPA version")
    _require(isinstance(build, str) and re.fullmatch(r"[0-9]+(?:\.[0-9]+){0,2}", build), "Invalid build number")
    if tuple(map(int, actual.split("."))) >= (0, 2, 12):
        _require(notices and b"x265-params" in binary and b"libx265" in binary,
                 "Missing native FFmpeg / x265 engine or license notices")
    if tuple(map(int, actual.split("."))) >= (0, 2, 14):
        _require(x264_notice and b"libx264" in binary, "Missing native x264 engine or license notice")
    _require(isinstance(minimum, str) and re.fullmatch(r"[0-9]{1,3}(?:\.[0-9]{1,2}){0,2}", minimum),
             "Missing or invalid minimum OS")
    major, minor, patch = (list(map(int, minimum.split("."))) + [0, 0])[:3]
    _require(major >= 16, "Expected iOS 16 or later")
    signature = _check_binary(binary, major << 16 | minor << 8 | patch)
    return dict(version=actual, build=build, sha256=digest.hexdigest(), bundle_id=meta["CFBundleIdentifier"],
                minimum_os=minimum, arch="arm64", platform="iphoneos", signature=signature)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("path", type=Path)
    parser.add_argument("--version")
    args = parser.parse_args()
    try:
        print(json.dumps(verify_ipa(args.path, args.version)))
    except (ValueError, OSError) as error:
        sys.exit(f"IPA verification failed: {error}")
