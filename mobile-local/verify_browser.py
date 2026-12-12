"""Exercise the offline UI, strict cap, cancellation and output using real browser engines."""
import argparse
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from threading import Thread

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[1]

class Static(SimpleHTTPRequestHandler):
    def do_GET(self):
        if not self.server.online:
            self.send_error(503)
            return
        super().do_GET()

    def log_message(self, *args):
        pass

def ff(*args):
    return subprocess.check_output(["ffmpeg", "-v", "error", *map(str, args)])

def audio_hash(path):
    return ff("-i", path, "-map", "0:a", "-c", "copy", "-f", "streamhash", "-hash", "sha256", "-")

def verify(browser, http, source, target):
    http.online = True
    context = browser.new_context(viewport={"width": 390, "height": 844}, accept_downloads=True, locale="zh-CN")
    page = context.new_page()
    page.goto(f"http://127.0.0.1:{http.server_port}/")
    page.wait_for_function("document.querySelector('#offline').textContent === '可离线使用'")
    page.reload()
    page.wait_for_function("!!navigator.serviceWorker.controller")
    # Refuse every origin request; this also exercises WebKit ports where the
    # automation-layer offline switch interrupts navigation before SW dispatch.
    http.online = False
    page.reload()
    assert page.title() == "帧度 · 本地压缩"
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    page.set_input_files("#source", source)
    page.fill("#cap", "0.22")
    page.click("#start")
    page.click("#cancel")
    page.wait_for_function("document.querySelector('#status').textContent === '已取消'")
    page.click("#start")
    page.wait_for_function("!document.querySelector('#start').disabled", timeout=120000)
    message = page.locator("#status").inner_text()
    assert page.locator("#save").is_visible(), message
    with page.expect_download() as download:
        page.click("#save")
    download.value.save_as(target)
    assert target.stat().st_size < int(.22 * 1048576)
    assert audio_hash(source) == audio_hash(target)
    ff("-xerror", "-i", target, "-map", "0", "-f", "null", "-")
    page.fill("#cap", "8")
    page.click("#start")
    with page.expect_download() as original:
        page.click("#save")
    original.value.save_as(target)
    assert target.read_bytes() == source.read_bytes()
    page.fill("#cap", ".001")
    page.click("#start")
    page.wait_for_function("!document.querySelector('#start').disabled", timeout=90000)
    assert page.locator("#save").is_hidden()
    assert "未生成成品" in page.locator("#status").inner_text()
    context.close()
    return message

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--browsers", nargs="+", choices=["chromium", "webkit"], default=["chromium","webkit"])
    args = parser.parse_args()
    directory = ROOT / "dist/mobile-local"
    if not (directory / "sw.js").exists():
        parser.error("Build mobile-local with npm ci and npm run build first")
    with ThreadingHTTPServer(("127.0.0.1", 0), partial(Static, directory=directory)) as http, TemporaryDirectory() as tmp:
        Thread(target=http.serve_forever, daemon=True).start()
        source = Path(tmp) / "input.mp4"
        ff("-f","lavfi","-i","testsrc2=size=320x180:rate=24","-f","lavfi","-i","sine=r=48000","-t","6",
           "-c:v","libx264","-preset","ultrafast","-crf","15","-pix_fmt","yuv420p","-c:a","aac","-b:a","96k",source)
        try:
            with sync_playwright() as pw:
                for engine in args.browsers:
                    browser = getattr(pw, engine).launch()
                    try:
                        message = verify(browser, http, source, Path(tmp) / "saved.mp4")
                        print(f"{engine} offline export: {message}; direct copy, cancellation, undersize rejection passed.", flush=True)
                    finally:
                        browser.close()
        finally:
            http.shutdown()

if __name__ == "__main__":
    main()
