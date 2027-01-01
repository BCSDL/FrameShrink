"""Independent, ordered stream-copy merge with an optional processing step."""
from pathlib import Path

from PySide6.QtCore import Qt, QThread, Signal, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QAbstractItemView, QCheckBox, QDialog, QFileDialog, QHBoxLayout, QHeaderView, QLabel,
    QLineEdit, QMenu, QPlainTextEdit, QProgressBar, QPushButton, QTableWidget,
    QTableWidgetItem, QVBoxLayout,
)

from .control import TaskControl
from .merge import compare_files, final_suffix, merge_files


class MergeWorker(QThread):
    progress = Signal(float, str)

    def __init__(self, parent, paths, output, settings=None, devices=(), *, mediainfo=False, inspect=None):
        super().__init__(parent)
        self.paths = tuple(paths)
        self.output = output
        self.settings, self.devices = settings, devices
        self.mediainfo = mediainfo
        self.inspect = inspect
        self.cancel = TaskControl(settings.resource_percent if settings else 100)
        self.message = ""
        self.success = False

    def run(self):
        try:
            if self.inspect:
                from .media_inspection import inspect_dynamic
                self.message = inspect_dynamic(self.paths[0], self.inspect, self.progress.emit, self.cancel)
            elif self.output is None:
                self.message = compare_files(self.paths, self.progress.emit, self.cancel, mediainfo=self.mediainfo)
            else:
                self.message = merge_files(self.paths, self.output, self.progress.emit, self.cancel,
                                           settings=self.settings, devices=self.devices, mediainfo=self.mediainfo)
            self.success = True
        except Exception as exc:
            self.message = str(exc)


