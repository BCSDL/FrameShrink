"""Native desktop UI; probes and encodes always run off the UI thread."""
from concurrent.futures import ThreadPoolExecutor, as_completed
import copy
from dataclasses import replace, asdict, fields
import json
from pathlib import Path
import threading

from PySide6.QtCore import Qt, QThread, Signal, QTimer, QSettings, QUrl, QStandardPaths
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QAbstractItemView, QCheckBox, QComboBox, QDialog, QDialogButtonBox,
    QDoubleSpinBox, QFileDialog, QFormLayout, QFrame, QHBoxLayout, QHeaderView,
    QLabel, QLineEdit, QMainWindow, QMenu, QMessageBox, QPlainTextEdit, QPushButton,
    QScrollArea, QSizePolicy, QSlider, QSpinBox, QSplitter, QTableWidget, QTableWidgetItem,
    QTabWidget, QTextBrowser, QVBoxLayout, QWidget,
)
from . import engine
from . import __version__
from .pipeline import codec_summary
from .media import probe
from .planner import Settings, build_plan
from .progress import format_eta
from .control import TaskControl
from .watch_panel import WatchPanel
from .watch_runner import MIN_BUDGET, output_candidate

STYLE = """
QWidget { background:#11161f; color:#dce6f0; font-size:13px; }
QMainWindow { background:#0c1118; }
QFrame#card { background:#161e29; border:1px solid #273343; border-radius:12px; }
QLabel { background:transparent; }
QLabel#muted { color:#8da1b7; }
QLabel#title { font-size:27px; font-weight:700; color:#f4f8fc; }
QLabel#section { font-size:16px; font-weight:600; }
QLabel#accent { color:#5ddbc7; }
QPushButton { background:#223044; border:1px solid #35475e; border-radius:7px; padding:9px 16px; }
QPushButton:hover { background:#304259; border-color:#6b879e; }
QPushButton:disabled { color:#59697b; background:#19222e; border-color:#27313e; }
QPushButton#primary { background:#54d5bf; color:#0a2426; border:0; font-weight:700; }
QPushButton#primary:hover { background:#7ce8d6; }
QPushButton#danger { color:#ffc1bd; }
QLineEdit, QComboBox, QSpinBox, QDoubleSpinBox { background:#0e1520; border:1px solid #344254; border-radius:6px; padding:7px; min-height:20px; }
QLineEdit:focus, QComboBox:focus { border:1px solid #54d5bf; }
QSpinBox, QDoubleSpinBox { padding-right:34px; min-height:28px; }
QSpinBox::up-button, QDoubleSpinBox::up-button { subcontrol-origin:border; subcontrol-position:top right; width:28px; height:21px; background:#223044; border-left:1px solid #344254; border-top-right-radius:6px; }
QSpinBox::down-button, QDoubleSpinBox::down-button { subcontrol-origin:border; subcontrol-position:bottom right; width:28px; height:21px; background:#223044; border-left:1px solid #344254; border-bottom-right-radius:6px; }
QSpinBox::up-button:hover, QDoubleSpinBox::up-button:hover, QSpinBox::down-button:hover, QDoubleSpinBox::down-button:hover { background:#3a526b; }
QSpinBox::up-button:pressed, QDoubleSpinBox::up-button:pressed, QSpinBox::down-button:pressed, QDoubleSpinBox::down-button:pressed { background:#54d5bf; }
QComboBox::drop-down { border:0; width:24px; }
QTableWidget { background:#101722; alternate-background-color:#141e2a; border:0; gridline-color:#253244; selection-background-color:#263f4d; }
QHeaderView::section { background:#1c2735; color:#8da1b7; padding:8px; border:0; border-bottom:1px solid #344254; }
QTextBrowser, QPlainTextEdit { background:#0e1520; border:1px solid #273343; border-radius:7px; padding:8px; }
QSlider::groove:horizontal { height:5px; background:#314154; border-radius:2px; }
QSlider::sub-page:horizontal { background:#54d5bf; border-radius:2px; }
QSlider::handle:horizontal { background:#c8fff5; width:14px; margin:-5px 0; border-radius:7px; }
QCheckBox { spacing:8px; padding:4px 0; }
QTabBar::tab { background:#172130; padding:10px 18px; border-bottom:2px solid transparent; }
QTabBar::tab:selected { color:#5ddbc7; border-bottom-color:#54d5bf; }
QTabWidget::pane { border:1px solid #273343; }
QScrollBar:vertical { background:#11161f; width:9px; }
QScrollBar::handle:vertical { background:#354458; min-height:30px; border-radius:4px; }
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height:0; }
QSplitter::handle { background:#0c1118; width:12px; }
"""
_assets = Path(__file__).resolve().parent / "assets"
STYLE += f"""
QSpinBox::up-arrow, QDoubleSpinBox::up-arrow {{ image:url("{(_assets / 'arrow-up.svg').as_posix()}"); width:10px; height:6px; }}
QSpinBox::down-arrow, QDoubleSpinBox::down-arrow {{ image:url("{(_assets / 'arrow-down.svg').as_posix()}"); width:10px; height:6px; }}
"""

def label(text, name=None):
    widget = QLabel(text)
    if name:
        widget.setObjectName(name)
    widget.setWordWrap(True)
    return widget

def combo(items):
    widget = QComboBox()
    widget.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
    widget.setMinimumContentsLength(12)
    for text, value in items:
        widget.addItem(text, value)
    return widget

def human_bytes(value):
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if value < 1024:
            return f"{value:.2f} {unit}" if unit != "B" else f"{value:,} B"
        value /= 1024
    return f"{value:.2f} PiB"

class Worker(QThread):
    result = Signal(object)
    error = Signal(str)
    status = Signal(str)

    def __init__(self, function, parent=None):
        super().__init__(parent)
        self.function = function
        self.cancel = TaskControl()

    def run(self):
        try:
            self.result.emit(self.function(self))
        except Exception as error:
            self.error.emit(str(error))

class EncodeWorker(QThread):
    update = Signal(str, float, str)
    metrics = Signal(str, object)
    result = Signal(str, object)
    error = Signal(str, str)

    def __init__(self, jobs, devices, workers, parent=None):
        super().__init__(parent)
        self.jobs, self.devices, self.workers = jobs, devices, workers
        self.cancel = TaskControl(jobs[0][0].settings.resource_percent if jobs else 100)
        self.controls = {p.info.path: TaskControl(parent=self.cancel) for p, _ in jobs}
        self.device_lock = threading.Condition()
        self.available = list(devices)
        self.assigned_devices = {}

    def _one(self, plan, output):
        key, device = plan.info.path, None
        try:
            self.cancel.wait_if_paused()
            if self.devices and not plan.passthrough and plan.settings.mode in ("size", "quality"):
                def supported(d):
                    encoder = engine.SOFTWARE[plan.video_codec] if d["kind"] == "cpu" else f"{plan.video_codec}_{d['kind']}"
                    assigned = self.assigned_devices.get(key)
                    return encoder in d.get("encoders", []) and (not assigned or assigned == [d["kind"], d["index"], d["name"]])
                with self.device_lock:
                    while device is None:
                        if self.cancel.is_set():
                            raise engine.Cancelled("已取消")
                        for candidate in self.available:
                            if supported(candidate):
                                device = candidate
                                self.available.remove(candidate)
                                break
                        if device is None:
                            if not any(supported(d) for d in self.devices):
                                raise RuntimeError("所选设备均不支持当前编码，请选择自动或 CPU。")
                            self.device_lock.wait(.2)
            result = engine.run_job(plan, output, lambda p, s: self.update.emit(key, p, s), self.controls[key], device,
                                    lambda data: self.metrics.emit(key, data))
            self.result.emit(key, result)
        except Exception as error:
            log_path = getattr(error, "activity_log_path", None)
            self.error.emit(key, str(error) + (f"\n任务日志：{log_path}" if log_path else ""))
        finally:
            if device is not None:
                with self.device_lock:
                    self.available.append(device)
                    self.device_lock.notify_all()

    def run(self):
        with ThreadPoolExecutor(max_workers=self.workers, thread_name_prefix="compress") as pool:
            for future in as_completed([pool.submit(self._one, p, out) for p, out in self.jobs]):
                future.result()

