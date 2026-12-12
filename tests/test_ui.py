import os
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from pathlib import Path
import time

from PySide6.QtWidgets import QApplication

from compressor.planner import Settings
from compressor.ui import AdvancedDialog, MainWindow
from test_planner import media


def test_advanced_defaults_preserve_specifications():
    app = QApplication.instance() or QApplication([])
    dialog = AdvancedDialog(Settings())
    settings = dialog.value()
    assert settings.video_codec == "source"
    assert settings.output_container == "source"
    assert settings.audio_policy == "auto"
    assert settings.preset == "best"
    assert settings.width == settings.height == 0
    assert settings.frame_rate == ""
    assert settings.pixel_format == "source"
    assert settings.strict is True
    assert settings.fit_strategy == "first_below"
    assert settings.decode_mode == "auto"
    assert settings.nvenc_split == "forced"
    assert settings.validation_mode == "auto"
    dialog.close()


def test_file_analysis_and_mode_changes_use_real_ui_signals(tmp_path, monkeypatch):
    app = QApplication.instance() or QApplication([])
    source = tmp_path / "source.mkv"
    source.write_bytes(b"synthetic UI fixture")
    info = media()
    info.path = str(source)
    monkeypatch.setattr("compressor.ui.probe", lambda *args, **kwargs: info)
    monkeypatch.setattr(MainWindow, "_detect", lambda self: None)
    window = MainWindow()
    window.add_files([str(source)])
    deadline = time.monotonic() + 5
    while str(source) not in window.infos and time.monotonic() < deadline:
        app.processEvents()
        time.sleep(.01)
    assert str(source) in window.infos
    assert window.table.rowCount() == 1
    assert "h264" in window.preview.toPlainText()
    assert window._current_settings().process_audio is False
    window.mode.setCurrentIndex(1)
    app.processEvents()
    assert window._current_settings().mode == "quality"
    assert not window.target.isEnabled()
    assert window.target_row.isHidden()
    assert window.audio_check.isEnabled()
    assert "无损" in window.preview.toPlainText()
    deadline = time.monotonic() + 5
    while any(w.isRunning() for w in window.background) and time.monotonic() < deadline:
        app.processEvents()
        time.sleep(.01)
    window.close()


def test_queue_resize_headers_fit_and_controls_stay_inside(monkeypatch):
    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(MainWindow, "_detect", lambda self: None)
    window = MainWindow()
    window.show()
    for width, height in ((1020, 780), (1270, 930), (1600, 1000)):
        window.resize(width, height)
        app.processEvents()
        header = window.table.horizontalHeader()
        for index in range(1, 6):
            text = window.table.horizontalHeaderItem(index).text()
            assert header.sectionSize(index) >= header.fontMetrics().horizontalAdvance(text) + 16
        assert header.sectionSize(0) >= 180
        buttons = [window.pause_button, window.finish_button, window.cancel_button, window.start_button]
        for button in buttons:
            rect = button.rect()
            assert window.rect().contains(button.mapTo(window, rect.topLeft()))
            assert window.rect().contains(button.mapTo(window, rect.bottomRight()))
        assert not window.table.wordWrap()
        # The full-width queue needs enough vertical space for its actual table
        # and monitor, including at the minimum window size.
        assert window.metrics_label.geometry().top() > window.table.geometry().bottom()
    window.close()


def test_analysis_stays_active_until_queued_result_is_delivered(tmp_path, monkeypatch):
    from PySide6.QtWidgets import QMessageBox
    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(MainWindow, "_detect", lambda self: None)
    source = tmp_path / "queued-result.mkv"
    source.write_bytes(b"fixture")
    info = media()
    info.path = str(source)
    monkeypatch.setattr("compressor.ui.probe", lambda *a, **k: info)
    messages = []
    monkeypatch.setattr(QMessageBox, "information", lambda *args: messages.append(args[1]))
    window = MainWindow()
    window.add_files([str(source)])
    assert window.analysis_worker.wait(5000)
    assert not window.analysis_worker.isRunning()
    assert window.analysis_active
    window._start()
    assert messages == ["分析进行中"]
    deadline = time.monotonic() + 5
    while window.analysis_active and time.monotonic() < deadline:
        app.processEvents()
        time.sleep(.01)
    assert str(source) in window.infos
    assert not window.analysis_active
    window.close()


def test_open_logs_uses_fixed_directory(monkeypatch):
    from compressor.journal import log_directory
    from PySide6.QtGui import QDesktopServices
    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(MainWindow, "_detect", lambda self: None)
    opened = []
    monkeypatch.setattr(QDesktopServices, "openUrl", lambda url: opened.append(url.toLocalFile()))
    window = MainWindow()
    window._open_logs()
    assert opened == [str(log_directory()).replace("\\", "/")]
    assert log_directory().is_dir()
    window.close()


