"""Per-user, opt-in media components. Never search media directories for plugins."""
from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import tempfile
from urllib.request import urlopen
from zipfile import ZipFile

from . import ffmpeg_setup as setup


@dataclass(frozen=True)
class Package:
    name: str
    version: str
    url: str
    digest: str
    files: dict[str, str]


WIN_ENGINE = Package(
    "ffmpeg", "9.1",
    "https://github.com/FFmpeg-Builds/FFmpeg-Builds/releases/download/autobuild-2026-11-30-12-45/"
    "ffmpeg-n9.1-7-gb19b76de55-win64-gpl-shared-9.1.zip",
    "65b78c3dd8e2885e1ac98f8ff39ae04fde4d88e9373fe30f24b87a4644ff3df4",
    {
        "avcodec-63.dll": "4f26d2dc3f23bbc0c8d2b569d3e86e0f44a476e6582b483b679ab31b6a8d4cbd",
        "avdevice-63.dll": "76d2b43e8062a00d7e4301a61e0c4348bcf5290d6bea93895e7871d1fa8ec6eb",
        "avfilter-12.dll": "c21b5fa6f8831c5f5be86be22fdb42e23be9d1923c7f6eb37f744d65403e0b38",
        "avformat-63.dll": "fc4a98de8ac3a201acf0e6e49d8685123f7813270ff3aa8fdcd61846d2aebdeb",
        "avutil-61.dll": "c338e2d030d19b166eb7b12b1813fe0560f955148fc6d0fba1152e438bfa700a",
        "ffmpeg.exe": "eb04ccd17722e93b97c55f0ef3aba3bc2c099e6763f235b784f3fc7aec4d74c5",
        "ffprobe.exe": "04897dff7f28848751cd4a4064d1ed2c1b55ecd377c42770da78d72abc2092a8",
        "swresample-7.dll": "875da76366f7b13cdd60431837620300d9a3544ee29668af028b04efba284690",
        "swscale-10.dll": "98a3e4ee2e651d235ad47bc61579412396955afd0704bc8b3433890cce77ca26",
    })
EXTRAS = {
    "mediainfo": Package(
        "mediainfo", "26.12", "https://mediaarea.net/download/binary/mediainfo/26.12/MediaInfo_CLI_26.12_Windows_x64.zip",
        "a293fb47f22d1bdb9226ac13217f7862358951fed6da088ce68898e864270f17",
        {"MediaInfo.exe": "60e8c7dad11fefca03dfc867cb69e7c8f91a88fdb303e0b8585336591b965edd",
         "LIBCURL.DLL": "088a28e555f44e850b8a041258409b0823f88175b9c7b71dd8076ac3f077c341"}),
    "hdr10plus_tool": Package(
        "hdr10plus_tool", "1.7.2",
        "https://github.com/quietvoid/hdr10plus_tool/releases/download/1.7.2/hdr10plus_tool-1.7.2-x86_64-pc-windows-msvc.zip",
        "82b2d560073941b14c6511a431f429e33e134e5caefb60d7e8f6f6e6da8e16ba",
        {"hdr10plus_tool.exe": "04e4478208949ef89ddd90b4e6a8b2616add79e2ebd0379448329613970fca1a"}),
    "dovi_tool": Package(
        "dovi_tool", "2.3.5",
        "https://github.com/quietvoid/dovi_tool/releases/download/2.3.5/dovi_tool-2.3.5-x86_64-pc-windows-msvc.zip",
        "244b71cb4cbb589e35afb153828549b5e8b4092f1164a44eda703e1d8db54c87",
        {"dovi_tool.exe": "eda1c862d3ceb444e935894d6643114800c7d5aba0f1216ee3469c79b8429ef2"}),
}


def root():
    if sys.platform == "win32":
        base = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData/Local"))
    elif sys.platform == "darwin":
        base = Path.home() / "Library/Application Support"
    else:
        base = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local/share"))
    if not base.is_absolute():
        raise ValueError("需要绝对路径作为组件目录。")
    return base / "FrameShrink/components"


def packages():
    if sys.platform == "win32":
        return {"ffmpeg": WIN_ENGINE, **EXTRAS} if platform.machine().lower() in {"amd64", "x86_64"} else {}
    pair = setup._package()
    if pair:
        return {"ffmpeg": Package("ffmpeg", Path(pair[0]).name, pair[0], pair[1], {})}
    return {}


def directory(pkg):
    return root() / pkg.name / pkg.digest[:16]


def _signed_mac_bin(folder):
    """codesign --deep can change Mach-O bytes after upstream verification at build time.

    Accept this alternative *only* in the running app's own nested code. A downloaded
    private engine, staging directory or PATH entry always needs the pinned digest.
    """
    if sys.platform != "darwin" or not getattr(sys, "frozen", False) or not getattr(sys, "_MEIPASS", None):
        return False
    base = Path(sys._MEIPASS).resolve()
    contents = base.parent
    bundle = contents.parent
    if (bundle.suffix != ".app" or contents.name != "Contents" or base.name != "Frameworks"
            or Path(sys.executable).resolve().parent != contents / "MacOS" or folder.resolve() != base / "bin"):
        return False
    try:
        subprocess.run(["/usr/bin/codesign", "--verify", "--deep", "--strict", str(bundle)], check=True,
                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=60)
    except (OSError, subprocess.SubprocessError):
        return False
    return setup._usable(folder)