class AdvancedDialog(QDialog):
    def __init__(self, settings, parent=None):
        super().__init__(parent)
        self.setWindowTitle("高级设置 · 明确更改默认规则")
        self.resize(630, 580)
        self.settings = copy.deepcopy(settings)
        layout = QVBoxLayout(self)
        layout.addWidget(label("默认保留原规格。只更改你明确选择的参数；输出后验证媒体属性。", "muted"))
        tabs = QTabWidget()
        layout.addWidget(tabs)
        page = QWidget()
        form = QFormLayout(page)
        form.setSpacing(14)
        self.codec = combo([("跟随原视频", "source"), ("H.264 / AVC", "h264"), ("HEVC / H.265", "hevc"), ("AV1", "av1"), ("VP9", "vp9")])
        self.container = combo([("保留原封装", "source"), ("Matroska · MKV", "mkv"), ("MP4", "mp4"), ("QuickTime · MOV", "mov"), ("WebM", "webm")])
        self.preset = combo([("最佳压缩效率（最慢预设）", "best"), ("平衡", "balanced"), ("更快", "fast")])
        self.decode = combo([("自动 · 兼容 GPU 自行解码并编码", "auto"), ("CPU 解码（兼容／对照测试）", "cpu")])
        self.decode.setCurrentIndex(max(0, self.decode.findData(settings.decode_mode)))
        self.split = combo([("驱动自动 · 保留默认画质策略", "auto"), ("强制多 NVENC 分帧 · 优先吞吐量", "forced"), ("禁用分帧", "disabled")])
        self.split.setCurrentIndex(max(0, self.split.findData(settings.nvenc_split)))
        self.split.setToolTip("适用于支持多个 NVENC 引擎的 NVIDIA HEVC/AV1 有损编码。强制分帧可能降低同码率压缩效率；预检失败恢复自动。无损模式忽略此项。")
        self.chunk = QSpinBox()
        self.chunk.setRange(1, 600)
        self.chunk.setValue(round(settings.parallel_chunk_seconds))
        self.chunk.setSuffix(' 秒')
        self.chunk.setToolTip('默认约 60 秒，边界靠近关键帧；小片段减少拖尾，但启动开销、关键帧和接缝会增加。')
        self.quality = QSpinBox()
        self.quality.setRange(0, 51)
        self.quality.setSpecialValueText("0 · 无损（可能增大文件）")
        self.quality.setValue(settings.quality)
        self.strict = QCheckBox("严格校验媒体属性；不通过则不交付")
        self.strict.setChecked(settings.strict)
        for widget, value in ((self.codec, settings.video_codec), (self.container, settings.output_container), (self.preset, settings.preset)):
            widget.setCurrentIndex(max(0, widget.findData(value)))
        for name, widget in (("视频编码", self.codec), ("输出封装", self.container), ("压缩预设", self.preset), ("无大小上限时的质量值", self.quality)):
            form.addRow(name, widget)
        form.addRow(self.strict)
        form.addRow("视频解码", self.decode)
        form.addRow("NVIDIA 多编码引擎", self.split)
        form.addRow('并行／续作分段时长', self.chunk)
        self.validation = combo([("自动 · 长视频省时，无损仍完整校验", "auto"), ("省时 · 完整包时间轴＋多点解码抽检", "fast"), ("完整 · 每帧时间轴与完整解码", "full")])
        self.validation.setCurrentIndex(max(0, self.validation.findData(settings.validation_mode)))
        form.addRow("成品校验", self.validation)
        form.addRow(label("自动：普通压缩 ≥10 分钟时使用省时校验；无损或改帧率仍完整校验。省时模式检查全片包时间轴与保留轨道，最多抽检 6 处、每处 3 秒；不保证每帧均可解码，也不做逐帧像素比较。", "muted"))
        self.fit = combo([("省时 · 首次低于目标即校验交付", "first_below"), ("继续逼近 · 允许额外完整编码", "close")])
        self.fit.setCurrentIndex(max(0, self.fit.findData(settings.fit_strategy)))
        self.attempts = QSpinBox()
        self.attempts.setRange(1, 12)
        self.attempts.setValue(settings.max_attempts)
        self.tolerance = QDoubleSpinBox()
        self.tolerance.setRange(.2, 25)
        self.tolerance.setSuffix("%")
        self.tolerance.setValue(settings.size_tolerance * 100)
        self.below = combo([("原样复制并校验", "copy"), ("自动队列跳过，手动时复制", "skip_watch"), ("仍然编码", "encode")])
        self.below.setCurrentIndex(max(0, self.below.findData(settings.below_limit)))
        form.addRow("原片已低于目标且无需编辑", self.below)
        self.scenes = QCheckBox("按各段源码率估算复杂度并分配预算（单片并行或断点分段）")
        self.scenes.setChecked(settings.scene_budget)
        form.addRow(self.scenes)
        form.addRow("大小拟合", self.fit)
        form.addRow("最多完整编码轮数", self.attempts)
        form.addRow("逼近模式允许低于目标", self.tolerance)
        form.addRow(label("默认不为了填满空间再编码。超限或音频占比不合格时仍需调整；逼近模式可以提前交付已有候选。", "muted"))
        form.addRow(label("质量值越低失真越少。0 使用可验证的无损路径。最慢预设通常提高压缩效率，实际收益因素材而异。重新编码会改变内部预测、GOP、编码器标签等结构。", "muted"))
        encoding_scroll = QScrollArea()
        encoding_scroll.setWidgetResizable(True)
        encoding_scroll.setWidget(page)
        tabs.addTab(encoding_scroll, "编码与质量")
        page = QWidget()
        form = QFormLayout(page)
        self.audio = combo([("所有音轨原样复制（默认）", "copy"), ("自动判断（可能只留一轨）", "auto"), ("单轨应急 · 逐级降低", "emergency"), ("保持原音频体积占比", "proportional"), ("无损压缩 · MKV 浮点用 WavPack，整数用 FLAC", "lossless")])
        self.audio.setCurrentIndex(max(0, self.audio.findData(settings.audio_policy)))
        form.addRow("音频策略", self.audio)
        form.addRow(label("自动规则：音频占可用目标空间 ≤35% 时复制；≥60% 时保留默认音轨并逐级降低码率；其余按源文件占比分配。\n\n应急处理会删除其余音轨。有损重编码不能保留原 PCM 位深和音频样本；默认保持声道、布局与采样率。\n\n最高画质只有勾选处理音频时才会转换。无损策略适用于 32 位浮点、16/24 位整数 PCM，保留全部音轨，需播放器支持。", "muted"))
        tabs.addTab(page, "音频规则")
        page = QWidget()
        form = QFormLayout(page)
        self.width, self.height = QSpinBox(), QSpinBox()
        for widget, value in ((self.width, settings.width), (self.height, settings.height)):
            widget.setRange(0, 16384)
            widget.setSpecialValueText("跟随源")
            widget.setValue(value)
        self.fps = QLineEdit(settings.frame_rate)
        self.fps.setPlaceholderText("留空保留源；例如 60 或 30000/1001")
        self.pixel = combo([("保留源色度采样与位深", "source"), ("4:2:0 · 8 bit", "yuv420p"), ("4:2:0 · 10 bit", "yuv420p10le"), ("4:4:4 · 10 bit", "yuv444p10le")])
        self.pixel.setCurrentIndex(max(0, self.pixel.findData(settings.pixel_format)))
        for name, widget in (("输出宽度", self.width), ("输出高度", self.height), ("输出帧率", self.fps), ("像素格式", self.pixel)):
            form.addRow(name, widget)
        self.resize_engine = combo([("Lanczos（默认）", "lanczos"), ("libplacebo · Vulkan EWA Lanczos", "libplacebo")])
        self.resize_engine.setCurrentIndex(max(0, self.resize_engine.findData(settings.resize_engine)))
        form.addRow("缩放引擎", self.resize_engine)
        form.addRow(label("只在指定宽或高时缩放。libplacebo 需要 Vulkan，限标明色彩的 SDR 4:2:0 原像素格式，不能与强制 CPU 同用。", "muted"))
        form.addRow(label("只填写宽或高时，另一边按比例计算。更改帧率会改变时间轴；降色深会丢失精度。HDR 色彩转换暂不提供：更改标签与转换实际色彩不同。", "muted"))
        tabs.addTab(page, "视频规格")
        page = QWidget()
        form = QFormLayout(page)
        form.addRow(label("勾选混合队列／单视频并行允许使用的设备。CPU、核显和独显可以自由组合。最高画质无损模式会排除不支持无损的设备。", "muted"))
        self.device_boxes = []
        data = getattr(parent, "capabilities", {})
        for device in data.get("devices", []):
            if device.get("usable"):
                key = f"{device['kind']}:{device['index']}"
                box = QCheckBox(device["name"] + " · " + device["kind"].upper())
                box.setChecked((device["kind"] != "cpu" if not settings.selected_devices else key in settings.selected_devices))
                form.addRow(box)
                self.device_boxes.append((key, box))
        if not self.device_boxes:
            form.addRow(label("硬件检测尚未完成，请稍后再打开此页。", "muted"))
        tabs.addTab(page, "参与设备")
        changing_speed = settings.retiming
        self.fps.setEnabled(not changing_speed)
        if changing_speed:
            self.fps.setToolTip("变速任务使用「变速」页中的帧率上限。")
        page = QWidget()
        form = QFormLayout(page)
        self.speed_max_fps = QLineEdit(settings.speed_max_fps)
        self.speed_max_fps.setPlaceholderText("留空保留全部帧，例如 60 或 60000/1001")
        self.speed_change_pitch = QCheckBox("允许音高随倍速变化")
        self.speed_change_pitch.setChecked(settings.speed_change_pitch)
        self.speed_audio_engine = combo([("atempo（默认）", "atempo"), ("Rubber Band · 高质量", "rubberband")])
        self.speed_audio_engine.setCurrentIndex(max(0, self.speed_audio_engine.findData(settings.speed_audio_engine)))
        self.speed_audio_engine.setEnabled(not settings.speed_change_pitch)
        self.speed_change_pitch.toggled.connect(self.speed_audio_engine.setDisabled)
        form.addRow("输出帧率上限 (fps)", self.speed_max_fps)
        form.addRow(self.speed_change_pitch)
        form.addRow("保音高引擎", self.speed_audio_engine)
        form.addRow(label("Rubber Band 使用更多 CPU。若所选 FFmpeg 缺少此滤镜，任务会停止并提示。", "muted"))
        form.addRow(label("上限仅在变速后的帧率超过设定值时生效，届时需舍去部分帧。默认同步调整各音轨的播放速度并保持音高。", "muted"))
        speed_tab = tabs.addTab(page, "变速")
        tabs.setTabEnabled(speed_tab, changing_speed)
        if changing_speed:
            tabs.setCurrentIndex(speed_tab)
        if settings.mode == "speed":
            for tab in range(speed_tab):
                tabs.setTabEnabled(tab, False)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.button(QDialogButtonBox.StandardButton.Ok).setText("应用")
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setText("取消")
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def value(self):
        return replace(self.settings, video_codec=self.codec.currentData(), output_container=self.container.currentData(),
                       preset=self.preset.currentData(), quality=self.quality.value(), strict=self.strict.isChecked(),
                       decode_mode=self.decode.currentData(), below_limit=self.below.currentData(), scene_budget=self.scenes.isChecked(),
                       nvenc_split=self.split.currentData(),
                       parallel_chunk_seconds=self.chunk.value(),
                       validation_mode=self.validation.currentData(),
                       audio_policy=self.audio.currentData(), width=self.width.value(), height=self.height.value(),
                       frame_rate=self.fps.text().strip(), pixel_format=self.pixel.currentData(),
                       resize_engine=self.resize_engine.currentData(), speed_audio_engine=self.speed_audio_engine.currentData(),
                       speed_max_fps=self.speed_max_fps.text().strip(), speed_change_pitch=self.speed_change_pitch.isChecked(),
                       fit_strategy=self.fit.currentData(), max_attempts=self.attempts.value(), size_tolerance=self.tolerance.value() / 100,
                       selected_devices=[key for key, box in self.device_boxes if box.isChecked()] or (["none"] if self.device_boxes else self.settings.selected_devices))

