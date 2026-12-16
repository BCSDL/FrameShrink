"""Exercise only private trees. The checkout's real release history stays untouched."""
from pathlib import Path
import subprocess
import sys

import pytest

from tools import artifact_cleanup as cleanup


@pytest.fixture
def project(tmp_path, monkeypatch):
    monkeypatch.setattr(cleanup, "ROOT", tmp_path.resolve())
    return cleanup.ROOT


def portable(version, payload=b"tested"):
    with cleanup.scratch("build") as work:
        bundle = work / "FrameShrink"
        bundle.mkdir()
        (bundle / "FrameShrink.exe").write_bytes(payload)
        lan = work / "FrameShrink-LAN.exe"
        lan.write_bytes(b"lan" + payload)
        return cleanup.publish_files([bundle, lan], cleanup.ROOT / "dist" / version,
                                     family="windows-portable", version=version)


def test_current_and_one_working_previous_per_family(project):
    dist = project / "dist"
    first, lan = portable("0.2.5")
    second, _ = portable("0.2.7")
    unrelated = first.parent / "notes.txt"
    unrelated.write_text("personal")
    with cleanup.scratch("phone") as work:
        apk = work / "FrameShrink-0.2.5-android-system-local.apk"
        apk.write_bytes(b"phone")
        published, = cleanup.publish_files([apk], first.parent / "Android",
                                           family="android-system", version="0.2.5")
    portable("0.2.7", b"rebuilt")
    assert first.exists() and (second / "FrameShrink.exe").read_bytes() == b"rebuilt"
    newest, _ = portable("0.2.10")
    assert not first.exists() and not lan.exists()
    assert second.exists() and newest.exists()
    assert unrelated.read_text() == "personal" and published.read_bytes() == b"phone"
    assert (dist / ".frameshrink-builds/portable.txt").read_text().splitlines() == ["0.2.10", "0.2.7"]
    with pytest.raises(ValueError, match="newer"):
        portable("0.2.6")


def test_failed_build_does_not_rotate_or_replace_usable_files(project, monkeypatch):
    first, _ = portable("1.0.0")
    previous, lan = portable("1.1.0")
    with pytest.raises(ValueError):
        portable("1.2.0", b"")

    def fail_write(*_):
        raise OSError("disk full")

    monkeypatch.setattr(cleanup, "_save", fail_write)
    with pytest.raises(OSError, match="disk full"):
        portable("1.1.0", b"replacement")
    assert first.exists()
    assert (previous / "FrameShrink.exe").read_bytes() == b"tested"
    assert lan.read_bytes() == b"lantested"
    assert not list((project / "test-output/.runs").glob("*.lease"))


def test_modified_or_unregistered_packages_are_never_swept(project):
    first, _ = portable("1.0.0")
    damaged, _ = portable("1.0.1")
    (damaged / "FrameShrink.exe").write_bytes(b"changed")
    portable("1.0.2")
    assert first.exists()
    portable("1.0.3")
    assert not first.exists()
    with pytest.raises(ValueError):
        portable("1.0.1", b"replaced")
    assert (damaged / "FrameShrink.exe").read_bytes() == b"changed"
    directory = project / "dist/1.0.4/FrameShrink"
    directory.mkdir(parents=True)
    (directory / "my video.mp4").write_bytes(b"recording")
    with pytest.raises(ValueError):
        portable("1.0.4")
    assert (directory / "my video.mp4").read_bytes() == b"recording"


@pytest.mark.parametrize("phase", ["before", "after"])
def test_interrupted_publication_recovers_whole_package(project, phase):
    previous, _ = portable("1.0.0")
    app, lan = portable("1.1.0")
    code = """
import os, sys
from pathlib import Path
from tools import artifact_cleanup as c
c.ROOT = Path(sys.argv[1])
real_save = c._save
def crash(receipt, history):
    if sys.argv[2] == 'after':
        real_save(receipt, history)
    os._exit(6)
c._save = crash
with c.scratch('build') as work:
    app = work / 'FrameShrink'
    app.mkdir()
    (app / 'FrameShrink.exe').write_bytes(b'new')
    lan = work / 'FrameShrink-LAN.exe'
    lan.write_bytes(b'lannew')
    c.publish_files([app, lan], c.ROOT / 'dist/1.1.0', family='windows-portable', version='1.1.0')
"""
    result = subprocess.run([sys.executable, "-B", "-c", code, str(project), phase],
                            cwd=Path(__file__).resolve().parents[1], capture_output=True, timeout=30)
    assert result.returncode == 6, result.stderr
    state = project / "dist/.frameshrink-builds"
    assert (state / "publish.pending").exists()
    with cleanup.publish_lock():
        assert not (state / "publish.pending").exists()
        assert not list(state.glob("swap-*"))
        expected = b"new" if phase == "after" else b"tested"
        assert (app / "FrameShrink.exe").read_bytes() == expected
        assert lan.read_bytes() == b"lan" + expected
        assert previous.exists()
    portable("1.2.0")
    assert app.exists() and not previous.exists()


def test_abrupt_exit_recovered_without_touching_active_or_foreign_files(project):
    base = project / "shared"
    code = """
from pathlib import Path
import os, sys
from tools.artifact_cleanup import scratch
with scratch("interrupted", base=Path(sys.argv[1])) as work:
    (work / "huge.mkv").write_bytes(b"fixture")
    print(work.name, flush=True)
    os._exit(5)
"""
    with cleanup.scratch("active", base=base) as active:
        marker = active / "video.mkv"
        marker.touch()
        foreign = active.parent / "abcdef012345"
        foreign.mkdir()
        result = subprocess.run([sys.executable, "-B", "-c", code, str(base)],
                                cwd=Path(__file__).resolve().parents[1],
                                capture_output=True, text=True, timeout=30)
        assert result.returncode == 5, result.stderr
        abandoned = active.parent / result.stdout.strip()
        assert (abandoned / "huge.mkv").exists()
        with pytest.raises(KeyboardInterrupt), cleanup.scratch("other", base=base):
            assert not abandoned.exists()
            assert marker.exists()
            raise KeyboardInterrupt
    assert not active.exists() and foreign.exists()


def test_scratch_unlinks_only_its_own_symlinks(project):
    source = project / "source"
    source.mkdir()
    video = source / "recording.mp4"
    video.write_bytes(b"original")
    with cleanup.scratch("link-test") as work:
        try:
            (work / "link").symlink_to(source, target_is_directory=True)
        except OSError:
            pytest.skip("Host cannot create symbolic links")
    assert not work.exists()
    assert video.read_bytes() == b"original"