def test_split_modes_show_only_relevant_limits_and_preserve_manual_name(monkeypatch):
    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(MainWindow, '_detect', lambda self: None)
    window = MainWindow()
    window.show()
    for mode, size_visible, time_visible in (('split_size', True, False), ('split_time', False, True), ('split_both', True, True)):
        window.mode.setCurrentIndex(window.mode.findData(mode))
        app.processEvents()
        assert window.target_row.isVisible() == size_visible
        assert window.split_time_row.isVisible() == time_visible
        assert not window.audio_check.isVisible()
        assert not window.device_mode.isEnabled()
        assert not window.advanced_button.isEnabled()
        assert window.start_button.text() == '开始拆分  →'
    window.split_time.setValue(1.25)
    assert window._current_settings().split_seconds == 75
    assert window.output_name.text() == '{name}_split'
    window.output_name.setText('my-manual-name')
    window.mode.setCurrentIndex(window.mode.findData('size'))
    assert window.output_name.text() == 'my-manual-name'
    assert window.device_mode.isEnabled() and window.advanced_button.isEnabled()
    window.close()


def test_split_controls_fit_minimum_window_with_application_font(monkeypatch):
    from PySide6.QtGui import QFont
    app = QApplication.instance() or QApplication([])
    original_font = app.font()
    app.setFont(QFont('Microsoft YaHei UI', 10))
    monkeypatch.setattr(MainWindow, '_detect', lambda self: None)
    window = MainWindow()
    try:
        window.show()
        for width in (1020, 1270, 1600):
            window.resize(width, 780)
            for mode in ('split_size', 'split_time', 'split_both'):
                window.mode.setCurrentIndex(window.mode.findData(mode))
                app.processEvents()
                assert window.options_scroll.horizontalScrollBar().maximum() == 0
                if window.split_time_row.isVisible():
                    assert window.split_time.height() < 90
    finally:
        window.close()
        app.setFont(original_font)


def test_queue_recovery_reanalyzes_and_preserves_settings(tmp_path, monkeypatch):
    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(MainWindow, "_detect", lambda self: None)
    source = tmp_path / "recover.mkv"
    source.write_bytes(b"fixture")
    info = media()
    info.path = str(source)
    monkeypatch.setattr("compressor.ui.probe", lambda *a, **k: info)
    window = MainWindow()
    window.budget.setValue(25)
    window.units.setCurrentIndex(window.units.findData(1000**2))
    window.target.setValue(123.123)
    window.resume_check.setChecked(True)
    window.settings.fit_strategy = "close"
    window.add_files([str(source)])
    deadline = time.monotonic() + 5
    while any(w.isRunning() for w in window.background) and time.monotonic() < deadline:
        app.processEvents()
        time.sleep(.01)
    window.close()
    recovered = MainWindow()
    assert recovered.saved_queue
    recovered._restore_queue()
    deadline = time.monotonic() + 5
    while (str(source) not in recovered.infos or any(w.isRunning() for w in recovered.background)) and time.monotonic() < deadline:
        app.processEvents()
        time.sleep(.01)
    assert recovered.paths == [str(source)]
    assert str(source) in recovered.infos
    assert recovered._current_settings().target_bytes == 123_123_000
    assert recovered._current_settings().resume_segments
    recovered.mode.setCurrentIndex(recovered.mode.findData("split_time"))
    assert not recovered._current_settings().resume_segments
    recovered.mode.setCurrentIndex(recovered.mode.findData("size"))
    assert recovered._current_settings().resource_percent == 25
    assert recovered._current_settings().fit_strategy == "close"
    assert not recovered.busy
    recovered.close()


def test_binary_default_size_mode_visibility_and_mouse_arrows(monkeypatch):
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QStyle, QStyleOptionSpinBox
    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(MainWindow, "_detect", lambda self: None)
    window = MainWindow()
    window.show()
    app.processEvents()
    assert window.units.currentData() == 1024**2
    assert window._current_settings().target_bytes == 100 * 1024**2
    for widget in (window.target, window.workers):
        before = widget.value()
        for control, expected in ((QStyle.SubControl.SC_SpinBoxUp, before + widget.singleStep()),
                                  (QStyle.SubControl.SC_SpinBoxDown, before)):
            option = QStyleOptionSpinBox()
            widget.initStyleOption(option)
            rect = widget.style().subControlRect(QStyle.ComplexControl.CC_SpinBox, option, control, widget)
            assert rect.width() >= 24
            QTest.mouseClick(widget, Qt.MouseButton.LeftButton, pos=rect.center())
            app.processEvents()
            assert widget.value() == expected
    window.target.setValue(123.456)
    window.mode.setCurrentIndex(window.mode.findData("quality"))
    app.processEvents()
    assert window.target_row.isHidden()
    window.mode.setCurrentIndex(window.mode.findData("size"))
    app.processEvents()
    assert window.target_row.isVisible()
    assert window.target.value() == 123.456
    window.units.setCurrentIndex(window.units.findData(1000**2))
    assert window._current_settings().target_bytes == 123456000
    assert "1,000,000" in window.mode_note.text()
    dialog = AdvancedDialog(window.settings, window)
    dialog.show()
    app.processEvents()
    for control, expected in ((QStyle.SubControl.SC_SpinBoxUp, 1), (QStyle.SubControl.SC_SpinBoxDown, 0)):
        option = QStyleOptionSpinBox()
        dialog.quality.initStyleOption(option)
        rect = dialog.quality.style().subControlRect(QStyle.ComplexControl.CC_SpinBox, option, control, dialog.quality)
        QTest.mouseClick(dialog.quality, Qt.MouseButton.LeftButton, pos=rect.center())
        app.processEvents()
        assert dialog.quality.value() == expected
    dialog.close()
    window.close()


