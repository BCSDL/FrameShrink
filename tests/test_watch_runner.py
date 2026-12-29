"""Exercise the actual Qt scheduler, SQLite backlog and verified FFmpeg entry points."""
from dataclasses import asdict
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication, QDialogButtonBox

from compressor.activity import ActivitySample
from compressor.planner import Settings
from compressor.ui import MainWindow
from compressor.control import TaskControl
from compressor.watch_runner import Devices, MIN_BUDGET, WatchControl, WatchRunner, completed_output, output_for
from compressor.watchfolder import WatchFolder


class Monitor:
    def __init__(self):
        self.current = ActivitySample(cpu_percent=4, gpu_percent=2, idle_seconds=1000)
        self.samples = 0

    def sample(self, *, encoding):
        self.samples += 1
        return self.current

    def close(self):
        pass


@pytest.fixture
def app():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def monitor(monkeypatch):
    result = Monitor()
    monkeypatch.setattr("compressor.watch_runner.ActivityMonitor", lambda: result)
    return result


def wait_for(app, predicate, timeout=12, details=None):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        app.processEvents()
        if predicate():
            return
        time.sleep(.01)
    pytest.fail("timed out waiting for watched job" + (": " + repr(details()) if details else ""))


def new_rule(source, **options):
    settings = Settings(mode="orient", orientation_method="metadata", orientation_rotation=90,
                        acceleration="cpu", resource_percent=74, workers=2)
    return dict(source=str(source), enabled=True, output_name="{name}_portrait", busy_policy="wait",
                generation="test", preset=asdict(settings), **options)


def packets(path):
    out = subprocess.check_output([
        "ffprobe", "-v", "error", "-show_packets", "-show_data_hash", "sha256",
        "-show_entries", "packet=stream_index,pts,dts,data_hash", "-of", "json", str(path),
    ])
    return json.loads(out)["packets"]


@pytest.mark.integration
def test_real_recording_two_exports_verify_and_recover_without_second_encode(tmp_path, app, monitor):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg and ffprobe required")
    source = tmp_path / "录制"
    source.mkdir()
    (source / "preexisting.mp4").write_bytes(b"not a new arrival")
    rule = new_rule(source)
    db = tmp_path / "watch.db"
    output = source / "FrameShrink"
    runner = WatchRunner(rule, tmp_path, interval=.04, settle_seconds=.12, database=db)
    log = []
    runner.message.connect(log.append)
    controls = lambda: [*log, *runner.recent]
    file = source / "recording.mp4"
    other = source / "recording-2.mp4"
    runner.start()
    try:
        wait_for(app, lambda: monitor.samples > 0)
        command = ["ffmpeg", "-hide_banner", "-v", "error", "-re", "-f", "lavfi", "-i",
                   "testsrc2=s=96x64:r=30:d=2", "-f", "lavfi", "-i",
                   "sine=frequency=440:sample_rate=48000:duration=2",
                   "-c:v", "libx264", "-preset", "fast", "-threads", "1", "-c:a", "aac", str(file)]
        with subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)) as recording:
            wait_for(app, lambda: file.exists() or recording.poll() is not None)
            assert file.exists() and recording.poll() is None
            # Simulate a recorder whose handle stays open even when the MP4 header is unchanged.
            # Its first stable sample must not be handed to ffprobe.
            deadline = time.monotonic() + .4
            while time.monotonic() < deadline:
                app.processEvents()
                with runner.lock:
                    assert not runner.active
                time.sleep(.01)
            assert recording.wait(timeout=12) == 0, recording.stderr.read()
        shutil.copyfile(file, other)
        wait_for(app, lambda: len(runner.recent) >= 2, timeout=35, details=controls)
    finally:
        runner.stop()
        assert runner.wait(12000)
    assert all("已校验" in status for status in runner.recent), controls()
    assert sorted(p.name for p in output.glob("*.mp4")) == ["recording-2_portrait.mp4", "recording_portrait.mp4"]
    assert not (output / "FrameShrink").exists()
    for path in (file, other):
        saved = output / f"{path.stem}_portrait.mp4"
        meta = json.loads(saved.with_name(saved.name + ".report.json").read_text("utf8"))
        assert meta["settings"]["orientation_rotation"] == 90
        assert meta["settings"]["resource_percent"] == 74
        assert meta["watch_item"] and meta["bytes"] == saved.stat().st_size == path.stat().st_size
        assert packets(path) == packets(saved)
    # Restore the exact crash window between publication and the SQLite acknowledgement.
    with sqlite3.connect(db) as dbh:
        dbh.execute("UPDATE watched_files SET state='pending' WHERE name=?", (os.path.normcase(file.name),))
    scanner = WatchFolder(db, source, output, settle_seconds=0)
    item, = scanner.poll()
    stat_before = item.destination.stat()
    assert completed_output(item) == item.destination
    restarted = WatchRunner(rule, tmp_path, interval=.04, settle_seconds=0, database=db)
    restarted.start()
    try:
        wait_for(app, lambda: bool(restarted.recent), details=lambda: restarted.recent)
        assert any("恢复交付" in status for status in restarted.recent)
        assert not scanner.poll()
    finally:
        restarted.stop()
        assert restarted.wait(12000)
    assert item.destination.stat().st_mtime_ns == stat_before.st_mtime_ns
    assert len(list(output.glob("*.mp4"))) == 2


