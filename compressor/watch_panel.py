"""Connect the auto queue to the desktop window without changing the manual queue."""
from __future__ import annotations

from dataclasses import asdict
import json
from pathlib import Path
import uuid

from PySide6.QtCore import QObject, QTimer, QStandardPaths
from PySide6.QtWidgets import QDialog, QMessageBox

from .watch_dialog import WatchDialog
from .watch_runner import WatchRunner, output_candidate


class WatchPanel(QObject):
    def __init__(self, window):
        super().__init__(window)
        self.window = window
        movies = QStandardPaths.writableLocation(QStandardPaths.StandardLocation.MoviesLocation)
        self.default_output = str(Path(movies or Path.home()) / "FrameShrink")
        self.dialog = self.runner = None
        self.closing = False
        self.rows, self.failed = [], 0
        self.status = "监视尚未启用"
        try:
            self.rule = json.loads(window.preferences.value("watch_folder_v1", "{}"))
            if not isinstance(self.rule, dict):
                raise ValueError()
        except (TypeError, ValueError):
            self.rule = {}
        self.refresh()
        QTimer.singleShot(0, self.start)

    def save(self):
        self.window.preferences.setValue("watch_folder_v1", json.dumps(self.rule, ensure_ascii=False))
        self.window.preferences.sync()

    def start(self):
        if self.closing or self.runner or not self.rule.get("enabled"):
            return
        try:
            self.runner = WatchRunner(self.rule, self.default_output, self)
        except (KeyError, TypeError, ValueError, OSError) as error:
            self.status = "监视配置无法读取 · " + str(error)
            self.refresh()
            return
        self.status = "正在读取监视目录…"
        self.refresh()
        self.runner.changed.connect(self.updated)
        self.runner.message.connect(self.window.log.appendPlainText)
        self.runner.finished.connect(self.finished)
        self.manual()
        self.runner.start()

    def finished(self):
        self.runner.deleteLater()
        self.runner = None
        if not self.closing:
            self.status = "监视尚未启用"
            self.rows, self.failed = [], 0
            self.refresh()
            self.start()

    def updated(self, status, rows, failed):
        self.status, self.rows, self.failed = status, rows, failed
        self.refresh()

    def refresh(self):
        button = self.window.watch_button
        button.setText("自动队列 ●" if self.rule.get("enabled") else "监视文件夹")
        button.setToolTip("设置监视文件夹、处理预设和自动队列\n" + self.status)
        if self.dialog:
            self.dialog.set_status(self.status)
            self.dialog.set_queue(self.rows)
            self.dialog.set_paused(bool(self.rule.get("paused")))
            self.dialog.retry_button.setVisible(bool(self.failed and self.runner))

    def manual(self):
        if self.runner:
            w = self.window
            self.runner.set_flag(self.runner.manual, bool(w.analysis_active or w.analysis_pending or w.busy
                                                          or getattr(w, "merge_active", False)
                                                          or getattr(w, "component_active", False)))

    def toggle_pause(self):
        if self.runner:
            paused = not self.rule.get("paused", False)
            self.rule["paused"] = paused
            self.runner.set_flag(self.runner.paused, paused)
            self.save()
            self.refresh()

    def retry(self):
        if self.runner:
            self.runner.retry.set()
            self.runner.wake.set()

    def open(self):
        w = self.window
        settings = w._current_settings()
        device = w.device_select.currentData()
        selected = [device["kind"], device["index"], device["name"]] if device else None
        output_name = w.output_name.text().strip()
        details = [w.mode.currentText()]
        if settings.mode in ("size", "split_size", "split_both"):
            details.append(f"{settings.target_bytes / 1024**2:g} MiB")
        if settings.mode in ("split_time", "split_both"):
            details.append(f"{settings.split_seconds:g} 秒/段")
        if settings.retiming:
            details.append(f"{settings.speed_factor}×")
        if settings.mode == "orient":
            details += [w.orientation_rotation.currentText(), w.orientation_mirror.currentText(), w.orientation_method.currentText()]
        elif settings.mode in ("size", "quality"):
            details.append(device["name"] if settings.acceleration == "gpu" and device else w.device_mode.currentText())
        details += [f"预算 {settings.resource_percent}%", f"并发 {settings.workers}"]
        summary = " · ".join(details)
        dlg = WatchDialog(self.rule, summary, self.default_output, self.status, w, self.rule.get("summary", ""))
        self.dialog = dlg
        dlg.pause_requested.connect(self.toggle_pause)
        dlg.retry_requested.connect(self.retry)
        self.refresh()
        try:
            if dlg.exec() != QDialog.DialogCode.Accepted:
                return
            rule = dlg.value()
            if dlg.use_current_preset() or not rule.get("preset"):
                if rule.get("enabled"):
                    try:
                        output_candidate("示例.mp4", Path.cwd(), output_name, ".mp4")
                        if settings.acceleration == "gpu" and not selected:
                            raise ValueError("请先选择通过实测的硬件设备。")
                    except ValueError as error:
                        QMessageBox.warning(w, "预设无法启用", str(error))
                        return
                rule.update(preset=asdict(settings), summary=summary, selected_device=selected, output_name=output_name)
            rule["paused"] = self.rule.get("paused", False)
            self.apply(rule)
        finally:
            self.dialog = None
            dlg.deleteLater()

    def apply(self, rule):
        source_changed = Path(rule.get("source") or ".").expanduser() != Path(self.rule.get("source") or ".").expanduser()
        new_session = not self.rule.get("enabled") or source_changed
        if new_session or not rule.get("generation"):
            rule["generation"] = uuid.uuid4().hex
            rule["paused"] = False
        self.rule = rule
        self.save()
        if self.runner and (not rule["enabled"] or new_session):
            self.runner.stop()
        elif self.runner:
            self.runner.update_rule(rule)
        else:
            self.start()
        self.refresh()

    def shutdown(self):
        self.closing = True
        if self.runner:
            self.runner.stop()
            return self.runner.isRunning()
        return False
