"""Short, real encodes and frame-aligned comparisons. No changes to the export plan."""
from __future__ import annotations

import json
import math
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
import time

from . import engine as e
from .pipeline import select_pipeline


def _scores(path, field):
    values = []
    with path.open(encoding="utf8") as f:
        for line in f:
            fields = dict(token.split(":", 1) for token in line.split() if ":" in token)
            values.append(float(fields[field]))
    return values


def _source(plan, start, duration):
    return ["-ss", str(start), "-t", str(duration), "-noautorotate", "-i", plan.info.path]


def sample(plan, device, start, directory, cancel, status):
    if plan.errors:
        raise ValueError("\n".join(plan.errors))
    if plan.dynamic_hdr:
        raise ValueError("逐帧动态 HDR 需要整片回填核对，暂不提供短片评分。")
    if plan.settings.mode not in ("size", "quality") or plan.settings.retiming or plan.settings.frame_rate:
        raise ValueError("逐帧预览需要选择压缩模式并保留源时间轴。")
    if plan.passthrough:
        raise ValueError("原片低于上限，将原样复制。要试编，请在高级设置选择仍然编码。")
    if plan.audio_policy == "lossless" and plan.target_bytes:
        raise ValueError("无损音频的实际大小需要完整测量。请先用原声模式预览，或选择不限制大小。")
    start = max(0., min(float(start), max(0., plan.info.duration - 1.)))
    duration = min(3., plan.info.duration - start)
    v = plan.info.video
    hdr = (v.get("color_transfer") in ("smpte2084", "arib-std-b67") or bool(e._hdr_params(plan.info)))
    percent = plan.settings.resource_percent
    encoder, pix, chosen = e.choose_encoder(plan, device)
    chosen = select_pipeline(plan, encoder, chosen)
    status("正在试编视频片段…")
    e.preflight_pipeline(plan, encoder, pix, chosen, cancel, lambda *_: None, str(directory))
    cmd = e.build_command(plan, None, encoder, pix, chosen, plan.video_bitrate, preflight=True)[:-5]
    cmd.remove("-copyts")
    cmd.remove("-start_at_zero")
    cmd[cmd.index("-i"):cmd.index("-i")] = ["-ss", str(start), "-t", str(duration)]
    cmd += ["sample.mkv"]
    started = time.monotonic()
    e._run_encode(cmd, duration, lambda *_: None, cancel, percent, str(directory), "试编")
    elapsed = time.monotonic() - started
    status("正在逐帧计算画质指标…")
    prefix = [e._tool("ffmpeg"), "-hide_banner", "-nostdin", "-v", "error", "-xerror"]
    inputs = _source(plan, start, duration) + ["-noautorotate", "-i", "sample.mkv"]
    filters = "\n".join(e._lines(prefix + ["-filters"], cancel, percent, str(directory)))
    use_vmaf = (not hdr and " libvmaf " in filters and v["width"] >= 128 and v["height"] >= 96
                and v["pix_fmt"] in ("yuv420p", "yuv420p10le"))
    source = str(v["index"])
    width, height = e.output_dimensions(plan)
    resize = f"scale={width}:{height}:flags=lanczos," if (width, height) != (v["width"], v["height"]) else ""
    fmt = v["pix_fmt"] if plan.settings.pixel_format == "source" else plan.settings.pixel_format
    def compare(vmaf):
        n = 3 if vmaf else 2
        graph = []
        for inp, tag, scale in [(f"0:{source}", "s", resize), ("1:v:0", "d", "")]:
            refs = "".join(f"[{tag}{i}]" for i in range(n))
            graph.append(f"[{inp}]{scale}format={fmt},settb=1/1000,setpts=N,split={n}{refs}")
        graph += ["[d0][s0]ssim=shortest=1:stats_file=ssim.txt,nullsink",
                  "[d1][s1]psnr=shortest=1:stats_file=psnr.txt[out]"]
        if vmaf:
            graph.append("[d2][s2]libvmaf=shortest=1:log_fmt=json:log_path=vmaf.json,nullsink")
        list(e._lines(prefix + inputs + ["-filter_complex", ";".join(graph), "-map", "[out]",
                     "-fps_mode", "passthrough", "-f", "null", "-"], cancel, percent, str(directory)))
    try:
        compare(use_vmaf)
    except e.Cancelled:
        raise
    except RuntimeError:
        if not use_vmaf:
            raise
        use_vmaf = False
        compare(False)
    ssim = _scores(directory / "ssim.txt", "All")
    psnr = _scores(directory / "psnr.txt", "psnr_avg")
    if not ssim or len(psnr) != len(ssim):
        raise ValueError("参考帧与试编结果不足以计算指标。")
    score = f"SSIM {sum(ssim)/len(ssim):.5f}   ·   逐帧 PSNR 均值 {sum(psnr)/len(psnr):.2f} dB"
    if use_vmaf:
        value = json.loads((directory / "vmaf.json").read_text(encoding="utf8"))["pooled_metrics"]["vmaf"]["mean"]
        score += f"   ·   VMAF {value:.2f}"
    if hdr:
        score += "   ·   HDR 信号域数值，预览未做 HDR 显示校准"
    return dict(frames=len(ssim), scores=score, encoder=encoder, hdr=hdr, start=start, duration=duration,
                elapsed=elapsed, width=width, height=height, inputs=inputs, source=source, resize=resize)


