"""Install a verified FFmpeg pair in a private desktop Python environment."""
from __future__ import annotations

import argparse
import hashlib
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import urllib.request
import zipfile


# Pinned upstream portable releases. Keep the checksums here, never fetch them
# from the server hosting the executable during installation.
_GYAN = "https://github.com/GyanD/codexffmpeg/releases/download/9.1/ffmpeg-9.1-essentials_build.zip"
_JELLYFIN = ("https://github.com/jellyfin/jellyfin-ffmpeg/releases/download/v8.1.3-2/"
             "jellyfin-ffmpeg_8.1.3-2_portable_")
_PACKAGES = {
    ("win32", "x86_64"): (_GYAN, "b9bbbb3acece000cbeec994f856649354e52c773807841e78908374b24d658fd",
                          "a415e4a1a26fd8ea8ca62979634133b84ccf203584e50889659c7b2ffb00b7a4"),
    ("darwin", "arm64"): (_JELLYFIN + "macarm64-gpl.tar.xz",
                          "d898cc819e7c4e9219d6410ddbdaada0838f14bec6ff89e283639915394cb43f",
                          "870ecf00f7194f1dc65a2fbe1c9d625f5dee393079815330254cafdf9ac2f82b"),
    ("darwin", "x86_64"): (_JELLYFIN + "mac64-gpl.tar.xz",
                           "d394180f1155f84857544a48a99869f5741ccc50c5a1f73d2797429a2b326448",
                           "8509f71b796bfcb65ee33b2e8aee2d6cd11f4f4c7e75ca3bba14f420bf7c9ffb"),
    ("linux", "x86_64"): (_JELLYFIN + "linux64-gpl.tar.xz",
                          "1df84d04c4322902dba81c290508cdf3d89524d210b9fe03154bea6c4e3bfbb6",
                          "11ef6325c8755aef71606261602b9bb1a656008328ef77bf158c940a9155b505"),
    ("linux", "arm64"): (_JELLYFIN + "linuxarm64-gpl.tar.xz",
                         "6522585818059cc886363fb1dee86ac9b8579fec3b914337fb92974ef9eb9884",
                         "9084f212ecc7b9696d3b7949e429b600c6509f6c01175f6fa3ee847cd8290206"),
}
_TOOLS = ("ffmpeg", "ffprobe")
_LIMIT = 160 * 1024 * 1024


def _package():
    cpu = platform.machine().lower()
    return _PACKAGES.get((sys.platform, {"amd64": "x86_64", "aarch64": "arm64"}.get(cpu, cpu)))


def _directory():
    pkg = _package()
    return Path(sys.prefix) / "frameshrink-media" / pkg[1][:16] if pkg else None


def _names():
    return [name + (".exe" if os.name == "nt" else "") for name in _TOOLS]


def _intact(folder: Path, digest: str) -> bool:
    # SHA256 of the two raw SHA256 digests, in ffmpeg / ffprobe order.
    pair = hashlib.sha256()
    try:
        for name in _names():
            tool = folder / name
            if not tool.is_file() or not os.access(tool, os.X_OK):
                return False
            h = hashlib.sha256()
            with tool.open("rb") as source:
                while block := source.read(1024 * 1024):
                    h.update(block)
            pair.update(h.digest())
    except OSError:
        return False
    return pair.hexdigest() == digest


def private_bin() -> Path | None:
    """Resolve only a complete pair. Desktop and LAN startup never download."""
    root = _directory()
    if root and _intact(root, _package()[2]):
        return root
    return None


