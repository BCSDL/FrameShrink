"""Offline tests for the Windows package's bundled legal notices."""
from io import BytesIO
from pathlib import Path
import sys

import pytest

from tools import windows_notices as notices


def test_windows_notices(tmp_path, monkeypatch):
    prefix = tmp_path / "development"
    prefix.mkdir()
    (prefix / "LICENSE.txt").write_bytes(b"Python license")
    monkeypatch.setattr(sys, "base_prefix", str(prefix))
    monkeypatch.setattr(notices.metadata, "version", lambda name: "6.11.2")
    monkeypatch.setattr(notices, "_license", lambda pkg, filename: pkg.encode())
    monkeypatch.setattr(notices, "_text", lambda name: name.encode())
    monkeypatch.setattr(notices.subprocess, "check_output", lambda *a, **kw:
                        f"ffmpeg version n9.1-7-gb19b76de55 Copyright\nconfiguration {prefix}\n")
    dest = tmp_path / "licenses"
    exe = prefix / "ffmpeg.exe"
    notices.collect(dest, exe)
    assert {p.name for p in dest.iterdir()} == {
        "psutil.txt", "PyInstaller.txt", "Python.txt", "NOTICE.txt", *notices._TEXTS}
    text = (dest / "NOTICE.txt").read_text(encoding="utf-8-sig")
    assert "v6.11.2" in text and "b19b76de5528db" in text
    assert "c749f2e6531ef" in text and str(prefix) not in text
    assert (dest / "Python.txt").read_bytes() == b"Python license"
    with pytest.raises(FileExistsError):
        notices.collect(dest, exe)


def test_omit_unrelated_upstream_for_local_build(tmp_path, monkeypatch):
    (tmp_path / "LICENSE.txt").write_bytes(b"Python license")
    monkeypatch.setattr(sys, "base_prefix", str(tmp_path))
    monkeypatch.setattr(notices.metadata, "version", lambda name: "6.11.2")
    monkeypatch.setattr(notices, "_license", lambda pkg, filename: pkg.encode())
    monkeypatch.setattr(notices, "_text", lambda name: name.encode())
    monkeypatch.setattr(notices, "_media_version", lambda _: "7.1.1")
    dest = tmp_path / "licenses"
    notices.collect(dest, Path("ffmpeg"))
    text = (dest / "NOTICE.txt").read_text(encoding="utf-8-sig")
    assert "7.1.1" in text and "b19b76de55" not in text


def test_changed_license_is_rejected(monkeypatch):
    monkeypatch.setattr(notices, "urlopen", lambda *a, **kw: BytesIO(b"404 not found"))
    with pytest.raises(ValueError, match="Invalid Qt license"):
        notices._text("GPL-3.0-only.txt")