def test_live_minimum_wait_preset_and_manual_pause(tmp_path, app, monitor, monkeypatch):
    source = tmp_path / "recordings"
    source.mkdir()
    rule = new_rule(source)
    rule["busy_policy"] = "minimum"
    monitor.current = ActivitySample(cpu_percent=97, gpu_percent=0, idle_seconds=1)
    runner = WatchRunner(rule, tmp_path / "default", interval=.025, settle_seconds=0,
                         database=tmp_path / "watch.db")
    controls = []
    gate = threading.Event()

    def hold_worker(scanner, job, rule):
        controls.append(job.control)
        while not gate.wait(.02):
            if job.control.is_set():
                return None
        scanner.acknowledge(job.item)
        return "finished"

    monkeypatch.setattr(runner, "_process", hold_worker)
    runner.start()
    try:
        wait_for(app, lambda: monitor.samples > 0)
        runner.set_flag(runner.manual, True)
        for name in ("one.mp4", "two.mp4"):
            (source / name).write_bytes(b"ready")
        wait_for(app, lambda: monitor.samples >= 4)
        assert controls == []
        runner.set_flag(runner.manual, False)
        wait_for(app, lambda: len(controls) == 1)
        assert controls[0].percent == MIN_BUDGET and not controls[0].paused
        runner.update_rule(dict(rule, busy_policy="wait"))
        wait_for(app, lambda: controls[0].paused)
        assert len(controls) == 1
        monitor.current = ActivitySample(cpu_percent=10, gpu_percent=0, idle_seconds=600)
        runner.wake.set()
        wait_for(app, lambda: len(controls) == 2 and not controls[0].paused)
        assert all(control.percent == 74 for control in controls)
        # The second file can finish probing first and take the only GPU.
        with runner.lock:
            second = next(job for job in runner.active.values() if job.control is controls[1])
            second.has_device = True
        monitor.current = ActivitySample(cpu_percent=99, gpu_percent=0, idle_seconds=2)
        runner.update_rule(rule)
        wait_for(app, lambda: all(control.percent == MIN_BUDGET for control in controls)
                 and sum(not control.paused for control in controls) == 1)
        assert controls[0].paused and not controls[1].paused
        monitor.current = ActivitySample(cpu_percent=5, gpu_percent=0, idle_seconds=600)
        runner.wake.set()
        wait_for(app, lambda: all(control.percent == 74 and not control.paused for control in controls))
        runner.set_flag(runner.manual, True)
        assert all(control.paused for control in controls)
        runner.set_flag(runner.paused, True)
        runner.set_flag(runner.manual, False)
        before = monitor.samples
        wait_for(app, lambda: monitor.samples > before + 1)
        assert all(control.paused for control in controls)
        runner.set_flag(runner.paused, False)
        wait_for(app, lambda: all(not control.paused for control in controls))
        gate.set()
        wait_for(app, lambda: len(runner.recent) == 2)
    finally:
        gate.set()
        runner.stop()
        assert runner.wait(12000)


def test_all_output_locations_are_resolved_from_saved_rule(tmp_path):
    rule = new_rule(tmp_path / "录屏")
    default = tmp_path / "默认"
    assert output_for(rule, default) == tmp_path / "录屏" / "FrameShrink"
    assert output_for(dict(rule, output_mode="default"), default) == default
    assert output_for(dict(rule, output_mode="custom", custom_output=str(tmp_path / "成品")), default) == tmp_path / "成品"


def test_busy_during_copy_or_changed_recording_cannot_publish(tmp_path):
    from compressor.engine import publish_verified
    source = tmp_path / "incoming"
    source.mkdir()
    out = tmp_path / "out"
    out.mkdir()
    scanner = WatchFolder(tmp_path / "db", source, out, settle_seconds=0)
    scanner.poll()
    movie = source / "a.mkv"
    movie.write_bytes(b"old frames")
    scanner.poll()
    item, = scanner.poll()
    candidate = tmp_path / "stage.mkv"
    candidate.write_bytes(b"already validated output")
    with movie.open("ab") as writer:
        with pytest.raises(RuntimeError, match="源视频"):
            publish_verified(candidate, out / "a.mkv", WatchControl(10, scanner, item))
        writer.write(b"new frames")
    with pytest.raises(RuntimeError, match="源视频"):
        publish_verified(candidate, out / "a.mkv", WatchControl(70, scanner, item))
    assert not (out / "a.mkv").exists()
    scanner.poll()
    new_item, = scanner.poll()
    assert new_item.key != item.key