def _usable(folder: Path | None = None) -> bool:
    versions = []
    for name, exe in zip(_TOOLS, _names()):
        path = str(folder / exe) if folder else shutil.which(exe)
        if not path:
            return False
        try:
            output = subprocess.check_output([path, "-version"], stdin=subprocess.DEVNULL,
                                             stderr=subprocess.DEVNULL, timeout=15, text=True,
                                             encoding="utf8", errors="replace",
                                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except (subprocess.SubprocessError, OSError):
            return False
        # Git builds don't necessarily have a numerical release name.
        version = re.match(rf"{name} version (\S+)", output)
        codec = re.search(r"^libavcodec\s+(\d+)\.\s*(\d+)\.", output, flags=re.M)
        if not version or not codec or tuple(map(int, codec.groups())) < (60, 31):
            return False
        versions.append(version[1])
    return versions[0] == versions[1]


def _stage(url: str, digest: str, pair: str, work: Path, offline: Path | None) -> Path:
    download = work / "archive"
    if offline:
        source = offline.open("rb")
    else:
        print("正在下载帧度专用的 FFmpeg 和 ffprobe…", flush=True)
        source = urllib.request.urlopen(url, timeout=60)
    checksum = hashlib.sha256()
    with source, download.open("xb") as target:
        if not offline and not source.geturl().startswith("https://"):
            raise ValueError("FFmpeg 下载地址无效。")
        while block := source.read(1024 * 1024):
            if target.tell() + len(block) > _LIMIT:
                raise ValueError("FFmpeg 安装文件过大。")
            checksum.update(block)
            target.write(block)
    if checksum.hexdigest() != digest:
        raise ValueError("FFmpeg 安装文件的 SHA-256 校验失败，请重新获取。")

    dest = work / "bin"
    dest.mkdir()
    # Extract two exact, fixed member names, never archive paths or links.
    if url.endswith(".zip"):
        with zipfile.ZipFile(download) as archive:
            for name in _names():
                with archive.open(f"{Path(url).stem}/bin/{name}") as src, (dest / name).open("xb") as out:
                    shutil.copyfileobj(src, out)
                (dest / name).chmod(0o755)
    else:
        with tarfile.open(download, "r:xz") as archive:
            for item in archive:
                if item.name in _names() and item.isfile():
                    with archive.extractfile(item) as src, (dest / item.name).open("xb") as out:
                        shutil.copyfileobj(src, out)
                    (dest / item.name).chmod(0o755)
    if not _intact(dest, pair) or not _usable(dest):
        raise ValueError("解包后的 ffmpeg 或 ffprobe 无法在本机运行。")
    return dest


def install(*, force_private=False, offline=None) -> Path | None:
    directory = _directory()
    if private_bin() and _usable(directory):
        return directory
    if not force_private and not offline and not (directory and directory.exists()) and _usable():
        return None
    if not directory:
        raise ValueError("此平台暂无专用下载包，请将 FFmpeg 6.1 或新版及配套 ffprobe 加入 PATH。")
    if sys.prefix == sys.base_prefix:
        raise ValueError("请在帧度专用的 Python 虚拟环境中运行安装程序。")
    directory.parent.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=directory.parent) as scratch:
        completed = _stage(*_package(), Path(scratch), offline)
        backup = Path(scratch) / "old"
        if directory.exists():
            if directory.resolve() != directory or any(
                    p.name not in _names() or not p.is_file() or p.is_symlink() for p in directory.iterdir()):
                raise ValueError(f"工具目录中含其他文件，已保留。{directory}")
            directory.rename(backup)
        try:
            completed.rename(directory)
        except OSError:
            if backup.exists():
                backup.rename(directory)
            raise
    return directory


def main():
    parser = argparse.ArgumentParser(description="检查并安装帧度专用的 FFmpeg 和 ffprobe。")
    parser.add_argument("--private", action="store_true", help="即使系统已有 FFmpeg 也安装专用工具")
    parser.add_argument("--archive", type=Path, help="使用已下载的同版本原始压缩包")
    args = parser.parse_args()
    try:
        directory = install(force_private=args.private, offline=args.archive)
    except (OSError, ValueError) as exc:
        parser.exit(1, f"FFmpeg 安装未完成。{exc}\n可安装 FFmpeg 6.1 或新版及配套 ffprobe 后重试。\n")
    print("帧度专用 FFmpeg 已就绪。" if directory else "使用电脑现有的 FFmpeg 和 ffprobe。")


if __name__ == "__main__":
    main()
