"""Desktop settings for automatically processing new recordings."""
from pathlib import Path

from PySide6.QtCore import Qt, QTime, Signal
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFileDialog, QFormLayout,
    QFrame, QHBoxLayout, QLabel, QLineEdit, QPlainTextEdit, QPushButton, QScrollArea, QSizePolicy,
    QSpinBox, QTimeEdit, QVBoxLayout, QWidget,
)


def _label(text="", style=None):
    widget = QLabel(text)
    widget.setTextFormat(Qt.TextFormat.PlainText)
    widget.setWordWrap(True)
    if style:
        widget.setObjectName(style)
    return widget


def _choices(items, current):
    field = QComboBox()
    for title, key in items:
        field.addItem(title, key)
    field.setCurrentIndex(max(0, field.findData(current)))
    field.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
    field.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
    return field


def _time_edit(minute):
    control = QTimeEdit()
    control.setDisplayFormat("HH:mm")
    control.setTime(QTime(minute // 60, minute % 60))
    return control


def _minute(control):
    value = control.time()
    return value.hour() * 60 + value.minute()


class WatchDialog(QDialog):
    """Edit the rule independently of the controls for manually submitted jobs."""

    pause_requested = Signal()
    retry_requested = Signal()

    def __init__(self, config: dict, preset_summary: str, default_output: str,
                 status: str = "", parent=None, saved_preset_summary: str = ""):
        super().__init__(parent)
        self._config = dict(config)
        self._current_summary = preset_summary
        self._saved_summary = saved_preset_summary
        self._default_output = str(default_output)
        self.setWindowTitle("监视文件夹 · 自动入队")
        self.resize(610, 640)
        layout = QVBoxLayout(self)
        layout.setSpacing(10)
        self.enabled = QCheckBox("启用文件夹监视")
        self.enabled.setChecked(bool(config.get("enabled", False)))
        layout.addWidget(self.enabled)
        self.live_status = _label(style="accent")
        self.set_status(status)
        layout.addWidget(self.live_status)
        queue_header = QHBoxLayout()
        queue_header.addWidget(_label("自动队列", "section"))
        queue_header.addStretch()
        self.pause_button = QPushButton("暂停自动队列")
        self.pause_button.setAutoDefault(False)
        self.pause_button.setEnabled(self.enabled.isChecked())
        self.pause_button.setToolTip("立即控制自动队列。文件夹规则在点击下方保存按钮后生效。")
        self.pause_button.clicked.connect(self.pause_requested.emit)
        queue_header.addWidget(self.pause_button)
        self.retry_button = QPushButton("重试失败项")
        self.retry_button.setAutoDefault(False)
        self.retry_button.clicked.connect(self.retry_requested.emit)
        self.retry_button.hide()
        queue_header.addWidget(self.retry_button)
        layout.addLayout(queue_header)
        self.queue_view = QPlainTextEdit()
        self.queue_view.setReadOnly(True)
        self.queue_view.setAccessibleName("自动队列")
        self.queue_view.setPlaceholderText("等待监视文件夹中的新视频。待处理任务、运行进度和最近结果将显示在这里。")
        self.queue_view.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        self.queue_view.setMaximumHeight(92)
        self._queue_text = ""
        layout.addWidget(self.queue_view)

        scroll = QScrollArea()
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setWidgetResizable(True)
        content = QWidget()
        form = QFormLayout(content)
        form.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows)
        form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
        form.setHorizontalSpacing(14)
        form.setVerticalSpacing(10)
        scroll.setWidget(content)
        layout.addWidget(scroll, 1)

        self.source, source_row = self._directory_row(
            config.get("source", ""), "选择监视文件夹", "例如录屏软件保存视频的目录")
        form.addRow("监视文件夹", source_row)
        form.addRow(_label("首次启用时略过已有文件。之后只监视此文件夹的直属视频，文件写入稳定后自动入队。", "muted"))
        self.output_mode = _choices([
            ("在监视文件夹内新建 FrameShrink 子文件夹", "subfolder"),
            ("使用桌面版默认输出文件夹", "default"),
            ("指定其他输出文件夹", "custom"),
        ], config.get("output_mode", "subfolder"))
        form.addRow("成品位置", self.output_mode)
        self.custom_output, self._custom_row = self._directory_row(
            config.get("custom_output", ""), "选择成品文件夹", "选择或填写输出路径")
        form.addRow("输出路径", self._custom_row)
        self.output_preview = _label(style="muted")
        form.addRow(self.output_preview)

        self.preset_choice = _choices([
            ("沿用已保存的处理预设", "saved"),
            ("将主窗口当前设置保存为监视预设", "current"),
        ], "saved" if saved_preset_summary else "current")
        self.preset_choice.setEnabled(bool(saved_preset_summary))
        self.preset_choice.setToolTip("预设包含处理目标、媒体设置、设备和资源分配。")
        form.addRow("处理预设", self.preset_choice)
        self.preset_preview = _label(style="muted")
        form.addRow(self.preset_preview)

        self.busy_policy = _choices([
            ("等硬件负载回落，再按预设处理", "wait"),
            ("硬件繁忙时，按滑条最低档处理", "minimum"),
            ("仅在用户和硬件都空闲时按预设处理", "idle"),
        ], config.get("busy_policy", "wait"))
        form.addRow("电脑使用状态", self.busy_policy)
        self.busy_percent = QSpinBox()
        self.busy_percent.setRange(1, 100)
        self.busy_percent.setValue(config.get("busy_percent", 70))
        self.busy_percent.setSuffix(" %")
        self.busy_percent.setToolTip("按当前设备能读取的相关硬件负载判断。")
        form.addRow("硬件繁忙阈值", self.busy_percent)
        self.idle_minutes = QSpinBox()
        self.idle_minutes.setRange(1, 1440)
        self.idle_minutes.setValue(config.get("idle_minutes", 5))
        self.idle_minutes.setSuffix(" 分钟")
        form.addRow("连续无用户输入", self.idle_minutes)
        self.priority_apps = QLineEdit(str(config.get("priority_apps", "")))
        self.priority_apps.setPlaceholderText("进程名，用逗号分隔，如 game.exe, obs64.exe")
        form.addRow("优先运行的程序", self.priority_apps)
        self.shared = QCheckBox("多台电脑从共享目录分领不同视频")
        self.shared.setChecked(bool(config.get("shared_queue")))
        self.shared.setToolTip("仅限可信且支持跨主机文件锁的共享盘。所有参与电脑请设置相同的输入、输出和处理预设。")
        form.addRow(self.shared)
        self.policy_hint = _label(style="muted")
        form.addRow(self.policy_hint)

        self.window_enabled = QCheckBox("仅在指定时段运行（本地时间）")
        self.window_enabled.setChecked(bool(config.get("window_enabled", False)))
        form.addRow(self.window_enabled)
        self._times = QWidget()
        times = QHBoxLayout(self._times)
        times.setContentsMargins(0, 0, 0, 0)
        self.start_time = _time_edit(config.get("start_minute", 22 * 60))
        self.end_time = _time_edit(config.get("end_minute", 7 * 60))
        self.start_time.setAccessibleName("开始时间")
        self.end_time.setAccessibleName("结束时间")
        self.time_note = _label(style="muted")
        for field in (self.start_time, _label("至"), self.end_time, self.time_note):
            times.addWidget(field)
        times.addStretch()
        form.addRow("允许运行时段", self._times)

        self._form = form
        self.error = _label()
        self.error.setStyleSheet("color:#ffc1bd")
        self.error.hide()
        layout.addWidget(self.error)
        self.buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save |
                                        QDialogButtonBox.StandardButton.Cancel)
        save = self.buttons.button(QDialogButtonBox.StandardButton.Save)
        save.setText("保存规则")
        save.setObjectName("primary")
        self.buttons.button(QDialogButtonBox.StandardButton.Cancel).setText("取消")
        self.buttons.accepted.connect(self.accept)
        self.buttons.rejected.connect(self.reject)
        layout.addWidget(self.buttons)
        for field in (self.output_mode, self.preset_choice, self.busy_policy):
            field.currentIndexChanged.connect(self._refresh)
        for field in (self.source, self.custom_output):
            field.textChanged.connect(self._refresh)
        for field in (self.start_time, self.end_time):
            field.timeChanged.connect(self._refresh)
        self.window_enabled.toggled.connect(self._refresh)
        self.enabled.toggled.connect(self._refresh)
        self._refresh()

    def _directory_row(self, current, caption, placeholder):
        field = QLineEdit(str(current))
        field.setPlaceholderText(placeholder)
        field.setAccessibleName(caption)
        row = QWidget()
        layout = QHBoxLayout(row)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(field, 1)
        button = QPushButton("浏览…")
        button.setAccessibleName(caption)
        button.setAutoDefault(False)
        layout.addWidget(button)

        def browse():
            path = QFileDialog.getExistingDirectory(self, caption, field.text())
            if path:
                field.setText(path)

        button.clicked.connect(browse)
        return field, row

    def _output(self):
        mode = self.output_mode.currentData()
        if mode == "default":
            return self._default_output
        if mode == "custom":
            return self.custom_output.text().strip()
        source = self.source.text().strip()
        return str(Path(source) / "FrameShrink") if source else ""

    def set_status(self, text):
        self.live_status.setText(text)
        self.live_status.setVisible(bool(text))

    def set_queue(self, lines):
        text = "\n".join(lines)
        if text != self._queue_text:
            self._queue_text = text
            scrollbar = self.queue_view.verticalScrollBar()
            offset = scrollbar.value()
            self.queue_view.setPlainText(text)
            scrollbar.setValue(offset)

    def set_paused(self, paused):
        self.pause_button.setText("继续自动队列" if paused else "暂停自动队列")

    def use_current_preset(self):
        return self.preset_choice.currentData() == "current"

    def _refresh(self, *_):
        custom = self.output_mode.currentData() == "custom"
        self._form.setRowVisible(self._custom_row, custom)
        path = self._output()
        self.output_preview.setText(f"成品将保存到 {path}" if path else "")
        self._form.setRowVisible(self.output_preview, bool(path) and not custom)
        self.preset_preview.setText(self._current_summary if self.use_current_preset() else self._saved_summary)
        policy = self.busy_policy.currentData()
        self._form.setRowVisible(self.priority_apps, policy != "always")
        self._form.setRowVisible(self.idle_minutes, policy == "idle")
        hints = {
            "wait": "当其他程序占用的相关硬件达到阈值时，自动任务等待。",
            "minimum": "其他程序占用相关硬件达到阈值时，自动任务使用最低资源档。空闲时使用预设中的分配比例。",
            "idle": "根据系统可读取的最近输入时间和硬件负载判断。无法读取输入空闲时间时，任务继续等待。",
        }
        self.policy_hint.setText(hints[policy])
        self._form.setRowVisible(self._times, self.window_enabled.isChecked())
        self.time_note.setText("次日结束" if self.start_time.time() > self.end_time.time() else "")
        self.error.hide()

    def value(self):
        return {
            **self._config, "enabled": self.enabled.isChecked(), "source": self.source.text().strip(),
            "output_mode": self.output_mode.currentData(), "custom_output": self.custom_output.text().strip(),
            "shared_queue": self.shared.isChecked(), "priority_apps": self.priority_apps.text().strip(),
            "busy_policy": self.busy_policy.currentData(), "busy_percent": self.busy_percent.value(),
            "idle_minutes": self.idle_minutes.value(), "window_enabled": self.window_enabled.isChecked(),
            "start_minute": _minute(self.start_time), "end_minute": _minute(self.end_time),
        }

    def accept(self):
        # A disconnected drive must never prevent the user from disabling its rule.
        if self.enabled.isChecked():
            message = self._validation_message()
            if message:
                self.error.setText(message)
                self.error.show()
                return
        super().accept()

    def _validation_message(self):
        try:
            source = Path(self.source.text().strip()).expanduser()
            if not source.is_absolute() or not source.is_dir():
                return "请选择一个存在的监视文件夹。"
            output = Path(self._output()).expanduser()
            if not output.is_absolute():
                return "请给成品指定完整的文件夹路径。"
            if output.resolve() == source.resolve():
                return "成品文件夹与监视文件夹相同。请选择一个子文件夹或其他目录。"
            if output.exists() and not output.is_dir():
                return "成品路径已经是一个文件。请选择文件夹。"
        except (ValueError, OSError, RuntimeError):
            return "无法读取文件夹路径，请重新选择目录。"
        if self.window_enabled.isChecked() and self.start_time.time() == self.end_time.time():
            return "请设置不同的起止时间。需要全天运行时可以取消时段限制。"
        return ""
