"""Component checks use synthetic packages and never touch the real user profile."""
import hashlib
import os
from pathlib import Path
import subprocess
import threading
from types import SimpleNamespace
import zipfile

import pytest

from compressor import component_dialog as dialog, components as c


def sha(data):
    return hashlib.sha256(data).hexdigest()


@pytest.fixture
def package(tmp_path, monkeypatch):
    archive = tmp_path / "media.zip"
    contents = {"MediaInfo.exe": b"binary", "LIBCURL.DLL": b"library"}
    with zipfile.ZipFile(archive, "w") as out:
        for name, data in contents.items():
            out.writestr(name, data)
        out.writestr("../unwanted.txt", b"ignore")
    pkg = c.Package("mediainfo", "test", "https://example.invalid/media.zip",
                    sha(archive.read_bytes()), {k: sha(v) for k, v in contents.items()})
    monkeypatch.setattr(c, "root", lambda: tmp_path / "private")
    monkeypatch.setattr(c, "packages", lambda: {"mediainfo": pkg})
    monkeypatch.setattr(c, "urlopen", lambda *_a, **_kw: pytest.fail("unexpected download"))
    calls = []
    monkeypatch.setattr(c.subprocess, "run", lambda args, **kwargs: calls.append((args, kwargs)))
    return pkg, archive, calls


def test_offline_verify_reuse_repair_and_preserve_unknown(package, tmp_path):
    pkg, archive, calls = package
    target = c.install(pkg.name, archive)
    assert c.selected(pkg.name) == target
    assert c.verification(target, pkg) == "SHA-256"
    assert set(p.name for p in target.iterdir()) == set(pkg.files)
    assert not list(tmp_path.rglob("unwanted.txt"))
    assert calls[0][0][-1] == "--version" and calls[0][1]["check"]
    assert c.install(pkg.name) == target and len(calls) == 1
    (target / "LIBCURL.DLL").write_bytes(b"damaged")
    assert c.selected(pkg.name) is None
    assert c.install(pkg.name, archive) == target
    assert len(calls) == 2 and c.intact(target, pkg)
    (target / "user.txt").write_text("keep")
    with pytest.raises(ValueError, match="未知文件"):
        c.install(pkg.name, archive)
    assert (target / "user.txt").read_text() == "keep"
    assert not list(target.parent.glob(".component-*"))


def test_invalid_archive_and_member_never_execute(package, monkeypatch):
    from dataclasses import replace
    pkg, archive, calls = package
    bad = replace(pkg, files={**pkg.files, "MediaInfo.exe": "0" * 64})
    monkeypatch.setattr(c, "packages", lambda: {"mediainfo": bad})
    with pytest.raises(ValueError, match="不完整"):
        c.install(pkg.name, archive)
    archive.write_bytes(b"incomplete")
    with pytest.raises(ValueError, match="SHA-256"):
        c.install(pkg.name, archive)
    assert not calls and not c.directory(pkg).exists()


def test_failed_swap_restores_previous_copy(package, monkeypatch):
    pkg, archive, _ = package
    target = c.install(pkg.name, archive)
    previous = target / "MediaInfo.exe"
    previous.write_bytes(b"previous")
    rename = Path.rename

    def interrupted(path, destination):
        if path.name == "bin" and destination == target:
            raise PermissionError("in use")
        return rename(path, destination)

    monkeypatch.setattr(Path, "rename", interrupted)
    with pytest.raises(PermissionError):
        c.install(pkg.name, archive)
    assert previous.read_bytes() == b"previous"


def test_cli_never_run_from_cwd_or_bad_managed_directory(package, monkeypatch, tmp_path):
    pkg, _, _ = package
    monkeypatch.chdir(tmp_path)
    name = "mediainfo.exe" if os.name == "nt" else "mediainfo"
    managed = c.directory(pkg)
    system = tmp_path / "system"
    for folder in (tmp_path, managed, system):
        folder.mkdir(parents=True, exist_ok=True)
        binary = folder / name
        binary.write_bytes(b"invalid")
        binary.chmod(0o755)
    monkeypatch.setenv("PATH", os.pathsep.join([".", "", str(tmp_path), str(managed)]))
    assert c.external("mediainfo") == ""
    monkeypatch.setenv("PATH", str(system))
    assert Path(c.external("mediainfo")) == (system / name).resolve()


def test_macos_resigned_binaries_only_in_verified_running_bundle(tmp_path, monkeypatch):
    app = tmp_path / "FrameShrink.app"
    base = app / "Contents/Frameworks"
    folder = base / "bin"
    pkg = c.Package("ffmpeg", "test", "https://example.invalid/engine", "1" * 64, {})
    monkeypatch.setattr(c, "sys", SimpleNamespace(platform="darwin", frozen=True, _MEIPASS=str(base),
                                                executable=str(app / "Contents/MacOS/FrameShrink")))
    monkeypatch.setattr(c.setup, "_package", lambda: (pkg.url, pkg.digest, "0" * 64))
    monkeypatch.setattr(c.setup, "_usable", lambda p: p == folder)
    calls = []
    monkeypatch.setattr(c.subprocess, "run", lambda args, **kwargs: calls.append(args))
    for target in (folder, tmp_path / "other"):
        target.mkdir(parents=True)
        for name in c.setup._names():
            f = target / name
            f.write_bytes(b"re-signed")
            f.chmod(0o755)
    assert c.intact(folder, pkg)
    assert calls == [["/usr/bin/codesign", "--verify", "--deep", "--strict", str(app.resolve())]]
    assert not c.intact(tmp_path / "other", pkg)

    def reject(*args, **kwargs):
        raise subprocess.CalledProcessError(1, "codesign")

    monkeypatch.setattr(c.subprocess, "run", reject)
    assert not c.intact(folder, pkg)


def test_install_reserves_idle_watcher_before_start():
    runner = SimpleNamespace(lock=threading.Lock(), active={}, remote_jobs=set(), manual=threading.Event())
    parent = SimpleNamespace(watch_panel=SimpleNamespace(runner=runner))
    runner.remote_jobs.add(1)
    assert not dialog._reserve(parent)
    runner.remote_jobs.clear()
    parent.busy = True
    assert not dialog._reserve(parent)
    parent.busy = False
    assert dialog._reserve(parent)
    assert parent.component_active and runner.manual.is_set()


def test_offline_dialog_rejects_busy_and_releases_watcher_on_error(package, monkeypatch):
    from PySide6.QtWidgets import QApplication, QWidget
    app = QApplication.instance() or QApplication([])
    pkg, archive, _ = package
    monkeypatch.setattr(dialog, "inventory", lambda: "checked")
    runner = SimpleNamespace(lock=threading.Lock(), active={}, remote_jobs=set(), manual=threading.Event())
    parent = QWidget()
    parent.watch_panel = SimpleNamespace(runner=runner, manual=runner.manual.clear)
    window = dialog.ComponentDialog(parent)

    def finish():
        assert window.job.wait(5000)
        app.processEvents()
        assert not window.job and not parent.component_active and not runner.manual.is_set()

    try:
        finish()
        assert window.body.toPlainText() == "checked"
        parent.busy = True
        window.begin(pkg.name, archive)
        assert window.job is None and "结束" in window.status.text()
        parent.busy = False
        archive.write_bytes(b"bad archive")
        window.begin(pkg.name, archive)
        assert parent.component_active and runner.manual.is_set()
        finish()
        assert "SHA-256" in window.status.text()
        assert all(button.isEnabled() for button in window.actions)
    finally:
        window.close()
        parent.close()
        app.processEvents()
