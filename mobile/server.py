from __future__ import annotations

import argparse
import asyncio
from dataclasses import dataclass, field
import hmac
import ipaddress
import math
import os
from pathlib import Path
import secrets
import shutil
import ssl
import threading
from urllib.parse import quote

from aiohttp import web

from compressor.control import TaskControl
from compressor.engine import capabilities, run_job
from compressor.ffmpeg_setup import private_bin
from compressor.media import probe
from compressor.pipeline import codec_summary
from compressor.planner import Settings, build_plan, positive_ratio
from compressor.progress import format_eta


ASSETS = Path(__file__).with_name("web")
MODES = {"size", "quality", "speed", "orient", "split_size", "split_time", "split_both"}
COOKIE = "frameshrink_session"


@dataclass
class Job:
    name: str
    id: str = field(default_factory=lambda: secrets.token_hex(8))
    control: TaskControl = field(default_factory=TaskControl)
    state: str = "running"
    message: str = "读取媒体信息…"
    progress: float = 0
    metrics: str = ""
    files: tuple[Path, ...] = ()
    lock: threading.Lock = field(default_factory=threading.Lock)

    def update(self, progress, message):
        with self.lock:
            self.progress = float(progress)
            self.message = message

    def telemetry(self, values):
        frame = values.get("frame")
        if frame is not None:
            with self.lock:
                self.metrics = f"{int(frame):,} 帧 · 当前阶段剩余 {format_eta(values.get('eta_seconds'))}"

    def snapshot(self):
        with self.lock:
            return {"id": self.id, "source": self.name, "state": self.state,
                    "progress": self.progress, "message": self.message,
                    "metrics": self.metrics, "paused": self.control.paused,
                    "files": [{"name": path.name, "url": f"/files/{self.id}/{n}"}
                              for n, path in enumerate(self.files)]}


def _process(job, source, output_dir, settings):
    try:
        info = probe(source, progress=lambda msg: job.update(0, msg), cancel=job.control)
        plan = build_plan(info, settings)
        output = output_dir / f"{source.stem[:80]}_{job.id}{plan.output_suffix}"
        result = run_job(plan, str(output), job.update, job.control, telemetry=job.telemetry)
        media = [Path(p["path"]) for p in result["parts"]] if "parts" in result else [Path(result["path"])]
        with job.lock:
            job.files = tuple(media) + (Path(result["report_path"]),)
            job.state = "complete"
            job.message = f"校验通过 · {len(media)} 个成品已保存至电脑。"
            job.progress = 1
            job.metrics = ""
    except Exception as exc:
        with job.lock:
            job.state = "cancelled" if job.control.is_set() else "failed"
            job.message = "已取消。" if job.control.is_set() else str(exc)
            job.metrics = ""


def _settings(body):
    mode = body.get("mode")
    if not isinstance(mode, str) or mode not in MODES:
        raise web.HTTPBadRequest(text="未知的任务模式。")
    settings = Settings(mode=mode)
    acceleration = body.get("acceleration", "auto")
    if acceleration not in ("auto", "cpu"):
        raise web.HTTPBadRequest(text="请选择自动加速或 CPU 软解软编。")
    if acceleration == "cpu":
        settings.acceleration = settings.encoder = settings.decode_mode = "cpu"
    if "audio_policy" in body:
        policy = body["audio_policy"]
        if mode != "size" or policy not in ("copy", "auto", "emergency", "proportional", "lossless"):
            raise web.HTTPBadRequest(text="请选择有效的指定大小音频策略。")
        settings.audio_policy = policy
    if mode == "orient":
        rotation = body.get("orientation_rotation", settings.orientation_rotation)
        mirror = body.get("orientation_mirror", settings.orientation_mirror)
        method = body.get("orientation_method", settings.orientation_method)
        if type(rotation) is not int or rotation not in (0, 90, 180, 270):
            raise web.HTTPBadRequest(text="请选择 0°、90°、180° 或 270°。")
        if mirror not in ("none", "horizontal", "vertical") or method not in ("pixels", "metadata"):
            raise web.HTTPBadRequest(text="镜像方向或输出方式无效。")
        if "bytes" in body or "seconds" in body or any(k.startswith("speed_") for k in body):
            raise web.HTTPBadRequest(text="请分别执行旋转与镜像、压缩、拆分或变速。")
        settings.orientation_rotation = rotation
        settings.orientation_mirror = mirror
        settings.orientation_method = method
    elif any(k.startswith("orientation_") for k in body):
        raise web.HTTPBadRequest(text="请选择独立的旋转与镜像模式。")
    if mode in {"size", "split_size", "split_both"}:
        cap = body.get("bytes")
        if type(cap) is not int or not 0 < cap <= 2**53 - 1:
            raise web.HTTPBadRequest(text="大小必须是有效的正字节数。")
        settings.target_bytes = cap
    if mode in {"split_time", "split_both"}:
        seconds = body.get("seconds")
        if type(seconds) not in (float, int) or not 0 < seconds <= 2**53 - 1 or not math.isfinite(seconds):
            raise web.HTTPBadRequest(text="时长必须是有效的正秒数。")
        settings.split_seconds = seconds
    if mode == "speed" or "speed_factor" in body:
        if mode not in {"speed", "size", "quality"}:
            raise web.HTTPBadRequest(text="拆分和变速需要分别执行。")
        try:
            factor = positive_ratio(body.get("speed_factor"), "倍速")
            cap = body.get("speed_max_fps", "")
            if cap != "":
                cap = str(positive_ratio(cap, "帧率上限"))
        except ValueError as exc:
            raise web.HTTPBadRequest(text=str(exc)) from exc
        pitch = body.get("speed_change_pitch", False)
        if type(pitch) is not bool:
            raise web.HTTPBadRequest(text="音高选项必须为布尔值。")
        settings.speed_enabled = mode != "speed"
        settings.speed_factor = str(factor)
        settings.speed_max_fps = cap
        settings.speed_change_pitch = pitch
    elif "speed_max_fps" in body or "speed_change_pitch" in body:
        raise web.HTTPBadRequest(text="请先设置变速倍数。")
    return settings