class MergeDialog(QDialog):
    def __init__(self, parent, paths, folder):
        super().__init__(parent)
        self.paths = list(map(str, paths))
        self.folder = folder
        self.worker = None
        self.suggested = ""
        self.settings = parent._current_settings() if hasattr(parent, "_current_settings") else None
        self.setWindowTitle("同规格无损合并 · 帧度")
        self.resize(850, 680)
        self.setMinimumSize(610, 510)
        self.setAcceptDrops(True)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 18, 20, 18)
        layout.setSpacing(10)
        heading = QLabel("按列表顺序合并")
        heading.setObjectName("section")
        layout.addWidget(heading)
        hint = QLabel("添加或拖入至少两段视频。逐轨核对规格，按原码流拼接。实际码率和时长可以不同，"
                      "方向、画面、声音等规格不同会停止。此列表独立于压缩队列。")
        hint.setWordWrap(True)
        layout.addWidget(hint)
        ctrl = QHBoxLayout()
        self.btn_add = QPushButton("＋ 添加视频")
        self.btn_up = QPushButton("上移")
        self.btn_down = QPushButton("下移")
        self.btn_remove = QPushButton("移除")
        self.count = QLabel()
        for button in (self.btn_add, self.btn_up, self.btn_down, self.btn_remove):
            ctrl.addWidget(button)
        ctrl.addStretch()
        ctrl.addWidget(self.count)
        layout.addLayout(ctrl)
        self.btn_add.clicked.connect(self.add_item)
        self.btn_up.clicked.connect(lambda: self.move(-1))
        self.btn_down.clicked.connect(lambda: self.move(1))
        self.btn_remove.clicked.connect(self.remove_item)

        self.table = QTableWidget(0, 3)
        self.table.setHorizontalHeaderLabels(["顺序", "文件名", "所在目录"])
        self.table.verticalHeader().hide()
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setTextElideMode(Qt.TextElideMode.ElideMiddle)
        self.table.setWordWrap(False)
        self.table.setAlternatingRowColors(True)
        self.table.itemSelectionChanged.connect(self.refresh_controls)
        layout.addWidget(self.table, 3)
        extras = QHBoxLayout()
        self.mediainfo = QCheckBox("用 MediaInfo 追加核对各段轨道")
        self.mediainfo.setToolTip("需要 MediaInfo CLI。额外检查不会替代完整校验，存在差异或工具不可用会停止。")
        self.hdr_button = QPushButton("分析所选片段的 HDR…")
        self.hdr_button.setToolTip("只读分析 HEVC 主视频轨，需要可选工具。")
        menu = QMenu(self.hdr_button)
        for title, tool in (("HDR10+ · hdr10plus_tool", "hdr10plus_tool"), ("Dolby Vision · dovi_tool", "dovi_tool")):
            menu.addAction(title).triggered.connect(lambda checked=False, name=tool: self.start(False, name))
        self.hdr_button.setMenu(menu)
        extras.addWidget(self.mediainfo)
        extras.addStretch()
        extras.addWidget(self.hdr_button)
        layout.addLayout(extras)
        self.chain = QCheckBox("合并后继续处理")
        self.chain.setVisible(self.settings is not None)
        if self.settings:
            caption = parent.mode.currentText()
            if self.settings.mode in ("size", "split_size", "split_both"):
                caption += f" {parent.target.value():g} {parent.units.currentText()}"
            if self.settings.mode in ("split_time", "split_both"):
                caption += f" {self.settings.split_seconds:g} 秒"
            if self.settings.retiming:
                caption += f" · {self.settings.speed_factor} 倍"
            if self.settings.mode == "orient":
                caption += f" · {parent.orientation_rotation.currentText()} · {parent.orientation_mirror.currentText()}"
            self.chain.setText("合并后继续处理　→　" + caption)
        layout.addWidget(self.chain)
        self.chain_hint = QLabel("采用主界面设置。合并中间文件会自动清理，组合任务不保留断点。")
        self.chain_hint.setObjectName("muted")
        self.chain_hint.setWordWrap(True)
        self.chain_hint.hide()
        layout.addWidget(self.chain_hint)
        self.chain.toggled.connect(self.change_mode)
        line = QHBoxLayout()
        self.output_line = QLineEdit()
        self.output_line.setPlaceholderText("添加视频后自动生成输出文件名")
        self.browse = QPushButton("另存为…")
        self.browse.clicked.connect(self.choose_output)
        line.addWidget(QLabel("输出文件"))
        line.addWidget(self.output_line, 1)
        line.addWidget(self.browse)
        layout.addLayout(line)
        self.progress_bar = QProgressBar()
        self.progress_bar.setRange(0, 1000)
        layout.addWidget(self.progress_bar)
        self.status = QLabel()
        self.status.setWordWrap(True)
        self.status.setObjectName("accent")
        layout.addWidget(self.status)
        self.report_area = QPlainTextEdit()
        self.report_area.setReadOnly(True)
        self.report_area.setPlaceholderText("可先对照规格查看差异。直接开始合并也会完整检查。")
        layout.addWidget(self.report_area, 2)
        btns = QHBoxLayout()
        self.btn_open = QPushButton("打开输出目录")
        self.btn_open.clicked.connect(self.open_output)
        btns.addWidget(self.btn_open)
        btns.addStretch()
        self.btn_cancel = QPushButton("取消任务")
        self.btn_pause = QPushButton("暂停")
        self.btn_pause.clicked.connect(self.pause_task)
        self.btn_compare = QPushButton("对照规格")
        self.btn_merge = QPushButton("开始合并")
        self.btn_merge.setObjectName("primary")
        self.btn_compare.clicked.connect(lambda: self.start(False))
        self.btn_merge.clicked.connect(lambda: self.start(True))
        self.btn_cancel.clicked.connect(self.cancel_task)
        for button in (self.btn_pause, self.btn_cancel, self.btn_compare, self.btn_merge):
            btns.addWidget(button)
        self.output_line.textChanged.connect(self.refresh_controls)
        layout.addLayout(btns)
        self.refresh_table(0)

    def change_mode(self, checked):
        self.chain_hint.setVisible(checked)
        self.btn_merge.setText("合并并处理" if checked else "开始合并")
        self.refresh_table(max(0, self.table.currentRow()))

    def refresh_table(self, row):
        self.table.setRowCount(len(self.paths))
        for i, name in enumerate(self.paths):
            path = Path(name)
            for col, value in enumerate((str(i + 1), path.name, str(path.parent))):
                item = QTableWidgetItem(value)
                item.setToolTip(name)
                self.table.setItem(i, col, item)
        if self.paths:
            self.table.selectRow(min(row, len(self.paths) - 1))
        if not self.output_line.text() or self.output_line.text() == self.suggested:
            self.suggested = ""
            if self.paths:
                first = Path(self.paths[0])
                folder = Path(self.folder).expanduser() if self.folder else first.parent
                settings = self.settings if self.chain.isChecked() else None
                ending = "_合并处理" if settings else "_合并"
                self.suggested = str(folder / (first.stem + ending + final_suffix(first, settings)))
            self.output_line.setText(self.suggested)
        self.count.setText(f"共 {len(self.paths)} 段")
        self.status.setText("按上方顺序输出一个文件，原视频保持不变。")
        self.progress_bar.setValue(0)
        self.report_area.clear()
        self.btn_open.hide()
        self.refresh_controls()

    def refresh_controls(self):
        idle = self.worker is None
        row = self.table.currentRow()
        n = len(self.paths)
        self.btn_up.setEnabled(idle and row > 0)
        self.btn_down.setEnabled(idle and 0 <= row < n - 1)
        self.btn_remove.setEnabled(idle and 0 <= row < n)
        self.btn_compare.setEnabled(idle and n >= 2)
        self.mediainfo.setEnabled(idle)
        self.hdr_button.setEnabled(idle and 0 <= row < n)
        self.btn_merge.setEnabled(idle and n >= 2 and bool(self.output_line.text().strip()))
        self.btn_cancel.setEnabled(not idle and not self.worker.cancel.is_set())
        self.btn_pause.setVisible(not idle)
        self.btn_pause.setEnabled(self.btn_cancel.isEnabled())
        for widget in (self.btn_add, self.browse, self.table, self.output_line, self.chain):
            widget.setEnabled(idle)

    def add_item(self):
        files, _ = QFileDialog.getOpenFileNames(self, "按顺序添加视频", str(Path(self.paths[-1]).parent)
                                                if self.paths else "", "所有文件 (*)")
        self.append_files(files)

    def append_files(self, paths):
        if self.worker is not None:
            return
        start = len(self.paths)
        self.paths.extend(str(p) for p in paths if Path(p).is_file())
        if start != len(self.paths):
            self.refresh_table(start)

    def remove_item(self):
        row = self.table.currentRow()
        if self.worker is None and row >= 0:
            self.paths.pop(row)
            self.refresh_table(row)

    def move(self, step):
        row = self.table.currentRow()
        target = row + step
        if self.worker is None and row >= 0 and 0 <= target < len(self.paths):
            self.paths.insert(target, self.paths.pop(row))
            self.refresh_table(target)

    def dragEnterEvent(self, event):
        if self.worker is None and event.mimeData().hasUrls():
            event.acceptProposedAction()

    def dropEvent(self, event):
        if self.worker is None:
            self.append_files(url.toLocalFile() for url in event.mimeData().urls() if url.isLocalFile())
            event.acceptProposedAction()

    def choose_output(self):
        path, _ = QFileDialog.getSaveFileName(self, "输出到新文件", self.output_line.text(),
                                              "所有文件 (*)", options=QFileDialog.Option.DontConfirmOverwrite)
        if path:
            self.output_line.setText(path)

    def open_output(self):
        QDesktopServices.openUrl(QUrl.fromLocalFile(self.last_folder))

    def start(self, merge, inspect=None):
        if self.worker is not None or (not inspect and len(self.paths) < 2):
            return
        if inspect and (merge or not 0 <= self.table.currentRow() < len(self.paths)):
            return
        output = self.output_line.text().strip() if merge else None
        settings = self.settings if merge and self.chain.isChecked() else None
        devices = []
        if settings and settings.mode in ("size", "quality"):
            parent = self.parent()
            if settings.acceleration == "gpu":
                device = parent.device_select.currentData()
                devices = [device] if device else []
            elif settings.acceleration == "mixed":
                devices = [d for d in (parent.capabilities or {}).get("devices", []) if d.get("usable") and
                           (f"{d['kind']}:{d['index']}" in settings.selected_devices
                            if settings.selected_devices else d["kind"] != "cpu")]
            if settings.acceleration in ("gpu", "mixed") and not devices:
                self.status.setText("没有可用的所选设备，请等待硬件检测完成或更换主界面的设备设置。")
                return
        selected = [self.paths[self.table.currentRow()]] if inspect else self.paths
        self.worker = MergeWorker(self, selected, output, settings, devices,
                                  mediainfo=self.mediainfo.isChecked(), inspect=inspect)
        if self.settings:
            self.worker.cancel.set_percent(self.settings.resource_percent)
        self.worker.progress.connect(self.update_progress)
        self.worker.finished.connect(self.finish_task)
        self.btn_open.hide()
        self.report_area.clear()
        self.update_progress(0, "读取全部文件和轨道…")
        self.refresh_controls()
        self.worker.start()

    def update_progress(self, fraction, message):
        self.progress_bar.setValue(round(fraction * 1000))
        if self.worker and not self.worker.cancel.is_set() and not self.worker.cancel.paused:
            self.status.setText(message)

    def finish_task(self):
        worker = self.worker
        self.worker = None
        self.btn_pause.setText("暂停")
        if worker.success:
            self.progress_bar.setValue(1000)
            self.status.setText("HDR 分析完成。" if worker.inspect else
                                "合并完成，已通过校验。" if worker.output else "对照完成。")
            if worker.output:
                self.last_folder = str(Path(worker.output).expanduser().absolute().parent)
                self.btn_open.show()
        else:
            self.status.setText("任务已取消。" if worker.cancel.is_set() else "未通过检查，未生成成品。")
        self.report_area.setPlainText(worker.message)
        worker.deleteLater()
        self.refresh_controls()

    def pause_task(self):
        if self.worker:
            control = self.worker.cancel
            control.pause(not control.paused)
            self.btn_pause.setText("继续" if control.paused else "暂停")
            self.status.setText("已暂停" if control.paused else "正在继续…")

    def cancel_task(self):
        if self.worker:
            self.worker.cancel.set()
            self.status.setText("正在停止并清理临时文件…")
            self.refresh_controls()

    def reject(self):
        if self.worker is None:
            super().reject()
        else:
            self.cancel_task()

    def closeEvent(self, event):
        if self.worker:
            self.cancel_task()
            event.ignore()
        else:
            super().closeEvent(event)
