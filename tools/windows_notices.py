"""Collect Windows GUI runtime notices inside the private release staging area."""
from __future__ import annotations

from hashlib import sha256
from importlib import metadata
from pathlib import Path
import platform
import re
import subprocess
import sys
from urllib.request import urlopen

# These are the standard GPLv3 and LGPLv3 texts. The PySide wheels may
# contain only the commercial license reference, even for LGPL components.
_QT = "https://raw.githubusercontent.com/qt/qtbase/v6.11.2/LICENSES/"
_TEXTS = {
    "GPL-3.0-only.txt": "8ceb4b9ee5adedde47b31e975c1d90c73ad27b6b165a1dcd80c7c545eb65b903",
    "LGPL-3.0-only.txt": "da7eabb7bafdf7d3ae5e9f223aa5bdc1eece45ac569dc21b3b037520b4464768",
}


def _text(name):
    with urlopen(_QT + name, timeout=45) as response:
        content = response.read(64 * 1024)
    if sha256(content).hexdigest() != _TEXTS[name]:
        raise ValueError(f"Invalid Qt license text: {name}")
    return content


def _license(package, filename):
    dist = metadata.distribution(package)
    for item in dist.files or ():
        if item.name == filename and ".dist-info/" in item.as_posix():
            data = item.locate().read_bytes()
            if data:
                return data
    raise FileNotFoundError(f"Missing {package} {filename}")


def _media_version(ffmpeg):
    # Never include build paths, environment strings or compiler flags.
    first = subprocess.check_output([str(ffmpeg), "-version"], timeout=30,
                                    encoding="utf-8", errors="replace").splitlines()[0]
    m = re.match(r"ffmpeg version ([a-zA-Z0-9_.+-]+)(?:\s|$)", first)
    if not m:
        raise ValueError("Cannot identify bundled FFmpeg version")
    return m[1]


def collect(dest: Path, ffmpeg: Path):
    """Write notices only to a new directory. A missing license fails the build."""
    dest.mkdir(parents=True, exist_ok=False)
    python = platform.python_version()
    qt = metadata.version("PySide6-Essentials")
    shiboken = metadata.version("shiboken6")
    installer = metadata.version("pyinstaller")
    psutil = metadata.version("psutil")
    media = _media_version(ffmpeg)
    content = {
        "Python.txt": (Path(sys.base_prefix) / "LICENSE.txt").read_bytes(),
        "PyInstaller.txt": _license("pyinstaller", "COPYING.txt"),
        "psutil.txt": _license("psutil", "LICENSE"),
    }
    for name in _TEXTS:
        content[name] = _text(name)
    for name, data in content.items():
        if not data:
            raise ValueError(f"Empty license: {name}")
        (dest / name).write_bytes(data)

    qt_series = ".".join(qt.split(".")[:2])
    notice = f"""帧度 Windows 桌面版 · 第三方组件及源码
FrameShrink for Windows — runtime notices and source locations

FrameShrink source (MIT)
https://github.com/BCSDL/FrameShrink

Python {python} (Python.txt)
https://github.com/python/cpython/tree/v{python}

psutil {psutil} (BSD 3-Clause, psutil.txt)
https://github.com/giampaolo/psutil/tree/release-{psutil}

PyInstaller bootloader {installer} (GPL with bootloader exception, PyInstaller.txt)
https://github.com/pyinstaller/pyinstaller/tree/v{installer}

Qt / PySide6 Essentials {qt}, Shiboken6 {shiboken}
Copyright The Qt Company Ltd. and other contributors.
帧度动态加载 Qt 和 Python 绑定。LGPL 组件可在关闭程序后替换为兼容版本。
允许按照 LGPL 修改这些库及为调试修改而进行逆向工程。
Qt and its bindings are dynamically loaded. Users can replace the shared
libraries with compatible versions, modify the LGPL components and reverse
engineer the application to debug those changes under the LGPL.
See LGPL-3.0-only.txt, GPL-3.0-only.txt and upstream component notices.
https://doc.qt.io/qtforpython-6/licenses.html
https://download.qt.io/archive/qt/{qt_series}/{qt}/single/qt-everywhere-src-{qt}.tar.xz
https://github.com/pyside/pyside-setup/tree/v{qt}
https://github.com/pyside/pyside-setup/tree/v{shiboken}

FFmpeg / ffprobe {media}
Copyright the FFmpeg developers. Separate command-line tools and libraries.
https://ffmpeg.org/legal.html
"""
    if "b19b76de55" in media:
        notice += """FFmpeg-Builds Win64 GPL shared, autobuild-2026-11-30-12-45
FFmpeg source
https://github.com/FFmpeg/FFmpeg/tree/b19b76de5528db185d0887a931957afbb16d3194
Build scripts, patches and external dependency sources (scripts.d)
https://github.com/FFmpeg-Builds/FFmpeg-Builds/tree/c749f2e6531ef8ff4b83c5babe7af739d5243aa6
Binary archive
https://github.com/FFmpeg-Builds/FFmpeg-Builds/releases/download/autobuild-2026-11-30-12-45/ffmpeg-n9.1-7-gb19b76de55-win64-gpl-shared-9.1.zip
"""
    (dest / "NOTICE.txt").write_text(notice, encoding="utf-8-sig")
