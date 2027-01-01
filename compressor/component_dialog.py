"""Local component inventory. Network access requires an explicit button press."""
from pathlib import Path
import os
import shutil
import sys

from PySide6.QtCore import QThread, Qt
from PySide6.QtWidgets import (QComboBox, QDialog, QFileDialog, QHBoxLayout, QLabel,
                               QMessageBox, QPlainTextEdit, QPushButton, QVBoxLayout)
from . import components as c, native_scan, updates


def inventory():
    rows = []
    packages = c.packages()
    engine = c.selected("ffmpeg")
    active = shutil.which("ffmpeg")
    running = "配套版本可运行" if c.setup._usable() else "不可用或版本不匹配"
    rows.append(f"FFmpeg / FFprobe　{running}\n{active or '未找到'}\n{shutil.which('ffprobe') or '未找到'}")
    if engine:
        rows.append("专用引擎　SHA-256 校验通过\n" + str(engine))
    elif "ffmpeg" in packages and os.path.lexists(c.directory(packages["ffmpeg"])):
        rows.append("专用引擎　文件异常，请修复")
    if getattr(sys, "frozen", False) and "ffmpeg" in packages:
        check = c.verification(Path(sys._MEIPASS) / "bin", packages["ffmpeg"])
        rows.append("内置引擎　" + (f"{check} 通过" if check else "文件异常，请修复"))
    rows.append("原生扫描器　" + str(native_scan._binary() or "未安装，将用 FFprobe 完整检查"))
    for name in c.EXTRAS:
        pkg = packages.get(name)
        managed = c.selected(name)
        if managed:
            rows.append(f"{name} {pkg.version}　SHA-256 校验通过\n{managed}")
        else:
            path = c.external(name)
            state = ("专用副本文件异常，请修复" if pkg and os.path.lexists(c.directory(pkg))
                     else "" if path else "未安装（可选）")
            if path:
                state += ("\n" if state else "") + f"系统 PATH 提供，未核对摘要　{path}"
            rows.append(f"{name}　{state}")
    return "\n\n".join(rows)


def _reserve(parent):
    """Block new watch jobs under the same lock that admits them."""
    if not updates.idle(parent):
        return False
    panel = getattr(parent, "watch_panel", None)
    runner = getattr(panel, "runner", None)
    if runner:
        with runner.lock:
            if runner.active or runner.remote_jobs:
                return False
            parent.component_active = True
            runner.manual.set()
    else:
        parent.component_active = True
    return True


class _Worker(QThread):
    def __init__(self, parent, name=None, path=None):
        super().__init__(parent)
        self.name, self.path = name, path
        self.error = ""
        self.report = ""

    def run(self):
        try:
            if self.name:
                c.install(self.name, self.path)
            self.report = inventory()
        except Exception as exc:
            self.error = str(exc) or type(exc).__name__


class ComponentDialog(QDialog):
    def __init__(self, parent=None, *, repair=False):
        super().__init__(parent)
        self.repair = repair
        self.job = None
        self.setWindowTitle("组件管理与修复")
        self.resize(700, 490)
        layout = QVBoxLayout(self)
        self.status = QLabel()
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        self.body = QPlainTextEdit()
        self.body.setReadOnly(True)
        layout.addWidget(self.body)
        self.options = QComboBox()
        for name, pkg in c.packages().items():
            if name == "ffmpeg" or not repair:
                self.options.addItem(f"{name}　{pkg.version}", name)
        if self.options.count():
            layout.addWidget(self.options)
        else:
            self.options.hide()
        buttons = QHBoxLayout()
        layout.addLayout(buttons)
        self.actions = []
        for caption, callback in (("重新检查", lambda: self.begin()),
                                  ("从本地包安装…", self.offline),
                                  ("下载并安装 / 修复…", self.online)):
            button = QPushButton(caption)
            button.clicked.connect(callback)
            buttons.addWidget(button)
            self.actions.append(button)
            if len(self.actions) > 1:
                button.setVisible(bool(self.options.count()))
        tip = QLabel("只在本机检查。下载需手动确认，安装前核对 SHA-256。专用引擎下次启动生效。"
                     "未列入选单的可选工具可通过系统 PATH 提供。")
        tip.setWordWrap(True)
        layout.addWidget(tip)
        self.begin()

    def online(self):
        name = self.options.currentData()
        pkg = c.packages()[name]
        if QMessageBox.question(self, "安装组件", f"为当前用户安装 {name} 并校验文件？\n\n{pkg.url}\n\n"
                                "已安装的完整组件将直接复用。不会上传任何视频。") == QMessageBox.StandardButton.Yes:
            self.begin(name)

    def offline(self):
        path, _ = QFileDialog.getOpenFileName(self, "选择同版本原始压缩包", "",
                                               "原始压缩包 (*.zip *.tar.xz)")
        if path:
            self.begin(self.options.currentData(), Path(path))

    def begin(self, name=None, path=None):
        if self.job:
            return
        parent = self.parentWidget()
        if name and parent and not _reserve(parent):
            self.status.setText("有视频任务正在处理，请等任务结束再安装。")
            return
        # Keep the application alive for read-only checks as well. Only an
        # installation reserves the watcher slot and requires an idle queue.
        if parent and not name:
            parent.component_active = True
        for button in self.actions:
            button.setEnabled(False)
        self.options.setEnabled(False)
        self.status.setText("正在核对本机组件…" if not name else f"正在安装并检查 {name}…")
        self.job = _Worker(self, name, path)
        self.job.finished.connect(self.completed)
        self.job.start()

    def completed(self):
        job, self.job = self.job, None
        parent = self.parentWidget()
        if parent:
            parent.component_active = False
            panel = getattr(parent, "watch_panel", None)
            if panel:
                panel.manual()
        for button in self.actions:
            button.setEnabled(True)
        self.options.setEnabled(True)
        job.deleteLater()
        if job.error:
            self.status.setText(f"操作未完成。{job.error}")
            return
        self.body.setPlainText(job.report)
        if self.repair:
            if job.name == "ffmpeg" and c.selected("ffmpeg"):
                self.accept()
            else:
                self.status.setText("内置引擎缺失或校验失败。请安装已核验的专用副本，或重新安装帧度。")
        elif job.name:
            self.status.setText(f"{job.name} 已通过校验。" + ("请重新启动帧度。" if job.name == "ffmpeg" else "现在可以使用。"))
        else:
            self.status.setText("本机检查完成。")

    def reject(self):
        if not self.job:
            super().reject()

    def closeEvent(self, event):
        if self.job:
            event.ignore()
        else:
            super().closeEvent(event)


def open_components(parent):
    dialog = ComponentDialog(parent)
    dialog.exec()
    dialog.deleteLater()


def offer_repair():
    return ComponentDialog(repair=True).exec() == QDialog.DialogCode.Accepted