async def _object(request):
    try:
        body = await request.json()
    except (ValueError, TypeError, UnicodeError):
        raise web.HTTPBadRequest(text="请求格式有误。")
    if not isinstance(body, dict):
        raise web.HTTPBadRequest(text="请求格式有误。")
    return body


def app_for(sources, output_dir, pair_code, *, secure=False):
    """Only files explicitly selected by the host are given opaque identifiers."""
    media = {str(n): Path(path).resolve(strict=True) for n, path in enumerate(sources)}
    if not media or not all(path.is_file() for path in media.values()):
        raise ValueError("请至少选择一个视频文件。")
    output_dir = Path(output_dir).resolve()
    output_dir.mkdir(parents=True, exist_ok=True)
    session = secrets.token_urlsafe(32)
    current = None
    task = None
    preview_lock = asyncio.Lock()
    preview_key, preview_info = None, None

    @web.middleware
    async def guard(request, handler):
        if request.method == "POST" and request.headers.get("X-FrameShrink") != "1":
            raise web.HTTPForbidden(text="请从本机提供的控制页发起操作。")
        if request.path.startswith(("/api/", "/files/")) and request.path != "/api/pair":
            if not hmac.compare_digest(request.cookies.get(COOKIE, "").encode(), session.encode()):
                raise web.HTTPUnauthorized(text="请输入电脑显示的连接码。")
        response = await handler(request)
        response.headers.update({
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
            "Referrer-Policy": "no-referrer",
            "Content-Security-Policy": "default-src 'self'; script-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'",
        })
        return response

    async def static(request):
        asset = request.path.lstrip("/") or "index.html"
        return web.FileResponse(ASSETS / asset)

    async def pair(request):
        code = (await _object(request)).get("code")
        if not isinstance(code, str) or not hmac.compare_digest(code.strip().encode(), pair_code.encode()):
            raise web.HTTPForbidden(text="连接码不正确。")
        response = web.json_response({"ok": True})
        response.set_cookie(COOKIE, session, httponly=True, samesite="Strict", secure=secure)
        return response

    async def state(request):
        return web.json_response({"sources": [{"id": key, "name": path.name} for key, path in media.items()],
                                  "job": current.snapshot() if current else None})

    async def preview(request):
        nonlocal preview_key, preview_info
        body = await _object(request)
        source = media.get(body.get("source")) if isinstance(body.get("source"), str) else None
        if source is None:
            raise web.HTTPBadRequest(text="请选择电脑共享的视频。")
        settings = _settings(body)
        try:
            async with preview_lock:
                stat = await asyncio.to_thread(source.stat)
                key = (source, stat.st_size, stat.st_mtime_ns)
                if key != preview_key:
                    # Only inspect headers here. The export does its own full
                    # packet scan and does not depend on preview success.
                    preview_info = await asyncio.to_thread(probe, source, exact=False)
                    preview_key = key
                plan = build_plan(preview_info, settings)
                inventory = await asyncio.to_thread(capabilities)
                return web.json_response({"lines": codec_summary(plan, inventory)})
        except (OSError, RuntimeError, ValueError):
            raise web.HTTPBadRequest(text="暂时无法读取编解码信息。")

    async def start(request):
        nonlocal current, task
        body = await _object(request)
        source = media.get(body.get("source")) if isinstance(body.get("source"), str) else None
        if source is None:
            raise web.HTTPBadRequest(text="请选择电脑共享的视频。")
        settings = _settings(body)
        if task and not task.done():
            raise web.HTTPConflict(text="请先完成或取消当前任务。")
        current = Job(source.name)
        task = asyncio.create_task(asyncio.to_thread(_process, current, source, output_dir, settings))
        return web.json_response(current.snapshot(), status=202)

    async def control(request):
        body = await _object(request)
        if not current or body.get("id") != current.id or current.state != "running":
            raise web.HTTPConflict(text="当前任务已经结束或发生变化。")
        action = body.get("action")
        if action == "cancel":
            current.control.set()
        elif action in ("pause", "resume"):
            current.control.pause(action == "pause")
        else:
            raise web.HTTPBadRequest(text="未知操作。")
        return web.json_response(current.snapshot())

    async def download(request):
        if not current or current.id != request.match_info["job"]:
            raise web.HTTPNotFound()
        index = int(request.match_info["index"])
        with current.lock:
            if current.state != "complete" or index >= len(current.files):
                raise web.HTTPNotFound()
            path = current.files[index]
        if not path.is_file() or not path.resolve().is_relative_to(output_dir):
            raise web.HTTPNotFound()
        return web.FileResponse(path, headers={"Content-Type": "application/octet-stream",
                    "Content-Disposition": f"attachment; filename*=UTF-8''{quote(path.name, safe='')}"})

    async def shutdown(app):
        if task and not task.done():
            current.control.set()
            await task

    app = web.Application(middlewares=[guard], client_max_size=8192)
    for path in ("/", "/app.js", "/app.css"):
        app.router.add_get(path, static)
    app.router.add_post("/api/pair", pair)
    app.router.add_get("/api/state", state)
    app.router.add_post("/api/preview", preview)
    app.router.add_post("/api/jobs", start)
    app.router.add_post("/api/control", control)
    app.router.add_get(r"/files/{job:[0-9a-f]{16}}/{index:[0-9]{1,5}}", download)
    app.on_shutdown.append(shutdown)
    return app


