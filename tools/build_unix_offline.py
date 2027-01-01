"""Build verified macOS bundles, Linux AppImages and standalone Flatpak bundles.

No host install. All staging, downloads, mounts and test inputs live in a
single private build lease. The published artifacts never contain user data.
"""
from __future__ import annotations

import argparse
import hashlib
from importlib import metadata
import os
from pathlib import Path
import platform
import plistlib
import shutil
import subprocess
import sys
import sysconfig
from urllib.request import urlopen

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from compressor import __version__, ffmpeg_setup
from tools.artifact_cleanup import publish_files, scratch
from tools.windows_notices import _license, _text

ASSETS = ROOT / "packaging/desktop/unix"
ICON = ROOT / "mobile-local/public/icon-512.png"
APP_ID = "org.frameshrink.desktop"
RUNTIME = (
    "https://github.com/AppImage/type2-runtime/releases/download/20251108/runtime-x86_64",
    "2fca8b443c92510f1483a883f60061ad09b46b978b2631c807cd873a47ec260d",
)
RUNTIME_LICENSE = (
    "https://raw.githubusercontent.com/AppImage/type2-runtime/20251108/LICENSE",
    "aa154fc9070614bbe7921f89db11efd1dba7a1f3a41685958110e2230f9c0ca1",
)


def get(spec):
    url, digest = spec
    with urlopen(url, timeout=75) as response:
        data = response.read(2 * 1024**2)
        if not response.geturl().startswith("https://") or hashlib.sha256(data).hexdigest() != digest:
            raise ValueError(f"Invalid package dependency: {url}")
        return data


def run(*args, timeout=600, **kwargs):
    return subprocess.run(args, check=True, timeout=timeout, **kwargs)


