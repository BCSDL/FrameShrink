"""Desktop packet reader isolation and installer layout."""
from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
import sys
from zipfile import ZipFile

import pytest

from compressor import native_scan
from tools import build_desktop, build_native_scan


def test_helper_cannot_override_ffmpeg_or_use_current_folder(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    bogus = tmp_path / native_scan.NAME
    bogus.touch()
    bogus.chmod(0o700)
    monkeypatch.setenv("FRAMESHRINK_NATIVE_SCAN", str(bogus))
    old = os.environ["PATH"]
    for exe in ("ffprobe", "ffmpeg", str(tmp_path / "ffmpeg.exe"), str(tmp_path / "ffprobe.exe")):
        assert native_scan.spawn_options([exe, "clip.mkv"]) == {}
    monkeypatch.setenv("FRAMESHRINK_NATIVE_SCAN", bogus.name)
    assert native_scan.spawn_options([bogus.name]) == {}
    assert native_scan.command(str(bogus)) is None
    assert old == os.environ["PATH"]


def test_venv_lookup_and_disable(monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "prefix", str(tmp_path))
    monkeypatch.setattr(native_scan, "__file__", str(tmp_path / "site/compressor/native_scan.py"))
    monkeypatch.delenv("FRAMESHRINK_NATIVE_SCAN", raising=False)
    exe = tmp_path / native_scan.DIRECTORY / native_scan.NAME
    exe.parent.mkdir()
    exe.touch()
    exe.chmod(0o700)
    clip = tmp_path / "sample.mkv"
    clip.touch()
    assert native_scan.command(str(clip)) == [str(exe), str(clip)]
    monkeypatch.setenv("FRAMESHRINK_NATIVE_SCAN", "0")
    assert native_scan.command(str(clip)) is None


@pytest.mark.skipif(os.name != "nt", reason="Windows private DLL lookup")
def test_isolate_sdk(tmp_path, monkeypatch):
    exe = tmp_path / native_scan.NAME
    exe.touch()
    sdk = tmp_path / "sdk"
    sdk.mkdir()
    monkeypatch.setenv("FRAMESHRINK_NATIVE_SCAN", str(exe))
    monkeypatch.setenv("FRAMESHRINK_SCAN_RUNTIME", str(sdk))
    old = os.environ["PATH"]
    for args in ([exe, "clip.mkv"], [exe, "--dynamic", "clip.mkv"]):
        options = native_scan.spawn_options(args)
        assert options["cwd"] == str(tmp_path)
        assert options["env"]["PATH"].split(os.pathsep)[0] == str(sdk)
    (tmp_path / "avformat-62.dll").touch()
    assert str(sdk) not in native_scan.spawn_options([exe])["env"]["PATH"]
    assert old == os.environ["PATH"]


@pytest.mark.skipif(os.name != "nt", reason="Windows private DLL lookup")
def test_msys2_reader_with_no_system_path(tmp_path, monkeypatch):
    cxx = build_native_scan.compiler()
    if not cxx or not (Path(cxx).parents[1] / "include/libavformat/avformat.h").is_file():
        pytest.skip("Requires MSYS2 compiler and FFmpeg development files")
    binary, _ = build_native_scan.build(tmp_path, cxx)
    ffmpeg = shutil.which("ffmpeg")
    clip = tmp_path / "验证样片.mkv"
    subprocess.run([ffmpeg, "-v", "error", "-nostdin", "-n", "-f", "lavfi", "-i",
                    "testsrc2=size=128x72:rate=24:duration=1", "-c:v", "ffv1", clip],
                   check=True, timeout=30)
    monkeypatch.setenv("FRAMESHRINK_NATIVE_SCAN", str(binary))
    monkeypatch.setenv("FRAMESHRINK_SCAN_RUNTIME", str(Path(cxx).parent))
    monkeypatch.setenv("PATH", "")
    args = native_scan.command(str(clip))
    rows = subprocess.check_output(args, timeout=30, **native_scan.spawn_options(args)).splitlines()
    assert len(rows) == 24 and os.environ["PATH"] == ""


def test_package_placement(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")
    wheel = tmp_path / "frameshrink-1.0.0-py3-none-any.whl"
    wheel.touch()
    scanner = tmp_path / native_scan.DIRECTORY
    scanner.mkdir()
    for fmt, exe in (("macos", "frameshrink-scan"), ("windows", "frameshrink-scan.exe")):
        tree = tmp_path / fmt
        tree.mkdir()
        (scanner / exe).touch()
        getattr(build_desktop, fmt)(wheel, tree, tmp_path, "1.0.0", scanner)
    with ZipFile(tmp_path / "FrameShrink-1.0.0-Windows-Setup.zip") as bundle:
        assert "frameshrink-scan/frameshrink-scan.exe" in bundle.namelist()
    with ZipFile(tmp_path / "FrameShrink-1.0.0-macOS.zip") as bundle:
        target = "FrameShrink.app/Contents/Resources/frameshrink-scan/frameshrink-scan"
        assert bundle.getinfo(target).external_attr >> 16 & 0o111 == 0o111


def test_pinned_source_rejects_modified_file(tmp_path):
    offline = tmp_path / "input.tar.xz"
    offline.write_bytes(b"not trusted")
    target = tmp_path / "ffmpeg.tar.xz"
    with pytest.raises(ValueError, match="SHA-256"):
        build_native_scan.fetch(target, "", build_native_scan.FFMPEG_SHA256, archive=offline)
    assert not target.exists()


@pytest.mark.parametrize("name", ["gcc-libs", "gcc", "cc-libs", "libgcc"])
def test_msys2_runtime_licenses_require_a_complete_pair(tmp_path, name):
    folder = tmp_path / name
    folder.mkdir()
    (folder / "COPYING3").write_text("GPL")
    with pytest.raises(FileNotFoundError):
        build_native_scan.gcc_notices(tmp_path)
    (folder / "COPYING.RUNTIME").write_text("exception")
    assert build_native_scan.gcc_notices(tmp_path) == (name + "/COPYING3", name + "/COPYING.RUNTIME")
