"""No network requests, installs, or writes outside the test scratch directory."""
from hashlib import sha256
from io import BytesIO
import json
import os
from threading import Event

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QEventLoop, QTimer
from PySide6.QtWidgets import QApplication, QWidget
import pytest

from compressor import updates


DATA = b"verified update\n"
CHECK = sha256(DATA).hexdigest()


def release(version="0.2.7", platform="win32", *, name=None, **overrides):
    name = name or updates._names(platform, version)[0]
    return dict(tag_name="v" + version, assets=[{
        "name": name, "size": len(DATA), "digest": "sha256:" + CHECK, "state": "uploaded",
        "browser_download_url": updates._DOWNLOAD + "/v" + version + "/" + name,
    }], **{"draft": False, "prerelease": False, **overrides})


@pytest.mark.parametrize("platform,expected", [
    ("win32", "FrameShrink-0.2.7-Windows-Setup.exe"),
    ("linux", "frameshrink_0.2.7_all.deb"),
    ("darwin", "FrameShrink-0.2.7-macOS.dmg"),
    ("wheel", "frameshrink-0.2.7-py3-none-any.whl"),
])
def test_platform_selection_excludes_mobile_and_previews(platform, expected):
    mobile = release("0.2.14")
    mobile["assets"][0]["name"] = "FrameShrink-0.2.14-iOS-unsigned.ipa"
    items = [mobile, release("0.2.9", platform, draft=True), release("0.2.12", platform, prerelease=True),
             release("0.2.7", platform), release("0.2.6", platform)]
    assert updates.select_update(items, platform, "0.2.3").name == expected
    assert updates.select_update(items, platform, "0.2.7") is None
    assert updates.select_update(items, platform, "0.2.7", previews=True).version == "0.2.12"
    assert updates.select_update(items, platform, "0.2.12", previews=True) is None


@pytest.mark.parametrize("frozen,installed,expected", [
    (True, True, "Setup.exe"), (True, False, "Portable.zip"), (False, False, "Setup.exe"),
])
def test_windows_package_follows_install_type(tmp_path, monkeypatch, frozen, installed, expected):
    version = "0.2.15"
    prefix = f"FrameShrink-{version}-Windows-"
    item = release(version, name=prefix + "Setup.zip")
    for suffix in ("Portable.zip", "Setup.exe"):
        item["assets"].extend(release(version, name=prefix + suffix)["assets"])
    exe = tmp_path / "测试 更新" / "FrameShrink.exe"
    exe.parent.mkdir()
    exe.touch()
    if installed:
        exe.with_name(".frameshrink-installed").touch()
    monkeypatch.setattr(updates.sys, "executable", str(exe))
    monkeypatch.setattr(updates.sys, "frozen", frozen, raising=False)
    monkeypatch.setattr(updates.sys, "platform", "win32")
    monkeypatch.setattr(updates, "__version__", "0.2.14")
    monkeypatch.setattr(updates, "_open", lambda url: BytesIO(json.dumps([item]).encode()))
    offered = updates._check(False)
    assert offered.name == prefix + expected
    assert offered.digest == CHECK
    monkeypatch.setattr(updates, "_open", lambda url: BytesIO(DATA))
    assert updates.download(offered, tmp_path, Event()).read_bytes() == DATA


@pytest.mark.parametrize("suffix", ["Setup.zip", "Setup.exe", "Portable.zip"])
def test_windows_single_available_package_and_hash(tmp_path, monkeypatch, suffix):
    name = "FrameShrink-0.2.7-Windows-" + suffix
    item = release(name=name)
    for portable in True, False:
        offered = updates.select_update([item], "win32", "0.2.3", portable=portable)
        assert offered.name == name
        monkeypatch.setattr(updates, "_open", lambda url: BytesIO(b"x" * len(DATA)))
        with pytest.raises(ValueError, match="SHA-256"):
            updates.download(offered, tmp_path, Event())
        assert not list(tmp_path.iterdir())


def test_windows_bundle_size_limits_and_filename():
    item = release()
    item["assets"][0]["size"] = 1024**3
    assert updates.select_update([item], "win32", "0.2.3").size == 1024**3
    item["assets"][0]["size"] += 1
    with pytest.raises(ValueError):
        updates.select_update([item], "win32", "0.2.3")
    assert updates.select_update([release(name="FrameShrink-0.2.7-Setup.exe")], "win32", "0.2.3") is None


@pytest.mark.parametrize("field,value", [
    ("size", -1), ("size", 2**40), ("digest", None),
    ("browser_download_url", "https://github.com/not-this-project/download"),
])
def test_checks_release_metadata(field, value):
    item = release()
    item["assets"][0][field] = value
    with pytest.raises(ValueError):
        updates.select_update([item], "win32", "0.1.0")


def test_redirects_are_allowlisted():
    for url in ("http://github.com/", "https://github.com.evil.test/", "file:///private/file"):
        with pytest.raises(ValueError):
            updates._GitHubRedirects().redirect_request(None, None, 302, "", None, url)