def frame_pair(plan, result, frame, directory, cancel):
    if not 0 <= frame < result["frames"]:
        raise ValueError("所选帧超出预览范围。")
    graph = []
    output = []
    for inp, tag, resize in [(f"0:{result['source']}", "left", result["resize"]), ("1:v:0", "right", "")]:
        graph.append(f"[{inp}]select=eq(n\\,{frame}),{resize}format=rgb24[{tag}]")
        output.extend(["-map", f"[{tag}]", "-frames:v", "1", tag + ".png"])
        (directory / (tag + ".png")).unlink(missing_ok=True)
    cmd = [e._tool("ffmpeg"), "-v", "error", "-nostdin", "-y", *result["inputs"],
           "-filter_complex", ";".join(graph), *output]
    list(e._lines(cmd, cancel, plan.settings.resource_percent, str(directory)))
    extra = ""
    tool = shutil.which("ssimulacra2")
    if tool and not result["hdr"]:
        try:
            values = list(e._lines([tool, "left.png", "right.png"], cancel, plan.settings.resource_percent,
                                   str(directory), timeout_seconds=30))
            number = float(values[-1])
            if math.isfinite(number):
                extra = f"   ·   此帧 SSIMULACRA2 {number:.2f}"
        except (RuntimeError, ValueError, TimeoutError, IndexError):
            e._check_cancel(cancel)
    return [(directory / (name + ".png")).read_bytes() for name in ("left", "right")], extra