class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle(f"帧度 FrameShrink {__version__} · 视频处理工作台")
        self.resize(1270, 930)
        self.setMinimumSize(1020, 780)
        self.setStyleSheet(STYLE)
        self.setAcceptDrops(True)
        self.preferences, self.settings = QSettings(), Settings()
        self._queue_touched = False
        self.saved_queue = self.preferences.value("queue_backup", "")
        self.paths, self.infos, self.results, self.capabilities = [], {}, {}, {}
        self.job_metrics = {}
        self.resume_destinations = {}
        self.restore_device = None
        self.paused_rows = {}
        self.background, self.analysis_pending = [], []
        self.analysis_worker = self.encoding_worker = None
        self.analysis_active = False
        self.busy = False
        self.merge_active = False
        self.previous_device_mode = "auto"
        self._construct()
        tools = self.menuBar().addMenu("工具")
        self.merge_action = tools.addAction("同规格无损合并…", self._merge)
        tools.addAction("画质试编与逐帧对比…", self._quality_preview)
        from .hardware_monitor import open_monitor
        tools.addAction("硬件实时监测…", lambda: open_monitor(self))
        from .component_dialog import open_components
        tools.addAction("组件管理与修复…", lambda: open_components(self))
        tools.addSeparator()
        tools.addAction("检查桌面更新…", lambda: self._check_updates(False))
        tools.addAction("查看发布历史与旧版本…", lambda: QDesktopServices.openUrl(
            QUrl("https://github.com/BCSDL/FrameShrink/releases")))
        self.preview_updates = tools.addAction("包含预发布版更新")
        self.preview_updates.setCheckable(True)
        self.preview_updates.setChecked(self.preferences.value("preview_updates", False, type=bool))
        self.preview_updates.toggled.connect(lambda enabled: self.preferences.setValue("preview_updates", enabled))
        auto = tools.addAction("启动时检查更新（仅提醒）")
        auto.setCheckable(True)
        auto.setChecked(self.preferences.value("check_updates", False, type=bool))
        auto.toggled.connect(lambda value: self.preferences.setValue("check_updates", value))
        if auto.isChecked():
            QTimer.singleShot(2000, self, lambda: self._check_updates(True))
        self.watch_panel = WatchPanel(self)
        self.watch_button.clicked.connect(self.watch_panel.open)
        self._detect()
        self.control_timer = QTimer(self)
        self.control_timer.timeout.connect(self._refresh_controls)
        self.control_timer.setInterval(250)
        self.backup_timer = QTimer(self)
        self.backup_timer.timeout.connect(self._save_queue)
        self.backup_timer.setSingleShot(True)
        self.backup_timer.setInterval(700)
        for signal in (self.workers.valueChanged, self.device_select.currentIndexChanged,
                       self.output.textChanged, self.output_name.textChanged):
            signal.connect(self._schedule_backup)
        saved = self.preferences.value("desktop_profile_v1", "")
        if saved:
            self._restore_queue(profile=saved)

    def _schedule_backup(self, *_):
        if self._queue_touched and hasattr(self, "backup_timer"):
            self.backup_timer.start()

    def _track(self, worker):
        self.background.append(worker)
        worker.finished.connect(self._retire_worker)

    def _retire_worker(self):
        worker = self.sender()
        if worker in self.background:
            self.background.remove(worker)
            if self.encoding_worker is worker:
                self.encoding_worker = None
            if self.analysis_worker is worker:
                self.analysis_worker = None
            worker.deleteLater()

    def _card(self, title):
        card = QFrame()
        card.setObjectName("card")
        body = QVBoxLayout(card)
        body.setContentsMargins(18, 16, 18, 18)
        body.setSpacing(12)
        body.addWidget(label(title, "section"))
        return card, body

    def _construct(self):
        central = QWidget()
        self.setCentralWidget(central)
        layout = QVBoxLayout(central)
        layout.setContentsMargins(26, 22, 26, 20)
        layout.setSpacing(16)
        top = QHBoxLayout()
        titles = QVBoxLayout()
        title = label("帧度  /  FrameShrink", "title")
        title.setWordWrap(False)
        titles.addWidget(title)
        titles.addWidget(label("保留媒体规格 · 自动分配码率 · 输出后实测校验", "muted"))
        top.addLayout(titles, 1)
        self.merge_button = QPushButton("合并视频…")
        self.merge_button.setToolTip("独立打开同规格合并列表，可调整顺序，保留所有音视频原码流。")
        self.merge_button.clicked.connect(self._merge)
        top.addWidget(self.merge_button)
        self.hardware_label = label("● 正在实测硬件编码能力…", "accent")
        self.hardware_label.setMaximumWidth(410)
        self.hardware_label.setMinimumWidth(300)
        top.addWidget(self.hardware_label)
        layout.addLayout(top)
        splitter = QSplitter(Qt.Orientation.Horizontal)
        layout.addWidget(splitter, 1)
        left = QWidget()
        left_layout = QVBoxLayout(left)
        left_layout.setContentsMargins(0, 0, 0, 0)
        left_layout.setSpacing(16)
        card, body = self._card("01   源视频与任务队列")
        card.setMinimumHeight(265)
        actions = QHBoxLayout()
        self.add_button, self.remove_button = QPushButton("＋ 添加视频"), QPushButton("移除选中")
        self.add_button.clicked.connect(self._choose_files)
        self.remove_button.clicked.connect(self._remove)
        actions.addWidget(self.add_button)
        actions.addWidget(self.remove_button)
        self.watch_button = QPushButton("监视文件夹")
        actions.addWidget(self.watch_button)
        self.restore_button = QPushButton("恢复上次队列")
        self.restore_button.setVisible(bool(self.saved_queue))
        self.restore_button.setToolTip("恢复未完成的文件、设备和输出设置。启用断点续作的任务会检查并复用已保存的视频段。")
        self.restore_button.clicked.connect(self._restore_queue)
        actions.addWidget(self.restore_button)
        actions.addStretch()
        self.queue_count = label("也可拖入视频文件", "muted")
        actions.addWidget(self.queue_count)
        body.addLayout(actions)
        self.table = QTableWidget(0, 6)
        self.table.setHorizontalHeaderLabels(["视频文件", "原始体积", "状态", "进度", "本阶段已处理", "本阶段预计剩余"])
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.table.horizontalHeader().setMinimumSectionSize(70)
        self.table.horizontalHeader().setSectionsMovable(False)
        for index, width in ((1, 115), (2, 160), (3, 70), (4, 135), (5, 145)):
            self.table.setColumnWidth(index, width)
        self.table.verticalHeader().hide()
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setAlternatingRowColors(True)
        self.table.setTextElideMode(Qt.TextElideMode.ElideMiddle)
        self.table.setWordWrap(False)
        self.table.verticalHeader().setDefaultSectionSize(34)
        self.table.itemSelectionChanged.connect(self._preview)
        self.table.setMinimumHeight(100)
        self.table.setMaximumHeight(150)
        body.addWidget(self.table)
        self.metrics_label = label("编码开始后显示帧数、速度和本轮预计剩余；后续拟合与最终校验另计。", "muted")
        self.metrics_label.setWordWrap(True)
        body.addWidget(self.metrics_label)
        layout.insertWidget(1, card)
        card, body = self._card("02   原始规格与处理方案")
        tabs = QTabWidget()
        self.preview, self.media_detail = QTextBrowser(), QPlainTextEdit()
        self.media_detail.setReadOnly(True)
        tabs.addTab(self.preview, "自动方案")
        tabs.addTab(self.media_detail, "全部媒体属性")
        body.addWidget(tabs)
        left_layout.addWidget(card, 3)
        splitter.addWidget(left)
        scroll = QScrollArea()
        self.options_scroll = scroll
        scroll.setMinimumWidth(400)
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        right = QWidget()
        right_layout = QVBoxLayout(right)
        right_layout.setContentsMargins(0, 0, 0, 0)
        right_layout.setSpacing(16)
        card, body = self._card("03   处理目标")
        self.mode = combo([("视频压缩 · 指定大小", "size"), ("视频压缩 · 最高画质", "quality"),
                           ("仅变速 · 保留原帧", "speed"), ("旋转与镜像", "orient"),
                           ("视频拆分 · 每段大小上限", "split_size"), ("视频拆分 · 每段时长上限", "split_time"),
                           ("视频拆分 · 大小／时长先到即拆", "split_both")])
        self.mode.currentIndexChanged.connect(self._changed)
        body.addWidget(self.mode)
        self.target_row = QWidget()
        line = QHBoxLayout(self.target_row)
        line.setContentsMargins(0, 0, 0, 0)
        self.target = QDoubleSpinBox()
        self.target.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.target.setMinimumWidth(120)
        self.target.setDecimals(3)
        self.target.setRange(.001, 1000000)
        self.target.setValue(100)
        self.target.valueChanged.connect(self._changed)
        self.units = combo([("MiB · 1024", 1024**2), ("GiB · 1024", 1024**3), ("MB · 1000", 1000**2), ("GB · 1000", 1000**3)])
        self.units.setMinimumContentsLength(8)
        self.units.currentIndexChanged.connect(self._changed)
        line.addWidget(self.target, 1)
        line.addWidget(self.units)
        body.addWidget(self.target_row)
        self.speed_check = QCheckBox("同时变速")
        self.speed_check.toggled.connect(self._changed)
        body.addWidget(self.speed_check)
        self.speed_row = QWidget()
        rate_layout = QHBoxLayout(self.speed_row)
        rate_layout.setContentsMargins(0, 0, 0, 0)
        rate_layout.addWidget(label("播放倍速"))
        self.speed_factor = QLineEdit("1")
        self.speed_factor.setPlaceholderText("例如 0.5、1.5 或 3/2")
        self.speed_factor.setToolTip("相对于源文件当前的播放速度。输入大于零的倍数，小于 1 即为慢放。")
        self.speed_factor.textChanged.connect(self._changed)
        rate_layout.addWidget(self.speed_factor, 1)
        rate_layout.addWidget(label("×"))
        body.addWidget(self.speed_row)
        self.orientation_row = QWidget()
        orientation_form = QFormLayout(self.orientation_row)
        orientation_form.setContentsMargins(0, 0, 0, 0)
        self.orientation_rotation = combo([("顺时针 90°", 90), ("逆时针 90°", 270),
                                           ("180°", 180), ("不旋转", 0)])
        self.orientation_mirror = combo([("不镜像", "none"), ("左右镜像", "horizontal"), ("上下镜像", "vertical")])
        self.orientation_method = combo([("变换画面像素", "pixels"), ("只改显示标记", "metadata")])
        for caption, control in (("旋转", self.orientation_rotation), ("旋转后镜像", self.orientation_mirror),
                                 ("输出方式", self.orientation_method)):
            orientation_form.addRow(caption, control)
            control.currentIndexChanged.connect(self._changed)
        body.addWidget(self.orientation_row)
        self.split_time_row = QWidget()
        time_layout = QVBoxLayout(self.split_time_row)
        time_layout.setContentsMargins(0, 0, 0, 0)
        time_layout.addWidget(label("每段时长上限"))
        line = QHBoxLayout()
        time_layout.addLayout(line)
        self.split_time = QDoubleSpinBox()
        self.split_time.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.split_time.setMinimumWidth(120)
        self.split_time.setDecimals(3)
        self.split_time.setRange(.001, 1_000_000)
        self.split_time.setValue(10)
        self.split_time.valueChanged.connect(self._changed)
        self.split_time_units = combo([("分钟", 60), ("秒", 1), ("小时", 3600)])
        self.split_time_units.setMinimumContentsLength(3)
        self.split_time_units.currentIndexChanged.connect(self._changed)
        line.addWidget(self.split_time, 1)
        line.addWidget(self.split_time_units)
        body.addWidget(self.split_time_row)
        self.audio_check = QCheckBox("最高画质模式下也自动处理音频")
        self.audio_check.stateChanged.connect(self._changed)
        body.addWidget(self.audio_check)
        self.resume_check = QCheckBox("断点续作 · 保存已完成的视频段")
        self.resume_check.setToolTip("单张显卡也可使用。默认约每 60 秒素材保存一段，可在高级设置调整。重启后恢复队列并点击开始压缩。")
        self.resume_check.stateChanged.connect(self._changed)
        body.addWidget(self.resume_check)
        self.mode_note = label("", "muted")
        body.addWidget(self.mode_note)
        self.advanced_button = QPushButton("高级设置  ›")
        self.advanced_button.clicked.connect(self._advanced)
        body.addWidget(self.advanced_button)
        right_layout.addWidget(card)
        card, body = self._card("04   设备与资源")
        self.device_mode = combo([("自动 · 优先 GPU 硬解硬编", "auto"), ("强制 CPU 软解软编", "cpu"), ("指定硬件设备", "gpu"), ("混合队列 · 多显卡／可选 CPU", "mixed"), ("单视频并行 · 多显卡／可选 CPU", "parallel")])
        self.device_mode.currentIndexChanged.connect(self._changed)
        body.addWidget(self.device_mode)
        self.orientation_device = combo([("自动 · 优先可用的无损硬编", "auto"), ("强制 CPU 软解软编 · 无损", "cpu")])
        self.orientation_device.setAccessibleName("画面变换编码设备")
        self.orientation_device.currentIndexChanged.connect(self._changed)
        body.addWidget(self.orientation_device)
        self.device_select = QComboBox()
        self.device_select.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.device_select.setMinimumContentsLength(12)
        self.device_select.currentIndexChanged.connect(self._preview)
        body.addWidget(self.device_select)
        line = QHBoxLayout()
        line.addWidget(label("最大并行任务"))
        self.workers = QSpinBox()
        self.workers.setRange(1, 16)
        self.workers.setValue(1)
        line.addWidget(self.workers)
        body.addLayout(line)
        self.budget_label = label("", "accent")
        body.addWidget(self.budget_label)
        self.budget = QSlider(Qt.Orientation.Horizontal)
        self.budget.setRange(MIN_BUDGET, 100)
        self.budget.setValue(100)
        self.budget.valueChanged.connect(self._changed)
        body.addWidget(self.budget)
        resource_actions = QHBoxLayout()
        self.background_button = QPushButton("留出资源 · 25%")
        self.background_button.clicked.connect(lambda: self.budget.setValue(25))
        self.full_speed_button = QPushButton("全速")
        self.full_speed_button.clicked.connect(lambda: self.budget.setValue(100))
        resource_actions.addWidget(self.background_button)
        resource_actions.addWidget(self.full_speed_button)
        body.addLayout(resource_actions)
        body.addWidget(label("运行百分比是编码进程执行时间预算；实际 CPU/GPU 占用会浮动。", "muted"))
        self.device_note = label("", "muted")
        body.addWidget(self.device_note)
        self.codec_status = label("", "accent")
        self.codec_status.setTextFormat(Qt.TextFormat.PlainText)
        self.codec_status.setVisible(False)
        body.addWidget(self.codec_status)
        right_layout.addWidget(card)
        card, body = self._card("05   输出位置")
        line = QHBoxLayout()
        movies = QStandardPaths.writableLocation(QStandardPaths.StandardLocation.MoviesLocation)
        self.output = QLineEdit(self.preferences.value("output_dir", str(Path(movies or Path.home()) / "FrameShrink")))
        line.addWidget(self.output, 1)
        choose = QPushButton("浏览")
        choose.clicked.connect(self._choose_output)
        line.addWidget(choose)
        body.addLayout(line)
        self.output_name = QLineEdit("{name}_compressed")
        body.addWidget(self.output_name)
        body.addWidget(label("文件名中的 {name} 代表原文件名。已有文件自动避让，并生成校验报告。", "muted"))
        right_layout.addWidget(card)
        right_layout.addStretch()
        scroll.setWidget(right)
        splitter.addWidget(scroll)
        splitter.setSizes([760, 410])
        self.log = QPlainTextEdit()
        self.log.setReadOnly(True)
        self.log.setMaximumBlockCount(300)
        self.log.setMaximumHeight(88)
        self.log.setPlaceholderText("任务日志 · 校验结果与错误原因")
        layout.addWidget(self.log)
        bottom = QHBoxLayout()
        self.status = label("添加视频后自动分析。", "muted")
        bottom.addWidget(self.status, 1)
        self.cancel_button = QPushButton("取消任务")
        self.cancel_button.setObjectName("danger")
        self.cancel_button.setEnabled(False)
        self.cancel_button.clicked.connect(self._cancel)
        self.pause_button = QPushButton("暂停")
        self.pause_button.setEnabled(False)
        self.pause_button.clicked.connect(self._pause)
        bottom.addWidget(self.pause_button)
        self.finish_button = QPushButton("交付已有候选")
        self.finish_button.setEnabled(False)
        self.finish_button.setToolTip("停止所选任务的后续拟合，完整校验此前低于目标的候选后保存。批次已暂停时会恢复批次。")
        self.finish_button.clicked.connect(self._finish_candidate)
        bottom.addWidget(self.finish_button)
        bottom.addWidget(self.cancel_button)
        open_button = QPushButton("打开目录")
        directory_menu = QMenu(open_button)
        directory_menu.addAction("输出目录", self._open_output)
        directory_menu.addAction("任务日志目录", self._open_logs)
        open_button.setMenu(directory_menu)
        bottom.addWidget(open_button)
        self.start_button = QPushButton("开始压缩  →")
        self.start_button.setObjectName("primary")
        self.start_button.clicked.connect(self._start)
        bottom.addWidget(self.start_button)
        layout.addLayout(bottom)
        self._changed()

    def _detect(self):
        worker = Worker(lambda w: engine.capabilities(), self)
        worker.result.connect(self._hardware_ready)
        worker.error.connect(self._hardware_failed)
        self._track(worker)
        worker.start()

    def _hardware_failed(self, error):
        self._hardware_ready({"devices": [], "error": error})
        self.hardware_label.setText("● 硬件检测失败 · 可直接选择 CPU 软解软编")
        self.log.appendPlainText("硬件检测失败，保留 CPU 路径。" + error)

    def _hardware_ready(self, data):
        self.capabilities = data
        devices = [d for d in data.get("devices", []) if d.get("usable") and d.get("kind") != "cpu"]
        self.device_select.clear()
        for device in devices:
            self.device_select.addItem(f"{device['name']} · {device['kind'].upper()} #{device['index']}", device)
        self._select_restored_device()
        self.hardware_label.setText(f"● {len(devices)} 个硬件后端实测可用 · CPU 软解软编")
        self.hardware_label.setToolTip("\n".join(d.get("reason", "") for d in data.get("devices", [])))
        self.log.appendPlainText("设备检测：" + "；".join(d["name"] + " / " + ", ".join(d.get("encoders", [])) for d in data.get("devices", []) if d.get("usable")))
        self._preview()

    def _merge(self):
        if self.busy or self.merge_active:
            return
        from .merge_dialog import MergeDialog
        dialog = MergeDialog(self, self.paths, self.output.text().strip())
        self.merge_active = True
        self.watch_panel.manual()
        try:
            dialog.exec()
        finally:
            self.merge_active = False
            self.watch_panel.manual()
            dialog.deleteLater()

    def _choose_files(self):
        paths, _ = QFileDialog.getOpenFileNames(self, "选择源视频", self.preferences.value("input_dir", ""), "视频 (*.mkv *.mp4 *.mov *.m4v *.webm *.avi *.ts *.m2ts);;所有文件 (*)")
        if paths:
            self.preferences.setValue("input_dir", str(Path(paths[0]).parent))
        self.add_files(paths)

    def _select_restored_device(self):
        if self.restore_device and self.capabilities:
            for index in range(self.device_select.count()):
                device = self.device_select.itemData(index)
                if [device["kind"], device["index"], device["name"]] == self.restore_device:
                    self.device_select.setCurrentIndex(index)
                    break
            else:
                self.device_select.setCurrentIndex(-1)
                self.log.appendPlainText("上次选定的显卡当前不可用，请重新选择设备。")
            self.restore_device = None

    def add_files(self, paths):
        if self.busy:
            return
        self._queue_touched = True
        for source in paths:
            path = str(Path(source).resolve())
            if not Path(path).is_file() or path in self.paths:
                continue
            self.paths.append(path)
            row = self.table.rowCount()
            self.table.insertRow(row)
            for column, text in enumerate((Path(path).name, human_bytes(Path(path).stat().st_size), "等待分析", "—", "—", "—")):
                self.table.setItem(row, column, QTableWidgetItem(text))
            self.table.item(row, 0).setToolTip(path)
            self.analysis_pending.append(path)
        self.queue_count.setText(f"{len(self.paths)} 个文件")
        if self.paths and self.table.currentRow() < 0:
            self.table.selectRow(0)
        self._analyze_next()
        self._save_queue()

    def _analyze_next(self):
        if self.analysis_active:
            return
        self.watch_panel.manual()
        if not self.analysis_pending:
            self.status.setText("分析完成，可预览方案并开始处理。")
            self.cancel_button.setEnabled(False)
            self.pause_button.setEnabled(False)
            self.pause_button.setText("暂停")
            self._preview()
            self._save_queue()
            return
        path = self.analysis_pending.pop(0)
        self._table_update(path, None, "分析中")
        worker = Worker(lambda w: probe(path, exact=True, progress=w.status.emit, cancel=w.cancel), self)
        worker.status.connect(self.status.setText)
        worker.result.connect(lambda info, p=path: self._analyzed(p, info))
        worker.error.connect(lambda e, p=path: self._analysis_error(p, e))
        worker.finished.connect(self._analysis_finished)
        self.analysis_worker = worker
        self.analysis_active = True
        self._track(worker)
        self.cancel_button.setEnabled(True)
        self.pause_button.setEnabled(True)
        worker.start()

    def _analysis_finished(self):
        # Keep analysis active until its queued result/error has reached the UI.
        self.analysis_active = False
        self._analyze_next()

    def _analyzed(self, path, info):
        if path in self.paths:
            self.infos[path] = info
            self._table_update(path, None, "待执行")
            self._preview()

    def _analysis_error(self, path, error):
        self._table_update(path, None, "分析失败")
        self.log.appendPlainText(f"{Path(path).name}：{error}")

    def _remove(self):
        if self.busy:
            return
        row = self.table.currentRow()
        if row >= 0:
            path = self.paths.pop(row)
            self.resume_destinations.pop(path, None)
            self.table.removeRow(row)
            self.infos.pop(path, None)
            self.analysis_pending = [p for p in self.analysis_pending if p != path]
            self.queue_count.setText(f"{len(self.paths)} 个文件")
            self._preview()
            self._save_queue()

    def _current_settings(self):
        value = copy.deepcopy(self.settings)
        value.mode = self.mode.currentData()
        if value.mode == "orient":
            value.orientation_rotation = self.orientation_rotation.currentData()
            value.orientation_mirror = self.orientation_mirror.currentData()
            value.orientation_method = self.orientation_method.currentData()
        else:
            value.orientation_rotation = Settings.orientation_rotation
            value.orientation_mirror = Settings.orientation_mirror
            value.orientation_method = Settings.orientation_method
        value.target_bytes = int(round(self.target.value() * self.units.currentData()))
        value.split_seconds = self.split_time.value() * self.split_time_units.currentData()
        compression = value.mode in ("size", "quality")
        value.speed_enabled = compression and self.speed_check.isChecked()
        changing_speed = value.mode == "speed" or value.speed_enabled
        value.speed_factor = self.speed_factor.text().strip() if changing_speed else "1"
        if changing_speed:
            value.frame_rate = ""
        else:
            value.speed_max_fps = ""
            value.speed_change_pitch = False
            value.speed_audio_engine = "atempo"
        value.process_audio = value.mode == "quality" and self.audio_check.isChecked()
        value.resume_segments = self.resume_check.isChecked() and compression and not changing_speed
        value.resource_percent = self.budget.value()
        value.workers = self.workers.value()
        value.acceleration = self.device_mode.currentData()
        if value.mode == "orient":
            value.acceleration = self.orientation_device.currentData() if value.orientation_method == "pixels" else "auto"
        value.encoder = "cpu" if value.acceleration == "cpu" else "auto"
        if value.acceleration == "cpu":
            value.decode_mode = "cpu"
        return value

    def _changed(self, *_):
        self._schedule_backup()
        if not hasattr(self, "mode_note"):
            return
        task_mode = self.mode.currentData()
        quality = task_mode == "quality"
        splitting = task_mode.startswith('split_')
        orienting = task_mode == "orient"
        self.orientation_row.setVisible(orienting)
        self.orientation_row.setEnabled(orienting and not self.busy)
        compression = task_mode in ("size", "quality")
        speed_only = task_mode == "speed"
        changing_speed = speed_only or (compression and self.speed_check.isChecked())
        self.speed_check.setVisible(compression)
        self.speed_check.setEnabled(compression and not self.busy)
        self.speed_row.setVisible(changing_speed)
        self.speed_factor.setEnabled(changing_speed and not self.busy)
        size_visible = task_mode in ("size", "split_size", "split_both")
        self.target_row.setVisible(size_visible)
        self.target.setEnabled(size_visible and not self.busy)
        self.units.setEnabled(size_visible and not self.busy)
        self.target.setToolTip('每段的严格大小上限，必须小于原文件大小。' if splitting else '压缩成品的严格大小上限。')
        self.split_time_row.setVisible(self.mode.currentData() in ('split_time', 'split_both'))
        self.split_time.setEnabled(not self.busy)
        self.split_time_units.setEnabled(not self.busy)
        self.audio_check.setVisible(quality)
        self.audio_check.setText("变速后按最高画质模式的规则压缩音频" if changing_speed else "最高画质模式下也自动处理音频")
        self.resume_check.setVisible(compression)
        self.resume_check.setEnabled(compression and not changing_speed and not self.busy)
        self.resume_check.setToolTip("组合导出需要重新生成变速时间轴，目前仅独立压缩支持断点续作。" if changing_speed else
                                    "按关键帧保存已完成的视频段。重启后恢复队列即可继续。")
        self.advanced_button.setVisible(not orienting)
        self.advanced_button.setEnabled(not orienting and not splitting and not self.busy)
        self.device_mode.setVisible(not orienting)
        self.device_select.setVisible(not orienting)
        pixel_transform = orienting and self.orientation_method.currentData() == "pixels"
        self.orientation_device.setVisible(pixel_transform)
        self.orientation_device.setEnabled(pixel_transform and not self.busy)
        self.device_mode.setEnabled(compression and not self.busy)
        self.workers.setEnabled(not splitting and not self.busy)
        if orienting:
            title, suffix = "导出旋转与镜像", "_oriented"
        elif splitting:
            title, suffix = "开始拆分", "_split"
        elif speed_only:
            title, suffix = "开始变速", "_retimed"
        elif changing_speed:
            title, suffix = "压缩并变速", "_compressed_retimed"
        else:
            title, suffix = "开始压缩", "_compressed"
        self.start_button.setText(title + '  →')
        if self.output_name.text() in ('{name}_compressed', '{name}_split', '{name}_retimed', '{name}_compressed_retimed', '{name}_oriented'):
            self.output_name.setText('{name}' + suffix)
        self.audio_check.setEnabled(quality and not self.busy)
        unit_bytes = self.units.currentData()
        unit_name = self.units.currentText().split(" · ")[0]
        strategy = "首次低于目标即校验交付" if self.settings.fit_strategy == "first_below" else "继续逼近目标，可交付已有候选"
        self.mode_note.setText("最高画质默认无损编码，文件可能变大。音频默认原样复制。" if quality else f"{strategy}。1 {unit_name} = {unit_bytes:,} 字节。")
        if orienting:
            self.mode_note.setText("以原片当前显示方向为起点，先旋转，再对旋转后的画面镜像。")
        elif speed_only:
            self.mode_note.setText("倍速按源文件当前播放时间计算。默认保留全部视频帧，音轨、字幕和章节同步变速。")
        elif quality and changing_speed:
            self.mode_note.setText("默认保留全部原帧。变速后按最高画质设置编码，文件可能变大。")
        if splitting:
            self.mode_note.setText(f'原码流复制，保留全部音轨／字幕／附件，不重新压缩。切点靠近关键帧，实测不得超过上限。1 {unit_name} = {unit_bytes:,} 字节。')
        mode = self.device_mode.currentData()
        if mode != self.previous_device_mode and mode in ("parallel", "mixed"):
            self.workers.setValue(max(2, min(4, len([d for d in self.capabilities.get("devices", []) if d.get("usable")]))))
        self.previous_device_mode = mode
        self.device_select.setEnabled(mode == "gpu" and not self.busy and compression)
        self.budget_label.setText(f"运行时间预算  {self.budget.value()}%" + (" · 尽量全速" if self.budget.value() == 100 else " · 近似节流"))
        if self.busy and self.encoding_worker:
            self.encoding_worker.cancel.set_percent(self.budget.value())
        self.device_note.setText({"auto": "优先兼容显卡硬解硬编，不支持时自动使用 CPU。", "cpu": "强制使用 CPU 解码和编码。原样复制的音轨无需转码。", "gpu": "所选显卡优先自行硬解硬编，不兼容时可选 CPU。", "mixed": "默认只用显卡处理多个任务，CPU 编码须在高级设置明确勾选。", "parallel": "复用初次分析索引，各显卡从两端领取分段；完成后继续领取，快卡处理更多。短片未必更快。"}.get(mode, ""))
        if splitting:
            self.device_note.setText('拆分以磁盘读写和封装为主，不调用硬件编码器；暂停和运行时间预算仍可使用。')
        elif orienting:
            self.device_note.setText("将方向写入每一帧，按新像素尺寸导出，适合上传平台。无损编码可能增加文件体积。"
                                     if self.orientation_method.currentData() == "pixels" else
                                     "MP4、MOV、M4V 可只写显示标记并复制原码流。播放方向取决于播放器或平台是否读取标记。")
        elif speed_only:
            self.device_note.setText("仅变速时优先复制视频码流，音轨按变速设置处理。")
        self._preview()

    def _preview(self, *_):
        if not hasattr(self, "codec_status"):
            return
        self.codec_status.setVisible(False)
        row = self.table.currentRow()
        if row < 0 or row >= len(self.paths):
            self.preview.setPlainText("拖入视频或点击“添加视频”。程序将读取各音轨、字幕、章节和色彩属性，再自动生成方案。")
            self.media_detail.clear()
            return
        info = self.infos.get(self.paths[row])
        if not info:
            self.preview.setPlainText("等待媒体分析。精确统计会扫描所有轨道的数据包，长视频可能需要一些时间。")
            return
        settings = self._current_settings()
        plan = build_plan(info, settings)
        summary = (["原样复制 · 无需编解码"] if plan.passthrough else
                   codec_summary(plan, self.capabilities, self.device_select.currentData()))
        self.codec_status.setText("\n".join(summary))
        self.codec_status.setVisible(True)
        v = info.video
        lines = [f"源文件：{Path(info.path).name}", f"体积：{human_bytes(info.size)} · 时长：{info.duration:.3f} 秒",
                 f"视频：{v.get('codec_name', '?')} · {v.get('width', '?')} × {v.get('height', '?')} · {v.get('avg_frame_rate', '?')} fps",
                 f"像素：{v.get('pix_fmt', '?')} · 色域 {v.get('color_primaries', '未标记')} · 传递 {v.get('color_transfer', '未标记')} · 范围 {v.get('color_range', '未标记')}",
                 f"音轨：{len(info.audios)} 条 · 字幕：{sum(s.get('codec_type') == 'subtitle' for s in info.streams)} 条 · 章节：{len(info.raw.get('chapters', []))} 个", "",
                 f"输出视频：{plan.video_codec} / {plan.output_suffix}", *summary]
        if settings.mode.startswith('split_'):
            if plan.target_bytes:
                lines.append(f'每段大小严格小于：{plan.target_bytes:,} 字节')
            if settings.mode != 'split_size':
                lines.append(f'每段时长不超过：{settings.split_seconds:g} 秒')
            lines += ['', *['• ' + text for text in plan.notes], *['✕ ' + text for text in plan.errors]]
            self.preview.setPlainText('\n'.join(lines))
            self.media_detail.setPlainText(json.dumps(info.raw, ensure_ascii=False, indent=2))
            return
        if settings.mode in ("speed", "orient") or settings.speed_enabled:
            if settings.mode == "size":
                lines.append(f"最终大小上限：{settings.target_bytes:,} 字节")
            lines += ["", *["• " + note for note in plan.notes], *["✕ " + error for error in plan.errors]]
            self.preview.setPlainText("\n".join(lines))
            self.media_detail.setPlainText(json.dumps(info.raw, ensure_ascii=False, indent=2))
            return
        if not plan.passthrough and settings.acceleration != 'cpu' and plan.video_codec in ('hevc', 'av1'):
            policy = ('无损模式不分帧' if settings.mode == 'quality' and settings.quality == 0 else
                      {'forced': '强制多引擎分帧（优先吞吐量，有画质代价）', 'auto': '驱动自动', 'disabled': '禁用分帧'}[settings.nvenc_split])
            lines.append('NVIDIA 编码引擎：' + policy)
        if plan.passthrough:
            lines.append(f"原片已达标 · 原样复制 {info.size:,} 字节")
        elif plan.audio_policy == "lossless" and plan.target_bytes:
            lines.append("先测量无损音频，再计算可用视频码率。")
        elif plan.target_bytes:
            lines += [f"目标上限：{plan.target_bytes:,} 字节", f"预算视频码率：{plan.video_bitrate / 1000:,.1f} kb/s"]
            if info.duration >= engine.MIN_SECONDS and not settings.resume_segments and settings.acceleration not in ("cpu", "parallel"):
                lines.append("使用单个硬件编码器且有可用索引时，先试编三个短窗口以确定首轮码率。")
        else:
            lines += [f"恒定质量：{settings.quality}（0 = 无损）"]
        if not plan.passthrough and settings.resume_segments:
            lines.append(f"断点续作：按关键帧分段，目标段长 {settings.parallel_chunk_seconds:g} 秒；重启后核对原片与已完成段，再继续编码。")
        for action in plan.audio_actions:
            lines.append(f"音轨 {action['index']}：{action['codec']}" + (f" / {action['bitrate'] / 1000:g} kb/s" if action.get("bitrate") else "") + "\n  " + action["reason"])
        lines += ["", "规则与变化：", *["• " + text for text in plan.notes]]
        if plan.errors:
            lines += ["", "当前方案不能执行：", *["✕ " + text for text in plan.errors]]
        self.preview.setPlainText("\n".join(lines))
        self.media_detail.setPlainText(json.dumps(info.raw, ensure_ascii=False, indent=2))

    def _check_updates(self, automatic):
        from .updates import check_for_updates
        check_for_updates(self, automatic=automatic)

    def _quality_preview(self):
        row = self.table.currentRow()
        info = self.infos.get(self.paths[row]) if 0 <= row < len(self.paths) else None
        if not info or self.busy:
            QMessageBox.information(self, "画质试编", "请先选择已分析的视频，并等待当前手动任务完成。")
            return
        settings = self._current_settings()
        plan = build_plan(info, settings)
        if plan.passthrough:
            QMessageBox.information(self, "画质试编", "原片低于上限，将原样复制。可在高级设置中选择仍然编码后再试编。")
            return
        if settings.acceleration in ("mixed", "parallel"):
            QMessageBox.information(self, "画质试编", "预览一次只使用一台设备，请选择要对比的显卡或 CPU。")
            return
        device = self.device_select.currentData() if settings.acceleration == "gpu" else None
        if settings.acceleration == "gpu" and not device:
            QMessageBox.information(self, "画质试编", "请先选择通过检测的显卡。")
            return
        from .quality_preview import show
        self.preview_active = True
        try:
            show(self, plan, device)
        finally:
            self.preview_active = False

    def _advanced(self):
        effective = self._current_settings()
        settings = replace(self.settings, mode=effective.mode, speed_enabled=effective.speed_enabled,
                           speed_factor=effective.speed_factor)
        dialog = AdvancedDialog(settings, self)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            self.settings = dialog.value()
            self._changed()

    def _choose_output(self):
        path = QFileDialog.getExistingDirectory(self, "选择输出文件夹", self.output.text())
        if path:
            self.output.setText(path)
            self.preferences.setValue("output_dir", path)

    def _open_output(self):
        path = Path(self.output.text()).expanduser()
        if path.is_dir():
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(path)))

    def _open_logs(self):
        from .journal import log_directory
        path = log_directory()
        path.mkdir(parents=True, exist_ok=True)
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(path)))

    def _start(self):
        if self.busy:
            return
        if not self.paths:
            QMessageBox.information(self, "添加视频", "请先添加至少一个视频。")
            return
        if self.analysis_pending or self.analysis_active:
            QMessageBox.information(self, "分析进行中", "请等待所有文件的精确分析完成。")
            return
        if any(p not in self.infos for p in self.paths):
            QMessageBox.warning(self, "无法分析的文件", "请移除分析失败的文件，或重新添加后分析。")
            return
        if not self.output.text().strip():
            QMessageBox.warning(self, "输出位置", "输出文件夹不能为空。")
            return
        settings = self._current_settings()
        splitting = settings.mode.startswith('split_')
        compression = settings.mode in ("size", "quality")
        folder, jobs, reserved = Path(self.output.text()).expanduser(), [], set()
        for path in self.paths:
            plan = build_plan(self.infos[path], copy.deepcopy(settings))
            if plan.errors:
                QMessageBox.warning(self, "方案无法执行", Path(path).name + "\n\n" + "\n".join(plan.errors))
                return
            try:
                candidate = output_candidate(path, folder, self.output_name.text(), plan.output_suffix)
            except ValueError as error:
                QMessageBox.warning(self, "文件名无效", str(error))
                return
            name, index = candidate.stem, 2
            base = str(candidate.resolve())
            previous = self.resume_destinations.get(path, {})
            if settings.resume_segments and previous.get("base") == base:
                saved = Path(previous["path"])
                if saved.parent == candidate.resolve().parent and saved.suffix == plan.output_suffix:
                    candidate = saved
            from .splitter import destination_folder
            from .checkpoint import has_pending_publication
            recover_delivery = (settings.resume_segments and previous.get("path") == str(candidate.resolve())
                                and has_pending_publication(candidate) and str(candidate.resolve()) not in reserved)
            if not recover_delivery:
                while candidate.exists() or candidate.with_name(candidate.name + ".report.json").exists() or (splitting and destination_folder(candidate).exists()) or str(candidate.resolve()) in reserved:
                    candidate = folder / (name + f"_{index}" + plan.output_suffix)
                    index += 1
            reserved.add(str(candidate.resolve()))
            if settings.resume_segments:
                self.resume_destinations[path] = dict(previous if previous.get("path") == str(candidate.resolve()) else {},
                                                     base=base, path=str(candidate.resolve()))
            jobs.append((plan, str(candidate)))
        devices = []
        compression = compression and any(not plan.passthrough for plan, _ in jobs)
        if compression and settings.acceleration != "cpu" and not self.capabilities:
            QMessageBox.information(self, "硬件检测进行中", "请等待硬件能力实测完成。")
            return
        if compression and settings.acceleration == "gpu":
            chosen = self.device_select.currentData()
            if not chosen:
                QMessageBox.warning(self, "没有可用设备", "未发现通过实测的硬件编码设备。")
                return
            devices = [chosen]
        elif compression and settings.acceleration == "mixed":
            devices = [d for d in self.capabilities.get("devices", []) if d.get("usable") and
                       ((d['kind'] != 'cpu') if not settings.selected_devices else f"{d['kind']}:{d['index']}" in settings.selected_devices)]
            if not devices:
                QMessageBox.warning(self, "未选择参与设备", "请在高级设置中勾选至少一台参与设备。")
                return
        assigned_devices = {}
        if settings.resume_segments and settings.acceleration == "mixed":
            for index, (plan, _) in enumerate(jobs):
                if plan.passthrough:
                    continue
                entry = self.resume_destinations[plan.info.path]
                compatible = [d for d in devices if (engine.SOFTWARE.get(plan.video_codec) if d["kind"] == "cpu"
                              else f"{plan.video_codec}_{d['kind']}") in d.get("encoders", [])]
                ids = [[d["kind"], d["index"], d["name"]] for d in compatible]
                if not ids or ("device" in entry and entry["device"] not in ids):
                    QMessageBox.warning(self, "无法恢复设备", f"{Path(plan.info.path).name} 缺少兼容的原设备。请检查设备选择，或更改输出名称开始新任务。")
                    return
                assigned_devices[plan.info.path] = entry.setdefault("device", ids[index % len(ids)])
        self.preferences.setValue("output_dir", str(folder))
        self._queue_touched = True
        for path in self.paths:
            self.results.pop(path, None)
        self._save_queue()
        self._set_busy(True)
        workers = 1 if splitting or (compression and settings.acceleration == "parallel") else settings.workers
        worker = EncodeWorker(jobs, devices, workers, self)
        worker.assigned_devices = assigned_devices
        worker.update.connect(self._job_progress)
        worker.metrics.connect(self._job_metrics)
        worker.result.connect(self._job_done)
        worker.error.connect(self._job_error)
        worker.finished.connect(self._batch_done)
        self.encoding_worker = worker
        self._track(worker)
        waiting = "等待拆分" if splitting else "等待编码"
        if settings.retiming:
            waiting = "等待变速"
        elif settings.mode == "orient":
            waiting = "等待处理方向"
        for path in self.paths:
            self.job_metrics.pop(path, None)
            self._table_update(path, 0, waiting)
            row = self.paths.index(path)
            self.table.item(row, 4).setText("—")
            self.table.item(row, 5).setText("等待")
        worker.start()

    def _set_busy(self, value):
        self.busy = value
        self.merge_button.setEnabled(not value)
        self.merge_action.setEnabled(not value)
        if value:
            self.control_timer.start()
        else:
            self.control_timer.stop()
        self.watch_panel.manual()
        for widget in (self.add_button, self.remove_button, self.start_button, self.advanced_button, self.mode,
                       self.device_mode, self.workers, self.output, self.output_name, self.restore_button):
            widget.setEnabled(not value)
        self.cancel_button.setEnabled(value)
        self.pause_button.setEnabled(value)
        if not value:
            self.pause_button.setText("暂停")
            self.finish_button.setEnabled(False)
        self._changed()

    def _refresh_controls(self):
        worker = self.encoding_worker if self.busy else None
        control = None
        row = self.table.currentRow()
        if worker and 0 <= row < len(self.paths):
            control = worker.controls.get(self.paths[row])
        self.finish_button.setEnabled(bool(control and control.candidate and not control.finish.is_set()
                                          and not worker.cancel.is_set()))

    def _pause(self):
        worker = self.encoding_worker if self.busy else self.analysis_worker
        if worker and worker.isRunning():
            paused = not worker.cancel.paused
            worker.cancel.pause(paused)
            if paused:
                self.paused_rows = {}
                for row in range(self.table.rowCount()):
                    state = self.table.item(row, 2).text()
                    if state in ("编码中", "拆分中", "变速中", "变换中", "拟合判断", "校验／保存", "准备中", "分析中"):
                        self.paused_rows[row] = (state, self.table.item(row, 5).text())
                        self.table.item(row, 2).setText("已暂停")
                        self.table.item(row, 5).setText("已暂停")
            else:
                self._restore_paused_rows()
            self.pause_button.setText("继续" if paused else "暂停")
            self.status.setText("已暂停，保留当前进度；继续后从此处处理。" if paused else "正在继续处理…")
            self.log.appendPlainText("暂停任务" if paused else "继续任务")

    def _restore_paused_rows(self):
        for row, (state, eta) in self.paused_rows.items():
            if row < self.table.rowCount() and self.table.item(row, 2).text() == "已暂停":
                self.table.item(row, 2).setText(state)
                self.table.item(row, 5).setText(eta)
        self.paused_rows.clear()

    def _finish_candidate(self):
        row = self.table.currentRow()
        if not self.busy or not 0 <= row < len(self.paths):
            return
        control = self.encoding_worker.controls.get(self.paths[row])
        if control and control.candidate:
            control.finish.set()
            # Early delivery must also work when the batch was manually paused.
            self.encoding_worker.cancel.pause(False)
            self._restore_paused_rows()
            self.pause_button.setText("暂停")
            self.finish_button.setEnabled(False)
            self.log.appendPlainText(Path(self.paths[row]).name + "：请求停止后续拟合并校验已有候选。")

    def _snapshot(self, pending):
        device = self.device_select.currentData()
        selection = [device["kind"], device["index"], device["name"]] if device else self.restore_device
        return {"version": 3, "paths": pending, "settings": asdict(self._current_settings()),
                    "orientation_draft": {"rotation": self.orientation_rotation.currentData(),
                                          "mirror": self.orientation_mirror.currentData(), "method": self.orientation_method.currentData(),
                                          "device": self.orientation_device.currentData()},
                    "speed_draft": {"factor": self.speed_factor.text(), "checked": self.speed_check.isChecked(),
                                    "max_fps": self.settings.speed_max_fps, "change_pitch": self.settings.speed_change_pitch,
                                    "audio_engine": self.settings.speed_audio_engine},
                    "compression_draft": {"resume_segments": self.resume_check.isChecked(),
                                          "decode_mode": self.settings.decode_mode,
                                          "process_audio": self.audio_check.isChecked(), "frame_rate": self.settings.frame_rate,
                                          "device": self.device_mode.currentData()},
                    "destinations": {p: self.resume_destinations[p] for p in pending if p in self.resume_destinations},
                    "selected_device": selection, "target_unit": self.units.currentData(), "split_unit": self.split_time_units.currentData(),
                    "output": self.output.text(), "output_name": self.output_name.text()}

    def _save_queue(self):
        if not self._queue_touched:
            return
        self.backup_timer.stop()
        pending = [p for p in self.paths if p not in self.results]
        saved = json.dumps(self._snapshot(pending), ensure_ascii=False) if pending else ""
        if self.preferences.value("queue_backup", "") != saved:
            self.preferences.setValue("queue_backup", saved)
            self.preferences.sync()

    def save_for_update(self):
        self._save_queue()
        self.preferences.setValue("desktop_profile_v1", json.dumps(self._snapshot([]), ensure_ascii=False))
        self.preferences.sync()
        if self.preferences.status() != self.preferences.Status.NoError:
            raise OSError("无法保存偏好或队列，已停止升级。")

    def _restore_queue(self, checked=False, *, profile=None):
        try:
            snapshot = json.loads(profile or self.saved_queue)
            valid = {f.name for f in fields(Settings)}
            self.settings = Settings(**{k: v for k, v in snapshot["settings"].items() if k in valid})
            orientation = snapshot.get("orientation_draft", {})
            for key, widget in (("rotation", self.orientation_rotation), ("mirror", self.orientation_mirror),
                                ("method", self.orientation_method)):
                value = orientation.get(key, getattr(self.settings, "orientation_" + key))
                widget.setCurrentIndex(max(0, widget.findData(value)))
            self.orientation_device.setCurrentIndex(max(0, self.orientation_device.findData(orientation.get("device", "auto"))))
            draft = snapshot.get("speed_draft", {})
            self.settings.speed_max_fps = draft.get("max_fps", self.settings.speed_max_fps)
            self.settings.speed_change_pitch = draft.get("change_pitch", self.settings.speed_change_pitch)
            self.settings.speed_audio_engine = draft.get("audio_engine", self.settings.speed_audio_engine)
            self.speed_factor.setText(draft.get("factor", str(self.settings.speed_factor)))
            self.speed_check.setChecked(draft.get("checked", self.settings.speed_enabled))
            compression_draft = snapshot.get("compression_draft", {})
            self.settings.frame_rate = compression_draft.get("frame_rate", self.settings.frame_rate)
            self.settings.decode_mode = compression_draft.get("decode_mode", self.settings.decode_mode)
            self.resume_destinations = snapshot.get("destinations", {})
            self.restore_device = snapshot.get("selected_device")
            self._select_restored_device()
            for widget, value in ((self.mode, self.settings.mode),
                                  (self.device_mode, compression_draft.get("device", self.settings.acceleration))):
                widget.setCurrentIndex(max(0, widget.findData(value)))
            self.units.setCurrentIndex(max(0, self.units.findData(snapshot.get("target_unit", 1024**2))))
            self.target.setValue(self.settings.target_bytes / self.units.currentData())
            self.audio_check.setChecked(compression_draft.get("process_audio", self.settings.process_audio))
            self.resume_check.setChecked(compression_draft.get("resume_segments", self.settings.resume_segments))
            self.budget.setValue(self.settings.resource_percent)
            self.workers.setValue(self.settings.workers)
            self.split_time_units.setCurrentIndex(max(0, self.split_time_units.findData(snapshot.get("split_unit", 1))))
            self.split_time.setValue(self.settings.split_seconds / self.split_time_units.currentData())
            self.output.setText(snapshot["output"])
            self.output_name.setText(snapshot["output_name"])
            if profile:
                return
            missing = [p for p in snapshot["paths"] if not Path(p).is_file()]
            self.add_files(snapshot["paths"])
            self.restore_button.hide()
            self.log.appendPlainText("已恢复未完成队列，正在重新分析原片。" + ("点击开始压缩即可核验并接着处理已保存的分段。" if self.settings.resume_segments else "点击开始即可重新执行任务。"))
            if missing:
                self.log.appendPlainText("以下源文件不存在，已跳过：" + "；".join(missing))
        except (ValueError, TypeError, KeyError, OSError) as exc:
            self.log.appendPlainText("无法恢复队列：" + str(exc))

    def _table_update(self, path, value=None, state=None):
        if path not in self.paths:
            return
        row = self.paths.index(path)
        if state:
            self.table.item(row, 2).setText(state)
        if value is not None:
            self.table.item(row, 3).setText(f"{value:.0%}")

    def _job_progress(self, path, value, message):
        state = "校验／保存" if .92 <= value < 1 else "拟合判断" if "实测" in message else "准备中" if value == 0 else "编码中"
        if '拆分' in message and 0 < value < .92:
            state = '拆分中'
        elif '变速' in message and 0 < value < .92:
            state = '变速中'
        elif self.mode.currentData() == "orient" and 0 < value < .92:
            state = '变换中'
        self._table_update(path, value, state)
        self.status.setText(Path(path).name + " · " + message)
        if path in self.paths and .9 <= value < 1:
            self.table.item(self.paths.index(path), 5).setText("校验中" if value >= .92 else "判断中")
        if value >= .92:
            self.metrics_label.setText("编码已结束，正在校验／保存；这一阶段暂不估算剩余时间。")
        if value == 0 or value >= .9:
            self.log.appendPlainText(Path(path).name + "：" + message)
        if self.busy and self.encoding_worker.cancel.paused:
            self._table_update(path, None, "已暂停")

    def _job_metrics(self, path, data):
        if path not in self.paths:
            return
        self.job_metrics[path] = data
        row = self.paths.index(path)
        unit = data.get("unit", "帧")
        self.table.item(row, 4).setText(f"{data['frame']:,}" + (" 包" if unit == "包" else ""))
        self.table.item(row, 4).setToolTip(data["phase"] + "；帧数在每轮／遍次开始时重新计数。")
        self.table.item(row, 5).setText(format_eta(data["eta_seconds"]))
        if self.busy and self.encoding_worker.cancel.paused:
            self.table.item(row, 5).setText("已暂停")
        self.metrics_label.setText(f"{Path(path).name} · {data['phase']} · 已处理 {data['frame']:,} {unit} · {data['fps']:.1f} {unit}/秒 · 本阶段预计剩余 {format_eta(data['eta_seconds'])}")

    def _job_done(self, path, result):
        self.results[path] = result
        self.resume_destinations.pop(path, None)
        self._table_update(path, 1, "完成 · 属性有变化" if result.get("warnings") else "完成 · 已校验")
        if result.get("validation_mode") == "copy":
            self._table_update(path, 1, "已达标 · 原样复制")
        if result.get("validation_mode") == "fast" and not result.get("warnings"):
            self._table_update(path, 1, "完成 · 省时校验")
        if result.get('validation_mode') == 'split_copy':
            self._table_update(path, 1, '完成 · 原码流拆分')
            self.table.item(self.paths.index(path), 4).setText(f'{len(result["parts"])} 段')
        elif result.get('validation_mode') == 'retime' and not result.get("warnings"):
            self._table_update(path, 1, '完成 · 变速已校验')
        elif result.get('validation_mode') == 'orient':
            self._table_update(path, 1, '完成 · 方向已校验')
        row = self.paths.index(path)
        if result.get("validation_mode") in {"fast", "retime", "orient"} and result.get("packets_verified") is not None:
            self.table.item(row, 4).setText(f"{result['packets_verified']:,} 包")
            self.table.item(row, 4).setToolTip("已校验的主视频数据包数量；不是全片已解码帧数。")
        elif result.get("frames_verified") is not None:
            self.table.item(row, 4).setText(f"{result['frames_verified']:,}")
            self.table.item(row, 4).setToolTip("通过时间轴校验的主视频解码帧数。")
        self.table.item(self.paths.index(path), 5).setText("完成")
        self.log.appendPlainText(f"✓ {Path(path).name} → {result['path']}\n  {result['size']:,} 字节；报告：{result['report_path']}")
        if result.get('validation_mode') == 'split_copy':
            self.log.appendPlainText(f'原码流拆分完成，共 {len(result["parts"])} 段；每段大小／时长符合所选上限，全部音轨、字幕、附件及数据包时间轴校验通过。')
        if result.get("log_path"):
            self.log.appendPlainText("任务日志：" + result["log_path"])
        if result.get("validation_mode") == "fast":
            self.log.appendPlainText("已完成省时校验：完整数据包时间轴与保留轨道哈希＋解码抽检；未逐帧验证全片解码或无损像素。")
        if result.get("warnings"):
            self.log.appendPlainText("高级设置关闭严格保护后发生的属性变化：" + "；".join(result["warnings"]))
        self._save_queue()

    def _job_error(self, path, error):
        self._table_update(path, None, "取消" if self.encoding_worker.cancel.is_set() else "失败")
        if path in self.paths:
            self.table.item(self.paths.index(path), 5).setText("已停止")
        self.log.appendPlainText(f"✕ {Path(path).name}：{error}")

    def _batch_done(self):
        self._set_busy(False)
        self.status.setText("本轮任务结束。只有标为完成的任务已保存成品；取消／失败原因见任务日志。")
        self.metrics_label.setText("本轮已结束。成品与报告保存在输出目录；任务日志在固定目录，可从“打开目录”查看。")
        self._save_queue()

    def _cancel(self):
        if self.encoding_worker and self.encoding_worker.isRunning():
            self.encoding_worker.cancel.set()
        if self.analysis_worker and self.analysis_worker.isRunning():
            self.analysis_worker.cancel.set()
            self.analysis_pending.clear()
        self.cancel_button.setEnabled(False)
        self.status.setText("正在停止进程，保留已完成的断点分段…" if self._current_settings().resume_segments else "正在停止进程并清理本次临时文件…")

    def dragEnterEvent(self, event):
        if event.mimeData().hasUrls() and not self.busy:
            event.acceptProposedAction()

    def dropEvent(self, event):
        self.add_files([url.toLocalFile() for url in event.mimeData().urls() if url.isLocalFile()])

    def closeEvent(self, event):
        if self.merge_active or getattr(self, "component_active", False):
            event.ignore()
            return
        self._save_queue()
        self.preferences.setValue("desktop_profile_v1", json.dumps(self._snapshot([]), ensure_ascii=False))
        watch_running = self.watch_panel.shutdown()
        running = [worker for worker in self.background if worker.isRunning()]
        if running or watch_running:
            for worker in running:
                worker.cancel.set()
            self.analysis_pending.clear()
            self.status.setText("正在退出，等待分析／编码进程安全停止…")
            event.ignore()
            QTimer.singleShot(300, self.close)
        else:
            event.accept()
