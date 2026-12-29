"""Optional desktop packet helper. Build on hosts with FFmpeg development files."""
from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess

import pytest

from compressor import media, native_scan
from tools.artifact_cleanup import scratch
from tools.build_native_scan import build, compiler


def test_explicit_location_only(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    clip = tmp_path / "input.mkv"
    clip.touch()
    helper = tmp_path / native_scan.NAME
    helper.touch()
    helper.chmod(0o700)
    monkeypatch.setenv("FRAMESHRINK_NATIVE_SCAN", helper.name)
    assert native_scan.command(clip) is None
    monkeypatch.setenv("FRAMESHRINK_NATIVE_SCAN", str(helper))
    assert native_scan.command(clip) == [str(helper), str(clip)]
    monkeypatch.setenv("FRAMESHRINK_NATIVE_SCAN", "off")
    assert native_scan.command(clip) is None


def test_scan_fallback_and_cancel(monkeypatch):
    monkeypatch.setattr(native_scan, "command", lambda *args: ["helper"])
    calls = []

    def fail(*args, scanner=None):
        calls.append(scanner)
        if scanner:
            raise media.ProbeError("failed")
        return {0: 2}, {0: 1}

    monkeypatch.setattr(media, "_scan_packets", fail)
    assert media._count_packets("movie", "ffprobe", 1, None, None) == ({0: 2}, {0: 1})
    assert calls == [["helper"], None]
    calls.clear()
    with pytest.raises(media.CancelledError):
        media._count_packets("movie", "ffprobe", 1, None, lambda: True)
    assert calls == [["helper"]]


@pytest.fixture(scope="module")
def scanner():
    cxx = compiler()
    if not cxx:
        pytest.skip("Optional native scan requires a C++17 compiler")
    if os.name == "nt":
        if not (Path(cxx).parents[1] / "include/libavformat/avformat.h").is_file():
            pytest.skip("FFmpeg development headers unavailable")
    elif not shutil.which("pkg-config") or subprocess.run(
            ["pkg-config", "--exists", "libavformat", "libavutil", "libavcodec"]).returncode:
        pytest.skip("FFmpeg development libraries unavailable")
    with scratch("packet-reader-test") as work:
        yield build(work, cxx)


def encode(*args):
    subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-n", *args], check=True, timeout=60)


@pytest.mark.parametrize("name", ["片 段.mkv", "录屏 29.97.mp4"])
def test_legacy_parity_and_cancellation(name, scanner, tmp_path, monkeypatch):
    binary, env = scanner
    clip = tmp_path / name
    cues = tmp_path / "captions.srt"
    cues.write_text("1\n00:00:00,100 --> 00:00:00,800\nhello\n\n"
                    "2\n00:00:01,100 --> 00:00:01,500\nsecond\n", encoding="utf8")
    encode("-f", "lavfi", "-i", "testsrc2=s=160x96:r=30000/1001:d=2", "-f", "lavfi", "-i",
           "sine=sample_rate=48000:duration=2", "-i", cues, "-map", "0:v", "-map", "1:a",
           "-map", "2:s", "-c:v", "libx264", "-bf", "3", "-g", "12", "-c:a", "aac",
           "-c:s", "srt" if clip.suffix == ".mkv" else "mov_text", clip)
    legacy, current = {}, {}
    ffprobe = shutil.which("ffprobe")
    expected = media._scan_packets(str(clip), ffprobe, 2, None, None, 0, legacy, (2,))
    monkeypatch.setenv("PATH", env["PATH"])
    monkeypatch.setenv("FRAMESHRINK_NATIVE_SCAN", str(binary))
    progress = []
    actual = media._count_packets(str(clip), ffprobe, 2, progress.append, None, 0, current, (2,))
    assert not any("FFprobe" in message for message in progress)
    assert actual == expected
    assert legacy.pop("scanner") == "ffprobe" and current.pop("scanner") == "native"
    assert legacy == current
    with pytest.raises(media.CancelledError):
        media._count_packets(str(clip), ffprobe, 2, None, lambda: True)


@pytest.mark.parametrize("codec,indicator,payload", [
    ("h264", "HDR10+", bytes.fromhex("b5003c00010401")),
    ("h264", "HDR Vivid", bytes.fromhex("260004000501")),
    ("hevc", "DOVI RPU", b""),
])
def test_midstream_signals(scanner, tmp_path, codec, indicator, payload):
    binary, env = scanner
    source = tmp_path / ("stream." + codec)
    args = ["-f", "lavfi", "-i", "testsrc2=s=160x96:r=24:d=2", "-c:v",
            "libx264" if codec == "h264" else "libx265", "-bf", "0", "-g", "24", "-preset", "ultrafast"]
    if codec == "hevc":
        args += ["-x265-params", "pools=2:log-level=error"]
    encode(*args, source)
    original = source.read_bytes()
    before = subprocess.check_output([binary, source], env=env, timeout=30)
    assert indicator.encode() not in before
    # Insert a synthetic SEI or RPU signal only in the second GOP.
    # It exercises the guard, not the interpretation of HDR properties.
    header = b"\x00\x00\x00\x01"
    i = original.find(header + (b"\x67" if codec == "h264" else b"\x40"), len(original) // 4)
    assert i > 0
    nal = (b"\x06\x04" + bytes([len(payload)]) + payload + b"\x80"
           if codec == "h264" else b"\x7c\x01\x19\x80")
    source.write_bytes(original[:i] + header + nal + original[i:])
    for file in (source, tmp_path / "rewrapped.mp4"):
        if file != source:
            encode("-r", "24", "-i", source, "-map", "0:v", "-c", "copy", file)
        lines = subprocess.check_output([binary, file], env=env, timeout=30).splitlines()
        indices = [i for i, row in enumerate(lines) if indicator.encode() in row]
        assert indices and min(indices) > 8



def test_dynamic_mkv_extracts_complete_registered_payloads(scanner, tmp_path, monkeypatch):
    binary, env = scanner
    source = tmp_path / "stream.hevc"
    encode("-f", "lavfi", "-i", "testsrc2=s=160x96:r=24:d=2", "-c:v", "libx265",
           "-x265-params", "pools=2:log-level=error:bframes=0:keyint=24:open-gop=0:scenecut=0:repeat-headers=1",
           "-preset", "ultrafast", source)
    original = source.read_bytes()
    i = original.find(bytes.fromhex("0000000140"), len(original) // 4)
    assert i > 0
    # Synthetic T.35 payloads include an emulation-prevention byte on disk.
    plus = bytes.fromhex("b5003c0001040140") + bytes(14) + b"\x01"
    vivid = bytes.fromhex("260004000501") + bytes(8)
    rbsp = b"".join(bytes([4, len(x)]) + x for x in (plus, vivid)) + b"\x80"
    from compressor.hdr import _escape_rbsp
    sei = bytes.fromhex("000000014e01") + _escape_rbsp(rbsp)
    source.write_bytes(original[:i] + sei + original[i:])
    dest = tmp_path / "信号 测试.mkv"
    encode("-r", "24", "-i", source, "-map", "0:v", "-c", "copy", dest)
    lines = subprocess.check_output([binary, "--dynamic", dest], env=env, timeout=30).decode().splitlines()
    pts = subprocess.check_output(["ffprobe", "-v", "error", "-show_entries", "packet=pts_time",
                                   "-of", "csv=p=0", dest], timeout=30).decode().splitlines()
    assert len(pts) == 48
    expected = [x + "|" for x in pts]
    expected[24] += plus.hex() + "|" + vivid.hex()
    assert lines == expected
    packet = subprocess.check_output([binary, dest], env=env, timeout=30).splitlines()[24]
    assert b"HDR10+" in packet and b"HDR Vivid" in packet
    other = tmp_path / "rewrapped.mp4"
    encode("-i", dest, "-c", "copy", other)
    assert subprocess.run([binary, "--dynamic", other], env=env, timeout=30).returncode != 0
    from compressor import engine
    from compressor.planner import build_plan, Settings
    from compressor.dynamic_hdr import Metadata
    monkeypatch.setenv("PATH", env["PATH"])
    monkeypatch.setenv("FRAMESHRINK_NATIVE_SCAN", str(binary))
    info = media.probe(dest)
    plan = build_plan(info, Settings(mode="quality", quality=18, acceleration="cpu", preset="fast"))
    assert plan.dynamic_hdr and not plan.errors, plan.errors
    assert build_plan(info, Settings(mode="quality", width=100)).errors
    out = tmp_path / "output.mkv"
    result = engine.run_job(plan, str(out))
    assert result["checks"]["dynamic_hdr_packets"] == 1
    assert sorted(subprocess.check_output([binary, "--dynamic", out], env=env, timeout=30).decode().splitlines()) == sorted(expected)
    # Frame count and valid video alone must never hide a stripped message.
    clean = tmp_path / "clean.mkv"
    source.write_bytes(original)
    encode("-r", "24", "-i", source, "-map", "0:v", "-c", "copy", clean)
    with Metadata(tmp_path, None, 100) as metadata:
        metadata.read_source(dest)
        with pytest.raises(RuntimeError):
            metadata.verify(clean)
    monkeypatch.setenv("FRAMESHRINK_NATIVE_SCAN", "0")
    fallback = build_plan(media.probe(dest), Settings(mode="quality", quality=18, acceleration="cpu",
                                                     preset="fast", validation_mode="fast"))
    if not fallback.errors:
        with pytest.raises(RuntimeError, match="动态 HDR"):
            engine.run_job(fallback, str(tmp_path / "blocked.mkv"))
    assert not (tmp_path / "blocked.mkv").exists()