def test_native_ui_can_complete_a_real_encoding_job(tmp_path, monkeypatch):
    import subprocess
    import json
    app = QApplication.instance() or QApplication([])
    source = tmp_path / "real-ui-source.mkv"
    subprocess.run(["ffmpeg", "-hide_banner", "-v", "error", "-y", "-f", "lavfi", "-i",
                    "testsrc2=size=160x90:rate=24:duration=1", "-c:v", "libx264", "-crf", "12",
                    "-preset", "fast", str(source)], check=True,
                   creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    monkeypatch.setattr(MainWindow, "_detect", lambda self: None)
    window = MainWindow()
    window.add_files([str(source)])
    deadline = time.monotonic() + 15
    while (str(source) not in window.infos or any(w.isRunning() for w in window.background)) and time.monotonic() < deadline:
        app.processEvents()
        time.sleep(.01)
    assert str(source) in window.infos
    window.device_mode.setCurrentIndex(window.device_mode.findData("cpu"))
    window.mode.setCurrentIndex(window.mode.findData("quality"))
    window.settings.preset = "fast"
    window.output.setText(str(tmp_path / "output"))
    window._start()
    assert window.busy
    deadline = time.monotonic() + 45
    while window.busy and time.monotonic() < deadline:
        app.processEvents()
        time.sleep(.01)
    assert not window.busy, window.log.toPlainText()
    assert str(source) in window.results, window.log.toPlainText()
    result = window.results[str(source)]
    report = json.loads(Path(result["report_path"]).read_text(encoding="utf-8"))
    assert report["checks"]["lossless_pixels"] is True
    assert window.table.item(0, 2).text() == "完成 · 已校验"
    assert window.job_metrics[str(source)]["frame"] == 24
    assert window.table.item(0, 4).text() == "24"
    assert window.table.item(0, 5).text() == "完成"
    assert "[成功]" in Path(result["log_path"]).read_text(encoding="utf-8")
    window.close()


def test_native_pause_budget_resume_and_cancel_buttons(tmp_path, monkeypatch):
    import subprocess
    from compressor import engine
    app = QApplication.instance() or QApplication([])
    source = tmp_path / "pause-ui.mkv"
    subprocess.run(["ffmpeg", "-hide_banner", "-v", "error", "-y", "-f", "lavfi", "-i",
                    "testsrc2=size=160x90:rate=24:duration=4", "-c:v", "libx264", "-preset", "fast", str(source)],
                   check=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    monkeypatch.setattr(MainWindow, "_detect", lambda self: None)
    original = engine.build_command
    def paced(*args, **kwargs):
        command = original(*args, **kwargs)
        if not kwargs.get("preflight"):
            command.insert(command.index("-i"), "-re")
        return command
    monkeypatch.setattr(engine, "build_command", paced)
    window = MainWindow()
    window.add_files([str(source)])
    def pump_until(condition, seconds=10):
        deadline = time.monotonic() + seconds
        while not condition() and time.monotonic() < deadline:
            app.processEvents()
            time.sleep(.01)
        assert condition(), window.log.toPlainText()
    pump_until(lambda: str(source) in window.infos and not window.analysis_worker.isRunning())
    window.device_mode.setCurrentIndex(window.device_mode.findData("cpu"))
    window.mode.setCurrentIndex(window.mode.findData("quality"))
    window.settings.preset = "fast"
    window.output.setText(str(tmp_path / "output"))
    window._start()
    pump_until(lambda: window.job_metrics.get(str(source), {}).get("frame", 0) >= 3)
    window.pause_button.click()
    assert window.encoding_worker.cancel.paused
    assert window.table.item(0, 2).text() == "已暂停"
    window.background_button.click()
    assert window.encoding_worker.cancel.percent == 25
    assert window.budget.isEnabled()
    clock = window.encoding_worker.cancel.active_clock()
    time.sleep(.3)
    assert window.encoding_worker.cancel.active_clock() == clock
    before = window.job_metrics[str(source)]["frame"]
    window.pause_button.click()
    assert not window.encoding_worker.cancel.paused
    pump_until(lambda: window.job_metrics[str(source)]["frame"] > before)
    window.pause_button.click()
    window.cancel_button.click()
    pump_until(lambda: not window.busy)
    assert window.table.item(0, 2).text() == "取消"
    assert not list((tmp_path / "output").glob("*.mkv"))
    assert not list((tmp_path / "output").glob(".frameshrink-*"))
    window.close()