def sha256(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while block := stream.read(1024**2):
            digest.update(block)
    return digest.hexdigest()


def notices(target):
    target.mkdir()
    python = platform.python_version()
    qt = metadata.version("PySide6-Essentials")
    pyinstaller = metadata.version("pyinstaller")
    psutil = metadata.version("psutil")
    media, digest, _ = ffmpeg_setup._package()
    licenses = (Path(sysconfig.get_path("stdlib")) / "LICENSE.txt",
                Path(sys.base_prefix) / "LICENSE.txt")
    shutil.copyfile(next(p for p in licenses if p.is_file()), target / "Python.txt")
    shutil.copyfile(ROOT / "LICENSE", target / "LICENSE")
    for name in ("GPL-3.0-only.txt", "LGPL-3.0-only.txt"):
        (target / name).write_bytes(_text(name))
    (target / "PyInstaller.txt").write_bytes(_license("pyinstaller", "COPYING.txt"))
    (target / "psutil.txt").write_bytes(_license("psutil", "LICENSE"))
    text = f"""FrameShrink {__version__} (MIT) https://github.com/BCSDL/FrameShrink
Python {python} https://github.com/python/cpython/tree/v{python}
psutil {psutil} https://github.com/giampaolo/psutil/tree/release-{psutil}
PyInstaller {pyinstaller} https://github.com/pyinstaller/pyinstaller/tree/v{pyinstaller}
Qt, PySide6 Essentials and Shiboken6 {qt}, The Qt Company and contributors.
Dynamic libraries, LGPLv3. Modifying and replacing these libraries, and
reverse engineering for debugging such changes, are permitted.
https://download.qt.io/archive/qt/{qt.rsplit('.', 1)[0]}/{qt}/single/qt-everywhere-src-{qt}.tar.xz
https://github.com/pyside/pyside-setup/tree/v{qt}
https://doc.qt.io/qtforpython-6/licenses.html
Jellyfin FFmpeg and ffprobe (GPL) are separate command-line programs.
Copyright the FFmpeg developers. Build scripts, source and patches
https://github.com/jellyfin/jellyfin-ffmpeg/tree/v8.1.3-2
{media}
SHA256 {digest}
"""
    if sys.platform == "linux":
        (target / "AppImage-runtime.txt").write_bytes(get(RUNTIME_LICENSE))
        text += "AppImage runtime (AppImage only) https://github.com/AppImage/type2-runtime/tree/20251108\n"
    (target / "NOTICE.txt").write_text(text, encoding="utf-8")


def embed_reader(work, app):
    from tools.build_native_scan import portable, smoke, NAME, DIRECTORY
    build = work / "reader-build"
    build.mkdir()
    src = portable(build)
    if sys.platform == "darwin":
        binaries = app / "Contents/Frameworks" / DIRECTORY
        notices = app / "Contents/Resources/notices" / DIRECTORY
    else:
        binaries = app / "_internal" / DIRECTORY
        notices = app / "notices" / DIRECTORY
    binaries.mkdir()
    notices.mkdir()
    for path in src.iterdir():
        executable = path.name == NAME or path.name.endswith(".dylib") or ".so." in path.name
        dest = (binaries if executable else notices) / path.name
        shutil.copy2(path, dest)
        if sha256(dest) != sha256(path):
            raise RuntimeError("Bundled native reader changed during assembly")
    check = work / "reader-check"
    check.mkdir()
    smoke(binaries / NAME, check)


def freeze(work, media, arch):
    command = [sys.executable, "-B", "-m", "PyInstaller", "--noconfirm", "--clean",
               "--onedir", "--noupx", "--log-level", "WARN", "--name", "FrameShrink",
               "--distpath", work / "dist", "--workpath", work / "build", "--specpath", work,
               "--paths", ROOT, "--add-data", str(ROOT / "compressor/assets") + ":compressor/assets"]
    if sys.platform == "darwin":
        command += ["--windowed", "--target-arch", arch, "--icon", ICON,
                    "--osx-bundle-identifier", APP_ID]
    run(*command, ROOT / "main.py", cwd=ROOT, timeout=1200)
    if sys.platform == "darwin":
        app = work / "dist/FrameShrink.app"
        contents = app / "Contents"
        dest = contents / "Frameworks/bin"
        notices(contents / "Resources/notices")
        plist = contents / "Info.plist"
        info = plistlib.loads(plist.read_bytes())
        info.update(CFBundleIdentifier=APP_ID, CFBundleVersion=__version__,
                    CFBundleShortVersionString=__version__, LSMinimumSystemVersion="13.0",
                    NSHighResolutionCapable=True)
        plist.write_bytes(plistlib.dumps(info))
    else:
        app = work / "dist/FrameShrink"
        dest = app / "_internal/bin"
        notices(app / "notices")
    shutil.copytree(media, dest)
    if not ffmpeg_setup._intact(dest, ffmpeg_setup._package()[2]):
        raise RuntimeError("Media binaries changed during application assembly")
    embed_reader(work, app)
    return app


def verify_upgrade(exe, work, env, previous):
    """Check the released 0.2.16 desktop profile and watcher with a real export."""
    from PySide6.QtCore import QSettings

    suite = work / ("upgrade-" + exe.parent.name)
    suite.mkdir()
    settings = suite / "prefs"
    env = dict(env, FRAMESHRINK_QA_HOME=str(settings), QT_QPA_PLATFORM="offscreen")
    source = suite / "video.mkv"
    run("ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=160x90:r=24:d=2",
        "-f", "lavfi", "-i", "sine=sample_rate=48000:d=2", "-c:v", "libx264", "-c:a", "aac",
        source, env=env)

    def launch(label, *args):
        folder = suite / label
        folder.mkdir()
        run(*args, "--bundle-self-test", source, cwd=folder, env=env, timeout=240)
        output = folder / "test-output/bundle-check"
        if len(list(output.rglob("*.report.json"))) != 1:
            raise RuntimeError(f"Upgrade test export failed for {label}")
        config, = settings.rglob("*.ini")
        prefs = QSettings(str(config), QSettings.Format.IniFormat)
        prefs.sync()
        if prefs.value("output_dir") != str(output):
            raise RuntimeError(f"Unexpected profile location for {label}")
        return prefs

    old = launch("previous", sys.executable, "-B", previous / "main.py")
    preset = '{"enabled":false,"preset":{"resource_percent":37}}'
    old.setValue("input_dir", str(source.parent))
    old.setValue("watch_folder_v1", preset)
    old.sync()
    current = launch("current", exe)
    if (old.fileName() != current.fileName() or current.value("watch_folder_v1") != preset
            or current.value("input_dir") != str(source.parent)):
        raise RuntimeError("Existing settings or watcher preset lost")
    print("Verified prior desktop settings and watch preset after upgrade", flush=True)


def exercise(exe, work):
    env = dict(os.environ, HOME=str(work / "home"), TMPDIR=str(work), TMP=str(work), TEMP=str(work),
               XDG_CONFIG_HOME=str(work / "config"), XDG_CACHE_HOME=str(work / "cache"),
               XDG_DATA_HOME=str(work / "data"), XDG_STATE_HOME=str(work / "state"),
               PYTHONOPTIMIZE="0", PYTHONDONTWRITEBYTECODE="1")
    (work / "home").mkdir(exist_ok=True)
    run(sys.executable, "-B", ROOT / "tools/verify_desktop_install.py",
        exe, "--without-system-ffmpeg", cwd=work, env=env, timeout=1100)
    if previous := os.environ.get("FRAMESHRINK_PREVIOUS"):
        verify_upgrade(exe, work, env, Path(previous).resolve(strict=True))


def macos(work, app, arch):
    # Mark all nested executables for local execution on the target CPU.
    # This is ad-hoc signing, not Apple Developer ID signing or notarization.
    run("codesign", "--force", "--deep", "--sign", "-", "--timestamp=none", app)
    run("codesign", "--verify", "--deep", "--strict", app)
    tree = work / "image"
    tree.mkdir()
    app.rename(tree / app.name)
    (tree / "Applications").symlink_to("/Applications")
    dmg = work / f"FrameShrink-{__version__}-macOS-{arch}.dmg"
    mount = work / "挂载 测试"
    run("hdiutil", "create", "-format", "UDZO", "-volname", "FrameShrink",
        "-srcfolder", tree, dmg)
    run("hdiutil", "verify", dmg)
    run("hdiutil", "attach", dmg, "-readonly", "-nobrowse", "-mountpoint", mount)
    try:
        installed = mount / "FrameShrink.app"
        run("codesign", "--verify", "--deep", "--strict", installed)
        run("lipo", installed / "Contents/MacOS/FrameShrink", "-verify_arch", arch)
        if not ffmpeg_setup._usable(installed / "Contents/Frameworks/bin"):
            raise RuntimeError("Missing or incompatible bundled tools")
        exercise(installed / "Contents/MacOS/FrameShrink", work)
    finally:
        run("hdiutil", "detach", mount)
    return dmg


def appimage(work, app):
    tree = work / "FrameShrink.AppDir"
    (tree / "usr/bin").mkdir(parents=True)
    (tree / "usr/lib").mkdir()
    shutil.copytree(app, tree / "usr/lib/FrameShrink", symlinks=True)
    (tree / "usr/bin/FrameShrink").symlink_to("../lib/FrameShrink/FrameShrink")
    shutil.copyfile(ASSETS / "AppRun", tree / "AppRun")
    (tree / "AppRun").chmod(0o755)
    desktop = APP_ID + ".desktop"
    shutil.copyfile(ASSETS / desktop, tree / desktop)
    shutil.copyfile(ICON, tree / (APP_ID + ".png"))
    (tree / ".DirIcon").symlink_to(APP_ID + ".png")
    image = work / f"FrameShrink-{__version__}-Linux-x86_64.AppImage"
    runtime = get(RUNTIME)
    run("mksquashfs", tree, image, "-offset", str(len(runtime)), "-all-root", "-noappend",
        "-no-progress", "-processors", "3", "-comp", "gzip")
    with image.open("r+b") as out:
        out.seek(len(runtime))
        if out.read(4) != b"hsqs":
            raise ValueError("Missing squashfs header")
        out.seek(0)
        out.write(runtime)
    image.chmod(0o755)
    check = work / "AppImage 测试"
    check.mkdir()
    run(image, "--appimage-extract", cwd=check, stdout=subprocess.DEVNULL)
    exercise(check / "squashfs-root/AppRun", work)
    if os.environ.get("FRAMESHRINK_TEST_X11") == "1":
        env = dict(os.environ, QT_QPA_PLATFORM="xcb", HOME=str(work / "home"))
        run("xvfb-run", "-a", image, "--appimage-extract-and-run", "--verify-update",
            cwd=check, env=env, timeout=120)
    return image


def flatpak(work, app):
    base = work / "flatpak"
    files = base / "files"
    command = files / "bin/FrameShrink"
    desktop = files / "share/applications" / (APP_ID + ".desktop")
    icon = files / "share/icons/hicolor/512x512/apps" / (APP_ID + ".png")
    for path in (command, desktop, icon):
        path.parent.mkdir(parents=True, exist_ok=True)
    (base / "export").mkdir()
    shutil.copyfile(ASSETS / "metadata", base / "metadata")
    shutil.copyfile(ASSETS / "FrameShrink", command)
    command.chmod(0o755)
    shutil.copyfile(ASSETS / desktop.name, desktop)
    shutil.copyfile(ICON, icon)
    shutil.copytree(app, files / "lib/FrameShrink", symlinks=True)
    # build-export expects exported desktop assets under export/ as well.
    for path in (desktop, icon):
        exported = base / "export" / path.relative_to(files)
        exported.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(path, exported)
    bundle = work / f"FrameShrink-{__version__}-Linux-x86_64.flatpak"
    repo = work / "repo"
    run("flatpak", "build-export", "--arch=x86_64", repo, base, "stable")
    run("flatpak", "build-bundle", "--arch=x86_64", "--runtime-repo=https://dl.flathub.org/repo/flathub.flatpakrepo",
        repo, bundle, APP_ID, "stable")
    # Round-trip the actual bundle in an isolated installation, without
    # touching the user's remotes, apps, runtimes, preferences or sandbox.
    env = dict(os.environ, FLATPAK_USER_DIR=str(work / "flatpak-user"), HOME=str(work / "home"),
               XDG_DATA_HOME=str(work / "data"), XDG_CONFIG_HOME=str(work / "config"),
               XDG_CACHE_HOME=str(work / "cache"))
    run("flatpak", "--user", "install", "-y", "--noninteractive", "--bundle", "--no-deps",
        "--no-related", bundle, env=env)
    installation = run("flatpak", "--user", "info", "--show-location", APP_ID,
                       env=env, capture_output=True, text=True).stdout.strip()
    mounted = Path(installation).resolve(strict=True)
    if not mounted.is_relative_to(work) or not (mounted / "files/bin/FrameShrink").is_file():
        raise RuntimeError("Flatpak installed outside its test area")
    exercise(mounted / "files/lib/FrameShrink/FrameShrink", work)
    return bundle


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--arch", required=True, choices=("x86_64", "arm64"))
    parser.add_argument("--appimage-only", action="store_true")
    parser.add_argument("--check-only", action="store_true", help="Validate without publishing packages")
    args = parser.parse_args()
    if (sys.platform, args.arch) not in {("linux", "x86_64"), ("darwin", "x86_64"), ("darwin", "arm64")}:
        parser.error("Unsupported OS/CPU combination")
    if platform.machine() != args.arch or sys.flags.optimize:
        parser.error("Use a native Python interpreter with assertions enabled")
    with scratch("unix-offline") as work:
        os.environ.update(PYINSTALLER_CONFIG_DIR=str(work / "pyi"), PYTHONDONTWRITEBYTECODE="1",
                          TMPDIR=str(work), TMP=str(work), TEMP=str(work))
        media = ffmpeg_setup._stage(*ffmpeg_setup._package(), work, None)
        os.environ["PATH"] = str(media) + os.pathsep + os.environ["PATH"]
        app = freeze(work, media, args.arch)
        if sys.platform == "darwin":
            packages = [(macos(work, app, args.arch), "macos-" + args.arch.replace("_", "-"))]
        else:
            packages = [(appimage(work, app), "linux-appimage")]
            if not args.appimage_only:
                packages.append((flatpak(work, app), "linux-flatpak"))
        for package, family in packages:
            checksum = package.with_name(package.name + ".sha256")
            checksum.write_text(f"{sha256(package)}  {package.name}\n", encoding="ascii")
            if not args.check_only:
                publish_files([package, checksum], ROOT / "dist/installers",
                              family="offline-" + family, version=__version__)
            print("Verified", package.name, package.stat().st_size, flush=True)


if __name__ == "__main__":
    main()
