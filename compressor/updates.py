"""Optional update checks. Install only on explicit request while idle."""
from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
import json
import os
import platform as host
from pathlib import Path
import re
import sys
from tempfile import TemporaryDirectory
from threading import Event
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from PySide6.QtCore import QObject, QRunnable, QStandardPaths, QThreadPool, Qt, Signal, Slot
from PySide6.QtWidgets import QFileDialog, QMessageBox, QProgressDialog

from . import __version__
from .checkpoint import publish_exclusive_file


_REPO = "BCSDL/FrameShrink"
_API = f"https://api.github.com/repos/{_REPO}/releases?per_page=100"
_DOWNLOAD = f"https://github.com/{_REPO}/releases/download"
_MAX_LIST = 8 * 1024**2
_MAX_PACKAGE = 512 * 1024**2
_VERSION = re.compile(r"[0-9]{1,8}\.[0-9]{1,8}\.[0-9]{1,8}")


@dataclass(frozen=True)
class Update:
    version: str
    name: str
    size: int
    digest: str
    preview: bool
    notes: str = ""

    @property
    def url(self):
        return f"{_DOWNLOAD}/v{self.version}/{self.name}"


def _windows_portable():
    """Inno Setup places a marker beside the installed executable."""
    return bool(getattr(sys, "frozen", False)) and not Path(sys.executable).with_name(".frameshrink-installed").is_file()


def _package_limit(name):
    return 1024**3 if name.endswith(("-Windows-Setup.exe", "-Windows-Portable.zip")) else _MAX_PACKAGE


def _names(platform, version, *, portable=False):
    if platform == "win32":
        formats = ["Setup.exe", "Portable.zip"]
        if portable:
            formats.reverse()
        return [f"FrameShrink-{version}-Windows-{suffix}" for suffix in (*formats, "Setup.zip")]
    if platform in ("darwin-arm64", "darwin-x86_64"):
        return [f"FrameShrink-{version}-macOS-{platform[7:]}.dmg", *_names("darwin", version)]
    if platform in ("appimage", "flatpak"):
        suffix = "AppImage" if platform == "appimage" else "flatpak"
        return [f"FrameShrink-{version}-Linux-x86_64.{suffix}"]
    if platform == "darwin":
        return [f"FrameShrink-{version}-macOS.{ext}" for ext in ("dmg", "zip")]
    wheel = f"frameshrink-{version}-py3-none-any.whl"
    if platform == "linux":
        return [f"frameshrink_{version}_all.deb", wheel]
    if platform == "wheel":
        return [wheel]
    return []


def _version(value):
    if not _VERSION.fullmatch(value):
        raise ValueError("无法识别桌面版版本号")
    return tuple(map(int, value.split(".")))


def select_update(releases, platform, current, *, previews=False, portable=False):
    """Mobile releases share the tag namespace. Only compare eligible desktop assets."""
    if not isinstance(releases, list):
        raise ValueError("未收到有效的版本列表")
    installed = _version(current)
    choices = []
    for release in releases:
        tag = release.get("tag_name")
        if (release.get("draft") is not False or not isinstance(tag, str)
                or not tag.startswith("v") or not _VERSION.fullmatch(tag[1:])):
            continue
        number = _version(tag[1:])
        if number <= installed or (release.get("prerelease", True) and not previews):
            continue
        assets = {a.get("name"): a for a in release.get("assets", []) if a.get("state") == "uploaded"}
        for name in _names(platform, tag[1:], portable=portable):
            if name in assets:
                choices.append((number, name, release, assets[name]))
                break
    if not choices:
        return None
    _, name, release, asset = max(choices, key=lambda item: item[0])
    digest = asset.get("digest") or ""
    size = asset.get("size")
    if (not re.fullmatch(r"sha256:[0-9a-f]{64}", digest)
            or type(size) is not int or not 0 < size <= _package_limit(name)):
        raise ValueError("发布文件缺少有效的 SHA-256 或大小，已停止下载")
    result = Update(release["tag_name"][1:], name, size, digest[7:], bool(release.get("prerelease", True)),
                    str(release.get("body") or "")[:650])
    if asset.get("browser_download_url") != result.url:
        raise ValueError("发布文件地址与官方仓库不一致")
    return result


class _GitHubRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = urlsplit(newurl)
        if target.scheme != "https" or target.netloc not in {
            "github.com", "api.github.com", "release-assets.githubusercontent.com",
            "objects.githubusercontent.com", "github-releases.githubusercontent.com",
        }:
            raise ValueError("发布文件跳转到未知地址，已停止下载")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _open(url):
    request = Request(url, headers={"User-Agent": "FrameShrink-Desktop", "Cache-Control": "no-cache"})
    return build_opener(_GitHubRedirects()).open(request, timeout=15)