def test_download_preserves_old_version_and_never_overwrites(tmp_path, monkeypatch):
    update = updates.select_update([release()], "win32", "0.2.3")
    old = tmp_path / "FrameShrink-0.2.3-Windows-Setup.zip"
    old.write_bytes(b"previous release")
    monkeypatch.setattr(updates, "_open", lambda url: BytesIO(DATA))
    path = updates.download(update, tmp_path, Event())
    assert path.read_bytes() == DATA and path.name == update.name
    with pytest.raises(FileExistsError):
        updates.download(update, tmp_path, Event())
    assert old.read_bytes() == b"previous release"
    assert set(tmp_path.iterdir()) == {old, path}


@pytest.mark.parametrize("payload", [DATA[:-1], DATA + b"!", b"x" * len(DATA)])
def test_bad_digest_or_size_leaves_no_installer(payload, tmp_path, monkeypatch):
    update = updates.select_update([release()], "win32", "0.2.3")
    monkeypatch.setattr(updates, "_open", lambda url: BytesIO(payload))
    with pytest.raises(ValueError):
        updates.download(update, tmp_path, Event())
    assert not list(tmp_path.iterdir())


def test_cancellation_and_filename_race(tmp_path, monkeypatch):
    update = updates.select_update([release()], "win32", "0.2.3")
    monkeypatch.setattr(updates, "_open", lambda url: BytesIO(DATA))
    stop = Event()
    with pytest.raises(InterruptedError):
        updates.download(update, tmp_path, stop, lambda _: stop.set())
    assert not list(tmp_path.iterdir())
    existing = tmp_path / update.name
    with pytest.raises(FileExistsError):
        updates.download(update, tmp_path, Event(), lambda _: existing.write_bytes(b"do not overwrite"))
    assert existing.read_bytes() == b"do not overwrite"
    assert list(tmp_path.iterdir()) == [existing]


@pytest.mark.parametrize("automatic", [True, False])
def test_check_and_confirm_download_in_qt_main_thread(automatic, tmp_path, monkeypatch):
    app = QApplication.instance() or QApplication([])
    parent = QWidget()
    offered = updates.select_update([release()], "win32", "0.2.3")
    checks, results = [], []
    monkeypatch.setattr(updates, "_check", lambda previews: checks.append(previews) or offered)
    monkeypatch.setattr(updates, "_open", lambda url: BytesIO(DATA))
    monkeypatch.setattr(updates.QMessageBox, "question", lambda *args: updates.QMessageBox.StandardButton.Yes)
    monkeypatch.setattr(updates.QFileDialog, "getExistingDirectory", lambda *args: str(tmp_path))
    loop = QEventLoop()

    def done(_parent, title, message):
        results.append((title, message))
        loop.quit()

    monkeypatch.setattr(updates.QMessageBox, "information", done)
    monkeypatch.setattr(updates.QMessageBox, "warning", done)
    updates.check_for_updates(parent, automatic=automatic)
    updates.check_for_updates(parent, automatic=automatic)
    timer = QTimer()
    timer.setSingleShot(True)
    timer.timeout.connect(loop.quit)
    timer.start(5000)
    loop.exec()
    timer.stop()
    app.processEvents()
    assert checks == [not automatic]
    assert results and results[0][0] == "SHA-256 校验通过", results
    assert "双击安装程序升级" in results[0][1]
    assert (tmp_path / offered.name).read_bytes() == DATA
    assert parent._frameshrink_update is None
    parent.close()


def test_offline_startup_is_quiet(monkeypatch):
    app = QApplication.instance() or QApplication([])
    parent = QWidget()
    messages = []

    def offline(previews):
        assert not previews
        raise ConnectionError("offline")

    monkeypatch.setattr(updates, "_check", offline)
    for method in ("warning", "information", "question"):
        monkeypatch.setattr(updates.QMessageBox, method, lambda *args: messages.append(args))
    updates.check_for_updates(parent, automatic=True)
    loop = QEventLoop()
    parent._frameshrink_update.destroyed.connect(loop.quit)
    timer = QTimer()
    timer.setSingleShot(True)
    timer.timeout.connect(loop.quit)
    timer.start(5000)
    loop.exec()
    timer.stop()
    app.processEvents()
    assert not messages
    assert parent._frameshrink_update is None
    parent.close()


def test_update_menu_is_opt_in_and_manual_check_does_not_enable_it(monkeypatch):
    from compressor.ui import MainWindow

    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(MainWindow, "_detect", lambda self: None)
    called = []
    monkeypatch.setattr(updates, "check_for_updates", lambda parent, automatic: called.append(automatic))
    window = MainWindow()
    try:
        tools = next(action.menu() for action in window.menuBar().actions() if action.text() == "工具")
        manual = next(action for action in tools.actions() if action.text().startswith("检查桌面更新"))
        startup = next(action for action in tools.actions() if action.text().startswith("启动时检查"))
        assert not startup.isChecked() and not called
        manual.trigger()
        assert called == [False] and not startup.isChecked()
        startup.trigger()
        assert window.preferences.value("check_updates", False, type=bool)
    finally:
        window.close()
        app.processEvents()


