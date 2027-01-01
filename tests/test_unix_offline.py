"""Cross-platform checks for the Unix release contracts. No network or installs."""
import configparser
import hashlib
import io
import sys

import pytest

from tools import artifact_cleanup as cleanup
from tools import build_unix_offline as unix


@pytest.mark.parametrize(("system", "relative", "lib"), [
    ("darwin", "Contents/Frameworks", "libavcodec.62.dylib"),
    ("linux", "_internal", "libavcodec.so.62"),
])
def test_reader_stays_with_libraries_after_packaging(monkeypatch, tmp_path, system, relative, lib):
    from tools import build_native_scan as scan
    monkeypatch.setattr(sys, "platform", system)
    monkeypatch.setattr(scan, "NAME", "frameshrink-scan")
    app = tmp_path / "FrameShrink.app"
    (app / relative).mkdir(parents=True)
    notices = app / ("Contents/Resources/notices" if system == "darwin" else "notices")
    notices.mkdir(parents=True)
    def build(work):
        stage = work / scan.DIRECTORY
        stage.mkdir()
        for item in (lib, scan.NAME, "merge_verify.h", "NOTICE.txt", "ffmpeg.tar.xz"):
            (stage / item).write_text(item)
        return stage
    checked = []
    monkeypatch.setattr(scan, "portable", build)
    monkeypatch.setattr(scan, "smoke", lambda path, work: checked.append(path))
    unix.embed_reader(tmp_path, app)
    target = app / relative / scan.DIRECTORY
    assert checked == [target / scan.NAME]
    assert {item.name for item in target.iterdir()} == {scan.NAME, lib}
    assert {item.name for item in (notices / scan.DIRECTORY).iterdir()} == {
        "merge_verify.h", "NOTICE.txt", "ffmpeg.tar.xz"}


@pytest.mark.parametrize("endpoint,content,valid", [
    ("https://cdn.example.test/runtime", b"pinned", True),
    ("http://cdn.example.test/runtime", b"pinned", False),
    ("https://cdn.example.test/runtime", b"modified", False),
])
def test_packager_requires_https_and_pinned_hash(monkeypatch, endpoint, content, valid):
    response = io.BytesIO(content)
    response.geturl = lambda: endpoint
    monkeypatch.setattr(unix, "urlopen", lambda url, timeout: response)
    spec = ("https://example.test/runtime", hashlib.sha256(b"pinned").hexdigest())
    if valid:
        assert unix.get(spec) == content
    else:
        with pytest.raises(ValueError):
            unix.get(spec)
    assert response.closed


def test_preserve_flatpak_id_and_launch_channels():
    meta = configparser.ConfigParser(interpolation=None)
    meta.read(unix.ASSETS / "metadata", encoding="utf-8")
    assert meta["Application"]["name"] == unix.APP_ID == "org.frameshrink.desktop"
    assert meta["Application"]["runtime"].startswith("org.freedesktop.Platform/x86_64/")
    assert "host" not in meta["Context"]["filesystems"].split(";")
    launcher = meta["Application"]["command"]
    meta.read(unix.ASSETS / (unix.APP_ID + ".desktop"), encoding="utf-8")
    assert meta["Desktop Entry"]["Exec"] == launcher + " %F"
    assert meta["Desktop Entry"]["Icon"] == unix.APP_ID
    for name, channel in ((launcher, "flatpak"), ("AppRun", "appimage")):
        script = (unix.ASSETS / name).read_text(encoding="utf-8")
        assert f"export FRAMESHRINK_PACKAGE={channel}" in script
        assert script.startswith("#!/bin/sh\n") and script.endswith(' "$@"\n')


def test_cross_arch_build_rejected_before_fetch(monkeypatch):
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(unix.platform, "machine", lambda: "x86_64")
    monkeypatch.setattr(sys, "argv", ["build_unix_offline", "--arch", "arm64"])
    monkeypatch.setattr(unix, "scratch", lambda *args: pytest.fail("started cross-build"))
    with pytest.raises(SystemExit) as err:
        unix.main()
    assert err.value.code == 2


def test_verified_installers_rotate_by_format_and_architecture(monkeypatch):
    with cleanup.scratch("unix-retention") as root:
        monkeypatch.setattr(cleanup, "ROOT", root)
        dest = root / "dist/installers"
        formats = {"macos-arm64": "macOS-arm64.dmg", "macos-x86-64": "macOS-x86_64.dmg",
                   "linux-appimage": "Linux-x86_64.AppImage", "linux-flatpak": "Linux-x86_64.flatpak"}
        for version in ["0.2.14", "0.2.15", "0.2.16"]:
            for family, suffix in formats.items():
                with cleanup.scratch("stage") as work:
                    package = work / f"FrameShrink-{version}-{suffix}"
                    package.write_bytes(b"verified")
                    checksum = work / (package.name + ".sha256")
                    checksum.write_text(unix.sha256(package) + "  " + package.name + "\n", encoding="ascii")
                    cleanup.publish_files([package, checksum], dest,
                                          family="offline-" + family, version=version)
        assert {file.name for file in dest.iterdir()} == {
            f"FrameShrink-{version}-{suffix}{ext}"
            for suffix in formats.values() for ext in ("", ".sha256")
            for version in ("0.2.15", "0.2.16")}