def verification(folder, pkg):
    """Return how an installed component was verified, or an empty string on failure."""
    try:
        if not folder.is_dir() or folder.is_symlink() or getattr(folder, "is_junction", lambda: False)():
            return ""
        expected = set(pkg.files or setup._names())
        entries = list(folder.iterdir())
        if set(x.name for x in entries) != expected or any(not x.is_file() or x.is_symlink() for x in entries):
            return ""
        if not pkg.files:
            pair = setup._package()
            if not pair or pkg.name != "ffmpeg" or pkg.digest != pair[1]:
                return ""
            if setup._intact(folder, pair[2]):
                return "SHA-256"
            return "macOS 应用签名与运行检查" if _signed_mac_bin(folder) else ""
        for name, digest in pkg.files.items():
            path = folder / name
            with path.open("rb") as stream:
                checksum = hashlib.sha256()
                while block := stream.read(1024 * 1024):
                    checksum.update(block)
            if checksum.hexdigest() != digest:
                return ""
        return "SHA-256"
    except OSError:
        return ""


def intact(folder, pkg):
    return bool(verification(folder, pkg))


def selected(name):
    pkg = packages().get(name)
    if not pkg:
        return None
    folder = directory(pkg)
    if intact(folder, pkg):
        return folder
    return None


def external(name):
    """Absolute CLI path. Never run a command from the current directory by accident."""
    if name not in EXTRAS:
        raise ValueError(name)
    folder = selected(name)
    if folder:
        return str(folder / next(iter(EXTRAS[name].files)))
    # A failed verification must not be bypassed by a PATH alias to that same
    # managed directory. Explicit system packages elsewhere are independent.
    managed = root().resolve()
    binary = name + (".exe" if os.name == "nt" else "")
    for entry in os.get_exec_path():
        if Path(entry).is_absolute():
            path = Path(entry) / binary
            if path.is_file() and os.access(path, os.X_OK):
                resolved = path.resolve()
                if not resolved.is_relative_to(managed) and resolved.parent != Path.cwd().resolve():
                    return str(resolved)
    return ""


def _extract(pkg, work, offline):
    if not pkg.files:
        return setup._stage(*setup._package(), work, offline)
    archive = work / "download.zip"
    h = hashlib.sha256()
    src = offline.open("rb") if offline else urlopen(pkg.url, timeout=45)
    with src, archive.open("xb") as dst:
        if not offline and not src.geturl().startswith("https://"):
            raise ValueError("组件下载必须使用 HTTPS。")
        while block := src.read(1024 * 1024):
            if dst.tell() + len(block) > setup._LIMIT:
                raise ValueError("组件压缩包过大。")
            h.update(block)
            dst.write(block)
    if h.hexdigest() != pkg.digest:
        raise ValueError("组件压缩包 SHA-256 不匹配，未安装。")
    folder = work / "bin"
    folder.mkdir()
    prefix = Path(pkg.url).stem + "/bin/" if pkg.name == "ffmpeg" else ""
    with ZipFile(archive) as z:
        for name in pkg.files:
            with z.open(prefix + name) as inp, (folder / name).open("xb") as out:
                shutil.copyfileobj(inp, out)
    return folder


def install(name, offline=None):
    """Only runs on explicit request. Stage, verify, smoke test, then swap."""
    pkg = packages().get(name)
    if pkg is None:
        raise ValueError("此平台没有该组件的专用安装包。")
    if offline is not None:
        offline = Path(offline)
    target = directory(pkg)
    if intact(target, pkg):
        return target
    if any(p.is_symlink() or getattr(p, "is_junction", lambda: False)() for p in (root(), target.parent)):
        raise ValueError("组件安装位置是链接，请检查组件目录。")
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".component-", dir=target.parent) as work:
        stage = _extract(pkg, Path(work), offline)
        if not intact(stage, pkg):
            raise ValueError("解包后的组件不完整。")
        if name == "ffmpeg":
            if not setup._usable(stage):
                raise ValueError("新引擎无法正常运行。")
        else:
            subprocess.run([stage / next(iter(pkg.files)), "--version"], cwd=stage, timeout=15,
                           capture_output=True, check=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        backup = Path(work) / "previous"
        if os.path.lexists(target):
            allowed = set(pkg.files or setup._names())
            if (not target.is_dir() or target.is_symlink() or getattr(target, "is_junction", lambda: False)()
                    or any(p.name not in allowed or not p.is_file() or p.is_symlink() for p in target.iterdir())):
                raise ValueError("组件目录含未知文件，已保留。")
            target.rename(backup)
        try:
            stage.rename(target)
        except OSError:
            if backup.exists():
                backup.rename(target)
            raise
    return target