def test_saved_mixed_device_filters_and_simultaneous_jobs(monkeypatch):
    available = [
        {"kind": "nvenc", "name": "GPU", "index": 0, "encoders": ["h264_nvenc"], "usable": True},
        {"kind": "qsv", "name": "iGPU", "index": 1, "encoders": ["h264_qsv"], "usable": True},
        {"kind": "cpu", "name": "CPU", "index": 0, "encoders": ["libx264"], "usable": True},
    ]
    monkeypatch.setattr("compressor.watch_runner.engine.capabilities", lambda: {"devices": available})
    pool = Devices()
    mixed = SimpleNamespace(video_codec="h264", settings=Settings(acceleration="mixed",
                            selected_devices=["qsv:1", "nvenc:0"]))
    control = TaskControl()
    both = threading.Barrier(2)

    def acquire():
        with pool.acquire(mixed, None, control) as device:
            both.wait(5)
            return device["kind"]

    with ThreadPoolExecutor(2) as threads:
        futures = [threads.submit(acquire) for _ in range(2)]
        assert {f.result(timeout=8) for f in futures} == {"qsv", "nvenc"}
    single = SimpleNamespace(video_codec="h264", settings=Settings(acceleration="gpu"))
    with pool.acquire(single, ["qsv", 1, "iGPU"], control) as device:
        assert device["kind"] == "qsv"
    with pytest.raises(ValueError, match="不可用"):
        with pool.acquire(single, ["qsv", 1, "removed"], control):
            pytest.fail("an unavailable selected GPU was admitted")


@pytest.mark.integration
def test_main_window_saved_preset_and_manual_queue_are_independent(tmp_path, app, monitor, monkeypatch):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg and ffprobe required")
    source = tmp_path / "recordings"
    source.mkdir()
    sample = tmp_path / "manual.mkv"
    subprocess.run([
        "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=160x90:r=24:d=2",
        "-f", "lavfi", "-i", "sine=sample_rate=48000:duration=2",
        "-c:v", "libx264", "-crf", "2", "-threads", "1", "-c:a", "aac", str(sample)
    ], check=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    output = tmp_path / "subscribed-output"
    manual_out = tmp_path / "manual-export"
    monkeypatch.setattr(MainWindow, "_detect", lambda self: None)
    monkeypatch.setattr("compressor.watch_panel.WatchRunner",
                        lambda rule, default_folder, parent: WatchRunner(
                            rule, default_folder, parent, interval=.04, settle_seconds=.05, database=tmp_path / "ui.db"))
    window = MainWindow()
    window.show()
    panel = window.watch_panel
    try:
        window.add_files([str(sample)])
        wait_for(app, lambda: str(sample) in window.infos and not window.analysis_active, timeout=15)
        window.mode.setCurrentIndex(window.mode.findData("size"))
        window.target.setValue(.08)
        window.units.setCurrentIndex(window.units.findData(1024**2))
        window.device_mode.setCurrentIndex(window.device_mode.findData("cpu"))
        window.budget.setValue(71)
        window.output_name.setText("{name}_watch")
        window.settings.preset = "fast"
        window.output.setText(str(manual_out))

        def configure_dialog():
            dlg = panel.dialog
            dlg.enabled.setChecked(True)
            dlg.source.setText(str(source))
            dlg.output_mode.setCurrentIndex(dlg.output_mode.findData("custom"))
            dlg.custom_output.setText(str(output))
            dlg.buttons.button(QDialogButtonBox.StandardButton.Save).click()

        QTimer.singleShot(0, configure_dialog)
        window.watch_button.click()
        wait_for(app, lambda: monitor.samples > 0)
        assert panel.rule["preset"]["target_bytes"] == int(.08 * 1024**2)
        assert panel.rule["preset"]["resource_percent"] == 71
        window.mode.setCurrentIndex(window.mode.findData("quality"))
        window.budget.setValue(31)
        window.output_name.setText("{name}_manual")
        recording = source / "001.mkv"
        shutil.copyfile(sample, recording)
        dest = output / "001_watch.mkv"
        wait_for(app, lambda: any("已校验" in line or "失败" in line for line in panel.rows),
                 timeout=45, details=lambda: panel.rows)
        assert dest.exists(), panel.rows
        report = json.loads(Path(str(dest) + ".report.json").read_text("utf8"))
        assert report["settings"]["mode"] == "size"
        assert report["settings"]["resource_percent"] == 71
        assert 0 < dest.stat().st_size < report["target_bytes"] == int(.08 * 1024**2)
        assert report["watch_item"] and Path(report["source"]) == recording
        assert report["frames_verified"] == 48
        assert window.paths == [str(sample)] and window.table.rowCount() == 1
        assert window.mode.currentData() == "quality" and window.budget.value() == 31
        assert window.output.text() == str(manual_out) and not manual_out.exists()
        assert str(recording) not in window.preferences.value("queue_backup", "")
    finally:
        window.close()
        wait_for(app, lambda: panel.runner is None or not panel.runner.isRunning())
        window.close()
        # QSettings can otherwise flush after pytest has already removed its
        # private directory. Dispose the window before the delayed close timer.
        window.preferences.sync()
        window.deleteLater()
        from PySide6.QtCore import QCoreApplication, QEvent
        QCoreApplication.sendPostedEvents(window, QEvent.Type.DeferredDelete)
