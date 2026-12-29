"""Use the test lease exclusively. No registry, signing identity or download needed."""
from zipfile import ZipFile

import pytest

from tools import artifact_cleanup as cleanup
from tools import build_windows as win


def test_windows_binary_retention(tmp_path, monkeypatch):
    monkeypatch.setattr(cleanup, "ROOT", tmp_path.resolve())
    dest = cleanup.ROOT / "dist/installers"
    for version in ("1.2.1", "1.2.2", "1.2.3"):
        with cleanup.scratch("windows-pair") as work:
            for filename, family in (("Setup.exe", "windows-setup-exe"), ("Portable.zip", "windows-zip")):
                package = work / f"FrameShrink-{version}-Windows-{filename}"
                package.write_bytes(b"passed")
                sha = package.with_name(package.name + ".sha256")
                sha.write_text(win.digest(package), encoding="ascii")
                cleanup.publish_files([package, sha], dest, family=family, version=version)
    assert len(list(dest.iterdir())) == 8
    assert not any("1.2.1" in p.name for p in dest.iterdir())
    for path in ("installers/FrameShrink-1.2.3-evil.exe", "source/FrameShrink-1.2.3-Windows-Setup.exe",
                 "installers/FrameShrink-1.2.2-Windows-Setup.exe", "installers/e.exe.sha256"):
        with pytest.raises(ValueError):
            cleanup._managed_path(path, "1.2.3")


def test_portable_layout_and_integrity(tmp_path):
    app = tmp_path / "app"
    for name in ("FrameShrink.exe", "_internal/bin/ffmpeg.exe", "_internal/bin/ffprobe.exe",
                 "LICENSE", "THIRD_PARTY.md", "notices/NOTICE.txt", "notices/FFmpeg.txt"):
        p = app / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(name, encoding="utf8")
    expected = win.manifest(app)
    archive = tmp_path / "portable.zip"
    win.make_zip(app, archive, expected)
    with ZipFile(archive) as z:
        assert "FrameShrink/FrameShrink.exe" in z.namelist()
        assert z.testzip() is None
    (app / "FrameShrink.exe").write_bytes(b"unexpected")
    with pytest.raises(ValueError):
        win.make_zip(app, tmp_path / "changed.zip", expected)
    (app / ".frameshrink-installed").touch()
    with pytest.raises(ValueError):
        win.manifest(app)


def test_installer_cannot_target_existing_profile(tmp_path):
    other_folder = tmp_path.parent / "another installation"
    with pytest.raises(ValueError):
        win.install_check(None, other_folder, tmp_path, version="1.0.1")
    with pytest.raises(ValueError):
        win.uninstall_check(other_folder, tmp_path)


def test_no_generic_installer_deletes_and_no_auto_launch_in_tests():
    script = (win.ASSETS / "FrameShrink.iss").read_text(encoding="utf-8-sig")
    assert "ChineseSimplified.isl" in script
    assert "[InstallDelete]" not in script and "[UninstallDelete]" not in script
    assert "PrivilegesRequired=lowest" in script and "CloseApplications=no" in script
    assert "postinstall skipifsilent" in script and "UsePreviousAppDir=yes" in script
    assert "CreateUninstallRegKey=not Isolated" in script
    assert ".frameshrink-installed" in script