def show(parent, plan, device):
    from PySide6.QtCore import Qt, QTimer
    from PySide6.QtGui import QPixmap, QPainter, QColor
    from PySide6.QtWidgets import (QDialog, QDoubleSpinBox, QHBoxLayout, QLabel, QPushButton,
                                   QScrollArea, QSlider, QVBoxLayout, QWidget)
    from .ui import Worker

    class Wipe(QWidget):
        pictures = ()
        split = .5

        def paintEvent(self, event):
            if not self.pictures:
                return
            p = QPainter(self)
            p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
            p.drawPixmap(self.rect(), self.pictures[1])
            x = round(self.width() * self.split)
            p.setClipRect(0, 0, x, self.height())
            p.drawPixmap(self.rect(), self.pictures[0])
            p.setClipping(False)
            p.setPen(QColor("#4de0c0"))
            p.drawLine(x, 0, x, self.height())
            p.end()

        def mouseMoveEvent(self, event):
            if event.buttons() & Qt.MouseButton.LeftButton:
                self.split = min(1., max(0., event.position().x() / self.width()))
                self.update()

        mousePressEvent = mouseMoveEvent

    class Dialog(QDialog):
        worker = None
        closing = False
        result_data = None

        def reject(self):
            if self.worker is not None:
                self.closing = True
                self.worker.cancel.set()
                status.setText("正在停止试编并回收临时文件…")
            else:
                super().reject()

        def work(self, function, receive):
            if self.worker is not None or self.closing:
                return
            run.setEnabled(False)
            frames.setEnabled(False)
            self.worker = Worker(function, self)
            self.worker.status.connect(status.setText)
            self.worker.error.connect(lambda text: status.setText(text[-450:]))
            self.worker.result.connect(receive)
            self.worker.finished.connect(self.ready)
            self.worker.start()

        def ready(self):
            self.worker.deleteLater()
            self.worker = None
            if self.closing:
                self.reject()
                return
            run.setEnabled(True)
            frames.setEnabled(self.result_data is not None)
            if getattr(self, "show_first", False):
                self.show_first = False
                QTimer.singleShot(0, render)

    with TemporaryDirectory(prefix="frameshrink-preview-") as temp:
        directory = Path(temp)
        dlg = Dialog(parent)
        dlg.resize(940, 670)
        dlg.setWindowTitle("画质试编 · 拖动画面分隔线对比")
        layout = QVBoxLayout(dlg)
        header = QHBoxLayout()
        layout.addLayout(header)
        header.addWidget(QLabel("起点（秒）"))
        offset = QDoubleSpinBox()
        offset.setRange(0, max(0., plan.info.duration - 1.))
        offset.setValue(plan.info.duration / 2)
        header.addWidget(offset)
        run = QPushButton("试编 3 秒")
        header.addWidget(run)
        header.addStretch()
        header.addWidget(QLabel("左为参考画面   /   右为试编结果"))
        zoom = QSlider(Qt.Orientation.Horizontal)
        zoom.setRange(10, 300)
        zoom.setValue(min(100, max(10, int(85000 / plan.info.video["width"]))))
        header.addWidget(QLabel("缩放"))
        header.addWidget(zoom)
        view = QScrollArea()
        wipe = Wipe()
        view.setWidget(wipe)
        view.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(view, 1)
        frames = QSlider(Qt.Orientation.Horizontal)
        frames.setEnabled(False)
        layout.addWidget(frames)
        score, status = QLabel(), QLabel("使用当前预设。单设备短片的耗时与画质仅供参考。")
        for line in (score, status):
            line.setWordWrap(True)
            line.setTextFormat(Qt.TextFormat.PlainText)
            layout.addWidget(line)

        def scale():
            if wipe.pictures:
                wipe.resize(wipe.pictures[0].size() * (zoom.value() / 100))
                wipe.update()

        def ready(result):
            dlg.result_data = result
            dlg.show_first = True
            frames.setRange(0, result["frames"] - 1)
            frames.setValue(result["frames"] // 2)
            rate = f"{plan.video_bitrate/1000:,.0f} kb/s" if plan.target_bytes else "恒定质量"
            estimate = result["elapsed"] * plan.info.duration / result["duration"]
            score.setText(f"{result['encoder']}   ·   {result['width']} × {result['height']}   ·   {rate}   ·   "
                          f"试编 {result['elapsed']:.2f} 秒   ·   按此速度约 {estimate/60:.1f} 分钟/轮（含启动开销）\n" + result["scores"])

        def start():
            wipe.pictures = ()
            wipe.update()
            dlg.result_data = None
            score.clear()
            pos = offset.value()
            dlg.work(lambda w: sample(plan, device, pos, directory, w.cancel, w.status.emit), ready)

        def display(data):
            pictures, extra = data
            wipe.pictures = []
            for image in pictures:
                pix = QPixmap()
                pix.loadFromData(image)
                wipe.pictures.append(pix)
            scale()
            status.setText(f"片段第 {frames.value()+1} / {dlg.result_data['frames']} 帧" + extra)

        def render():
            if not dlg.result_data or dlg.worker or dlg.closing:
                return
            status.setText("正在提取对比帧…")
            pos = frames.value()
            dlg.work(lambda w: frame_pair(plan, dlg.result_data, pos, directory, w.cancel), display)

        zoom.valueChanged.connect(scale)
        run.clicked.connect(start)
        frames.setTracking(False)
        frames.valueChanged.connect(lambda *_: render())
        dlg.exec()
        dlg.closing = True
        dlg.deleteLater()