def listener(bind, cert=None, key=None):
    address = ipaddress.ip_address(bind)
    if address.version != 4 or address.is_unspecified or address.is_multicast:
        raise ValueError("请指定本机的具体 IPv4 地址。")
    if bool(cert) != bool(key):
        raise ValueError("HTTPS 需要 --cert 和 --key。")
    if not address.is_loopback and not cert:
        raise ValueError("局域网连接需要 HTTPS，请提供手机信任的服务器证书与私钥。")
    if cert:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        context.load_cert_chain(cert, key)
        return context
    return None


def main():
    parser = argparse.ArgumentParser(description="帧度移动控制台 · 在手机上控制电脑处理指定视频")
    parser.add_argument("files", nargs="+", type=Path, help="明确共享给手机控制台的视频")
    parser.add_argument("--output", required=True, type=Path, help="电脑上的成品目录")
    parser.add_argument("--bind", default="127.0.0.1", help="默认仅限本机；局域网使用具体的 IPv4 地址")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--cert", type=Path, help="HTTPS PEM 证书链")
    parser.add_argument("--key", type=Path, help="HTTPS PEM 私钥")
    args = parser.parse_args()
    try:
        tls = listener(args.bind, args.cert, args.key)
        if not 1 <= args.port <= 65535:
            raise ValueError("端口须在 1–65535 之间。")
        installed = private_bin()
        if installed:
            os.environ["PATH"] = str(installed) + os.pathsep + os.environ.get("PATH", "")
        if not all(shutil.which(tool) for tool in ("ffmpeg", "ffprobe")):
            raise ValueError("请把 FFmpeg 与 FFprobe 加入 PATH。")
        code = secrets.token_hex(10)
        app = app_for(args.files, args.output, code, secure=bool(tls))
    except (ValueError, OSError) as exc:
        parser.error(str(exc))
    url = f"{'https' if tls else 'http'}://{args.bind}:{args.port}/"
    print(f"手机控制台  {url}\n连接码  {code}\n成品目录  {args.output.resolve()}\nCtrl+C 停止共享。", flush=True)
    web.run_app(app, host=args.bind, port=args.port, ssl_context=tls, print=None, access_log=None)