@pytest.mark.parametrize("key,suffix", [
    ("darwin-arm64", "macOS-arm64.dmg"), ("darwin-x86_64", "macOS-x86_64.dmg"),
    ("flatpak", "Linux-x86_64.flatpak"), ("appimage", "Linux-x86_64.AppImage"),
])
def test_choose_offline_package(key, suffix, tmp_path, monkeypatch):
    record = release(platform=key)
    offered = updates.select_update([record], key, "0.2.0")
    assert offered.name.endswith(suffix)
    monkeypatch.setattr(updates, "_open", lambda _: BytesIO(DATA))
    assert updates.download(offered, tmp_path, Event()).read_bytes() == DATA


def test_upgrade_idle_gate_and_watch_race(monkeypatch, tmp_path):
    from types import SimpleNamespace
    from threading import Lock
    from compressor.ui import MainWindow
    from compressor import win_upgrade

    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(MainWindow, "_detect", lambda self: None)
    window = MainWindow()
    assert not window.control_timer.isActive() and not window.backup_timer.isActive()
    for field in ("busy", "analysis_active", "analysis_pending", "preview_active"):
        monkeypatch.setattr(window, field, True, raising=False)
        assert not updates.idle(window, install=lambda: pytest.fail("busy upgrade"))
        setattr(window, field, [] if field == "analysis_pending" else False)
    runner = SimpleNamespace(lock=Lock(), active={}, remote_jobs=set(), stopping=Event())
    panel = window.watch_panel
    panel.runner = runner
    monkeypatch.setattr(updates.sys, "platform", "win32")
    monkeypatch.setattr(updates.sys, "frozen", True, raising=False)
    monkeypatch.setattr(updates, "_windows_portable", lambda: False)
    calls = []
    monkeypatch.setattr(win_upgrade, "handoff", lambda *args: calls.append(args))
    update = updates.select_update([release()], "win32", "0.2.5")
    def race(*_):
        runner.active["new"] = True
        return updates.QMessageBox.StandardButton.Yes
    monkeypatch.setattr(updates.QMessageBox, "question", race)
    assert not updates.offer_install(window, tmp_path / update.name, update)
    assert not calls and not runner.stopping.is_set()
    runner.active.clear()
    monkeypatch.setattr(panel, "shutdown", lambda: False)
    assert updates.idle(window, install=window.save_for_update)
    assert runner.stopping.is_set() and panel.closing
    panel.runner = None
    app.processEvents()


def test_upgrade_keeps_preferences_and_unopened_queue(tmp_path, monkeypatch):
    from compressor.ui import MainWindow
    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(MainWindow, "_detect", lambda self: None)
    w = MainWindow()
    w.preferences.setValue("watch_folder_v1", '{"enabled":false,"preset":"test"}')
    w.preferences.setValue("queue_backup", '{"destinations":{"clip":"pending"}}')
    w.target.setValue(75)
    w.resume_check.setChecked(True)
    w.budget.setValue(32)
    w.output.setText(str(tmp_path))
    w.output_name.setText("{name}-保存")
    w.preview_updates.setChecked(True)
    w.save_for_update()
    w.close()
    app.processEvents()
    after = MainWindow()
    assert after.target.value() == 75 and after.budget.value() == 32
    assert after.resume_check.isChecked() and after.output_name.text() == "{name}-保存"
    assert after.output.text() == str(tmp_path) and after.preview_updates.isChecked()
    assert after.watch_panel.rule["preset"] == "test"
    assert json.loads(after.saved_queue)["destinations"] == {"clip": "pending"}
    after.close()
    app.processEvents()


def test_static_inventory_invalidated_by_library_or_encoder_change(tmp_path, monkeypatch):
    from compressor import hardware
    monkeypatch.setattr(hardware.sys, "platform", "win32")
    binary = tmp_path / "ffmpeg.exe"
    binary.touch()
    calls = []
    def load(binary, report):
        calls.append(1)
        report.update(decoders=["h264"], hwaccels=["cuda"], pixel_formats={"h264_nvenc":["nv12"]})
    monkeypatch.setattr(hardware, "_codec_metadata", load)
    def probe():
        report = {"encoders":["h264_nvenc"], "devices":[{"kind":"nvenc", "encoders":["h264_nvenc"]}]}
        hardware._inventory(binary, report)
        assert report["pixel_formats"]["h264_nvenc"] == ["nv12"]
    probe()
    probe()
    assert len(calls) == 1
    (tmp_path / "avutil-63.dll").touch()
    probe()
    binary.write_bytes(b"new version")
    probe()
    assert len(calls) == 3