def _check(previews):
    platform = sys.platform
    if platform == "darwin" and host.machine() in ("arm64", "x86_64"):
        platform += "-" + host.machine()
    if platform == "linux":
        flavor = os.environ.get("FRAMESHRINK_PACKAGE")
        if flavor == "flatpak" or os.environ.get("FLATPAK_ID") == "org.frameshrink.desktop":
            platform = "flatpak"
        elif flavor == "appimage" or os.environ.get("APPIMAGE"):
            platform = "appimage"
        elif not Path("/etc/debian_version").is_file():
            platform = "wheel"
    with _open(_API) as response:
        payload = response.read(_MAX_LIST + 1)
    if len(payload) > _MAX_LIST:
        raise ValueError("版本列表过大")
    return select_update(json.loads(payload), platform, __version__, previews=previews,
                         portable=platform == "win32" and _windows_portable())


def download(update: Update, folder: Path, cancelled: Event, progress=lambda percent: None):
    if (not _VERSION.fullmatch(update.version)
            or not any(update.name in _names(key, update.version) for key in ("win32", "darwin-arm64", "darwin-x86_64", "linux", "appimage", "flatpak"))
            or not 0 < update.size <= _package_limit(update.name)):
        raise ValueError("安装包名称或大小无效")
    destination = folder / update.name
    if os.path.lexists(destination):
        raise FileExistsError("同名文件已存在，请选择其他目录。原有文件未修改。")
    digest = sha256()
    total = 0
    # Keep versioned, user-selected packages. No replacement, extraction, or changes
    # to the current installation or any previous installer.
    with TemporaryDirectory(dir=folder, prefix=".frameshrink-") as workspace:
        staged = Path(workspace) / "download.part"
        with staged.open("xb+") as file:
            with _open(update.url) as response:
                while True:
                    if cancelled.is_set():
                        raise InterruptedError()
                    block = response.read(min(256 * 1024, update.size - total + 1))
                    if not block:
                        break
                    total += len(block)
                    if total > update.size:
                        raise ValueError("安装包大小超出发布记录")
                    file.write(block)
                    progress(total * 95 // update.size)
            if total != update.size:
                raise ValueError("安装包下载不完整")
            file.flush()
            os.fsync(file.fileno())
            file.seek(0)
            while block := file.read(256 * 1024):
                if cancelled.is_set():
                    raise InterruptedError()
                digest.update(block)
            if digest.hexdigest() != update.digest:
                raise ValueError("安装包 SHA-256 校验失败，未保留下载")
        if cancelled.is_set():
            raise InterruptedError()
        publish_exclusive_file(staged, destination)
    return destination


def idle(parent, *, install=None):
    """Run the final handoff under the same lock as watched-folder admission."""
    if any(getattr(parent, flag, False) for flag in ("busy", "analysis_active", "analysis_pending", "preview_active",
                                                    "merge_active", "component_active")):
        return False
    panel = getattr(parent, "watch_panel", None)
    runner = getattr(panel, "runner", None)
    if runner:
        with runner.lock:
            if runner.active or runner.remote_jobs:
                return False
            if install:
                install()
                runner.stopping.set()
    elif install:
        install()
    if install:
        if panel:
            panel.closing = True
        parent.setEnabled(False)
        parent.close()
    return True


def offer_install(parent, path, update):
    if not (sys.platform == "win32" and getattr(sys, "frozen", False)
            and not _windows_portable() and update and path.name == update.name
            and update.name.endswith("-Windows-Setup.exe") and idle(parent)):
        return False
    answer = QMessageBox.question(parent, "已核验更新包",
        f"现在退出、安装 {update.version} 并重启帧度？\n队列、预设和兼容的断点将保留。\n{path}",
        QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No)
    if answer != QMessageBox.StandardButton.Yes:
        return False
    from .win_upgrade import handoff

    def launch():
        parent.save_for_update()
        handoff(path, update, __version__)

    try:
        return idle(parent, install=launch)
    except (OSError, ValueError, RuntimeError) as error:
        QMessageBox.warning(parent, "无法启动升级", str(error))
        return False


class _Events(QObject):
    complete = Signal(object)
    percent = Signal(int)


class _Request(QRunnable):
    def __init__(self, task):
        super().__init__()
        self.task = task
        self.events = _Events()

    def run(self):
        try:
            result = self.task(self.events.percent.emit)
        except Exception as error:
            result = error
        self.events.complete.emit(result)


class _Controller(QObject):
    def __init__(self, parent, automatic):
        super().__init__(parent)
        self.automatic = automatic
        self.cancelled = Event()
        self.dialog = None
        self.destroyed.connect(self.cancelled.set)

    def start(self):
        action = getattr(self.parent(), "preview_updates", None)
        previews = action.isChecked() if action else not self.automatic
        self.offered = None
        self._run(lambda _: _check(previews), "正在检查 GitHub 桌面版发布记录…", 0)

    def _run(self, task, label, limit):
        request = _Request(task)
        if not self.automatic or limit:
            self.dialog = QProgressDialog(label, "取消", 0, limit, self.parent())
            self.dialog.setWindowTitle("帧度 · 检查更新")
            self.dialog.setMinimumDuration(0)
            self.dialog.canceled.connect(self.cancelled.set)
            request.events.percent.connect(self.dialog.setValue, Qt.ConnectionType.QueuedConnection)
            self.dialog.show()
        request.events.complete.connect(self.finished, Qt.ConnectionType.QueuedConnection)
        QThreadPool.globalInstance().start(request)

    @Slot(object)
    def finished(self, result):
        if self.dialog:
            self.dialog.hide()
            self.dialog.deleteLater()
            self.dialog = None
        parent = self.parent()
        if isinstance(result, Path) and not self.cancelled.is_set() and offer_install(parent, result, self.offered):
            pass
        elif isinstance(result, Path):
            if result.name.endswith("-Windows-Portable.zip"):
                step = "请解压到新目录，关闭当前帧度后打开新版 FrameShrink.exe。"
            elif result.name.endswith("-Windows-Setup.exe"):
                step = "请先完成当前任务并退出帧度，再双击安装程序升级。"
            elif result.suffix == ".dmg":
                step = "退出帧度后打开映像，将新版拖到应用程序目录。"
            elif result.suffix == ".flatpak":
                step = "退出后通过软件中心打开，或用 flatpak install --user --or-update 安装此文件。"
            elif result.suffix == ".AppImage":
                step = "退出后在文件属性中允许执行，再打开新版本。"
            else:
                step = "请在任务完成后手动安装。"
            QMessageBox.information(parent, "SHA-256 校验通过", f"已保存到\n{result}\n\n{step}当前安装和旧安装包均已保留。")
        elif self.cancelled.is_set() or not idle(parent):
            if not self.cancelled.is_set() and not self.automatic:
                QMessageBox.information(parent, "正在处理", "请等待当前任务完成后重新检查更新。")
        elif isinstance(result, Exception):
            if not self.automatic:
                QMessageBox.warning(parent, "更新未完成", str(result))
        elif result is None:
            if not self.automatic:
                QMessageBox.information(parent, "检查更新", f"当前桌面版 {__version__}\n未找到适用于本机的更新。")
        else:
            label = "预发布版" if result.preview else "正式版"
            self.offered = result
            notes = result.notes.replace("<", "＜").replace(">", "＞")
            answer = QMessageBox.question(
                parent, "发现桌面更新",
                f"当前版本 {__version__}，可用{label} {result.version}\n{result.name}（{result.size / 1048576:.2f} MiB）"
                f"\n\n{notes}\n\n是否选择目录下载并校验？不会自动安装。",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No)
            if answer == QMessageBox.StandardButton.Yes:
                start = QStandardPaths.writableLocation(QStandardPaths.StandardLocation.DownloadLocation)
                folder = QFileDialog.getExistingDirectory(parent, "保存更新包", start)
                if folder:
                    self.automatic = False
                    stop = self.cancelled
                    self._run(lambda emit: download(result, Path(folder), stop, emit), "下载并核验 SHA-256…", 100)
                    return
        if parent._frameshrink_update is self:
            parent._frameshrink_update = None
        self.deleteLater()


def check_for_updates(parent, *, automatic=False):
    """Call on the Qt main thread. The caller owns the opt-in startup preference."""
    if not idle(parent):
        if not automatic:
            QMessageBox.information(parent, "正在处理", "分析、试编、暂停或编码期间禁止升级，请等任务完成。")
        return
    active = getattr(parent, "_frameshrink_update", None)
    if active is not None:
        if active.dialog:
            active.dialog.raise_()
        elif not automatic and active.automatic:
            # Restart using the currently selected channel and a visible dialog.
            active.cancelled.set()
            parent._frameshrink_update = None
            check_for_updates(parent)
        return
    parent._frameshrink_update = _Controller(parent, automatic)
    parent._frameshrink_update.start()
