"""Opt-in desktop monitoring. Driver and CLI calls stay off the GUI thread."""
from concurrent.futures import ThreadPoolExecutor

from PySide6.QtCore import QTimer, Qt
from PySide6.QtWidgets import (QDialog, QHeaderView, QHBoxLayout, QLabel, QPushButton,
                               QPlainTextEdit, QTableWidget, QTableWidgetItem, QVBoxLayout)

from .hardware import telemetry
from .nvidia import sdk_details
from .nvenc_caps import isolated_report


def _format(value, unit):
    return "—" if value is None else f"{value:.1f}{unit}"


def _read(first):
    details = sdk_details() if first else None
    data = telemetry()
    if first and data["cpu_percent"] is not None:
        # psutil's first non-blocking read on a new worker has no baseline.
        import psutil
        data["cpu_percent"] = psutil.cpu_percent(interval=0.1)
    return data, details


class HardwareMonitor(QDialog):
    def __init__(self, parent):
        super().__init__(parent)
        self.setWindowTitle("硬件实时监测")
        self.resize(790, 320)
        layout = QVBoxLayout(self)
        self.summary = QLabel("正在读取系统负载…")
        self.summary.setObjectName("section")
        layout.addWidget(self.summary)
        headers = ["设备", "GPU", "编码", "解码", "显存占用 / 总量", "显卡功耗"]
        self.table = QTableWidget(0, len(headers))
        self.table.setHorizontalHeaderLabels(headers)
        self.table.verticalHeader().hide()
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        header.setMinimumSectionSize(66)
        layout.addWidget(self.table)
        self.status = QLabel()
        self.driver = QLabel()
        for widget in (self.status, self.driver):
            widget.setWordWrap(True)
            widget.setTextFormat(Qt.TextFormat.PlainText)
            layout.addWidget(widget)
        note = QLabel("整机数据包含其他程序。显卡分项仅列出 NVIDIA 设备，— 表示驱动未返回读数。"
                      "驱动支持的格式不保证适用于当前素材，开始处理时仍会实测。")
        note.setObjectName("muted")
        note.setWordWrap(True)
        layout.addWidget(note)
        self.encoder_info = QPlainTextEdit()
        self.encoder_info.setReadOnly(True)
        self.encoder_info.setMinimumHeight(104)
        self.encoder_info.hide()
        layout.addWidget(self.encoder_info)
        buttons = QHBoxLayout()
        self.probe = QPushButton("查询 NVIDIA 硬编能力")
        self.probe.setToolTip("临时打开编码会话，读取编码格式、位深和宽高上限。不会提交编码帧。")
        self.probe.clicked.connect(self._probe)
        buttons.addWidget(self.probe)
        buttons.addStretch()
        close = QPushButton("关闭")
        close.clicked.connect(self.close)
        buttons.addWidget(close)
        layout.addLayout(buttons)
        self.timer = QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.timeout.connect(self._tick)
        self.job = None
        self.pool = None
        self.probe_job = None

    def _probe(self):
        if self.pool is None or self.probe_job is not None:
            return
        self.probe.setEnabled(False)
        self.encoder_info.setPlainText("正在查询 NVENC 编码会话…")
        if self.encoder_info.isHidden():
            self.encoder_info.show()
            self.resize(self.width(), max(self.height(), 470))
        self.probe_job = self.pool.submit(isolated_report)

    def showEvent(self, event):
        super().showEvent(event)
        if self.pool is None:
            self.summary.setText("正在读取系统负载…")
            self.status.clear()
            self.driver.clear()
            self.table.setRowCount(0)
            self.encoder_info.hide()
            self.probe.setEnabled(True)
            self.pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="frameshrink-sensors")
            self.job = self.pool.submit(_read, True)
            self.timer.start(100)

    def hideEvent(self, event):
        self.timer.stop()
        if self.pool is not None:
            self.pool.shutdown(wait=False, cancel_futures=True)
            self.pool = self.job = self.probe_job = None
        super().hideEvent(event)

    def _tick(self):
        if self.pool is None:
            return
        if self.probe_job is not None and self.probe_job.done():
            try:
                result = self.probe_job.result()
            except Exception:
                result = "无法读取编码会话，仍以实际编码检测为准。"
            self.encoder_info.setPlainText(result + "\n各项限制独立报告，不代表可同时使用全部上限。")
            self.probe_job = None
            self.probe.setEnabled(True)
        if self.job is None:
            self.job = self.pool.submit(_read, False)
        if not self.job.done():
            self.timer.start(100)
            return
        try:
            data, details = self.job.result()
        except Exception as exc:
            self.status.setText(f"采样失败，稍后重试。{exc}")
            self.summary.setText("负载暂不可用")
            self.table.setRowCount(0)
        else:
            self._display(data, details)
        self.job = None
        self.timer.start(900)

    def _display(self, data, details):
        self.summary.setText(f"CPU  {_format(data['cpu_percent'], '%')}     "
                             f"内存  {_format(data['memory_percent'], '%')}")
        self.table.setRowCount(len(data["gpus"]))
        for row, gpu in enumerate(data["gpus"]):
            used, total = gpu["memory_used_mib"], gpu["memory_total_mib"]
            values = [gpu["name"], _format(gpu["gpu_percent"], "%"),
                      _format(gpu["encoder_percent"], "%"), _format(gpu["decoder_percent"], "%"),
                      "—" if None in (used, total) else f"{used:.0f} / {total:.0f} MiB",
                      _format(gpu["power_w"], " W")]
            for col, value in enumerate(values):
                item = QTableWidgetItem(value)
                item.setToolTip(value)
                self.table.setItem(row, col, item)
        self.status.setText(f"数据源  {data['gpu_source']}" if data["gpus"] else
                            "未检测到可监测的 NVIDIA 显卡，仍可查看 CPU 和内存。")
        if details is not None:
            self.driver.setText(details)


def open_monitor(parent):
    monitor = parent.findChild(HardwareMonitor)
    if monitor is None:
        monitor = HardwareMonitor(parent)
    monitor.showNormal()
    monitor.raise_()
    monitor.activateWindow()
