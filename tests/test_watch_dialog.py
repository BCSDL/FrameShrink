import os
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QTime
from PySide6.QtWidgets import QApplication, QDialog, QDialogButtonBox, QPushButton

from compressor.watch_dialog import WatchDialog


def select(combo, value):
    combo.setCurrentIndex(combo.findData(value))


def test_capture_preset_output_choices_and_overnight_schedule(tmp_path, monkeypatch):
    app = QApplication.instance() or QApplication([])
    source = tmp_path / "recordings"
    source.mkdir()
    default = tmp_path / "default"
    dialog = WatchDialog({}, "压缩 · 300 MiB · 60%", str(default))
    dialog.show()
    app.processEvents()
    dialog.enabled.setChecked(True)
    monkeypatch.setattr("compressor.watch_dialog.QFileDialog.getExistingDirectory",
                        lambda *_: str(source))
    button = next(b for b in dialog.findChildren(QPushButton)
                  if b.accessibleName() == "选择监视文件夹")
    button.click()
    assert dialog.use_current_preset()
    assert dialog.source.text() == str(source)
    assert str(source / "FrameShrink") in dialog.output_preview.text()
    select(dialog.output_mode, "default")
    assert str(default) in dialog.output_preview.text()
    select(dialog.output_mode, "custom")
    dialog.custom_output.setText(str(tmp_path / "finished"))
    select(dialog.busy_policy, "idle")
    assert dialog.idle_minutes.isVisible()
    dialog.idle_minutes.setValue(12)
    dialog.window_enabled.setChecked(True)
    dialog.start_time.setTime(QTime(22, 30))
    dialog.end_time.setTime(QTime(5, 45))
    assert dialog.time_note.text() == "次日结束"
    dialog.buttons.button(QDialogButtonBox.StandardButton.Save).click()
    assert dialog.result() == QDialog.DialogCode.Accepted
    assert dialog.value() == {
        "enabled": True, "source": str(source), "custom_output": str(tmp_path / "finished"),
        "priority_apps": "", "shared_queue": False,
        "output_mode": "custom", "busy_policy": "idle", "busy_percent": 70,
        "idle_minutes": 12, "window_enabled": True, "start_minute": 1350, "end_minute": 345,
    }
    assert not Path(dialog.value()["custom_output"]).exists()


def test_editing_rule_preserves_saved_preset_until_explicitly_replaced(tmp_path):
    app = QApplication.instance() or QApplication([])
    config = {"source": str(tmp_path), "enabled": True, "preset": {"mode": "speed"},
              "busy_policy": "minimum"}
    dialog = WatchDialog(config, "压缩 · 400 MiB", str(tmp_path / "default"), "等待录制结束",
                         saved_preset_summary="仅变速 · 2×")
    dialog.show()
    app.processEvents()
    assert not dialog.use_current_preset()
    assert dialog.preset_preview.text() == "仅变速 · 2×"
    assert not dialog.idle_minutes.isVisible()
    requested = []
    dialog.pause_requested.connect(lambda: requested.append(True))
    dialog.pause_button.click()
    assert requested == [True]
    dialog.set_paused(True)
    assert dialog.pause_button.text() == "继续自动队列"
    dialog.set_queue(["处理中 18% · 第一段.mp4", "待处理 · 第二段.mkv"])
    assert dialog.queue_view.isReadOnly()
    assert dialog.queue_view.toPlainText().splitlines() == ["处理中 18% · 第一段.mp4", "待处理 · 第二段.mkv"]
    dialog.set_status("等待硬件空闲")
    assert dialog.live_status.text() == "等待硬件空闲"
    dialog.set_status("")
    assert not dialog.live_status.isVisible()
    select(dialog.preset_choice, "current")
    assert dialog.use_current_preset() and dialog.preset_preview.text() == "压缩 · 400 MiB"
    assert dialog.value()["preset"] == config["preset"]
    dialog.reject()


def test_invalid_enabled_rule_and_disabling_an_unavailable_source(tmp_path):
    app = QApplication.instance() or QApplication([])
    config = {"enabled": True, "source": str(tmp_path), "output_mode": "custom",
              "custom_output": str(tmp_path)}
    dialog = WatchDialog(config, "当前", str(tmp_path / "default"))
    dialog.show()
    app.processEvents()
    dialog.accept()
    assert dialog.error.isVisible() and "相同" in dialog.error.text()
    dialog.custom_output.setText(str(tmp_path / "export"))
    dialog.window_enabled.setChecked(True)
    dialog.end_time.setTime(dialog.start_time.time())
    dialog.accept()
    assert "起止时间" in dialog.error.text()
    dialog.source.setText(str(tmp_path / "offline"))
    dialog.accept()
    assert "监视文件夹" in dialog.error.text()
    dialog.enabled.setChecked(False)
    dialog.accept()
    assert dialog.result() == QDialog.DialogCode.Accepted
    assert not dialog.value()["enabled"]
