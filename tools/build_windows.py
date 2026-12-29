"""Verified Windows 10/11 x64 offline desktop media and Chinese Inno Setup wizard."""
from __future__ import annotations

import argparse
import hashlib
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import urllib.request
from zipfile import ZipFile, ZIP_DEFLATED

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from compressor import __version__
from tools.artifact_cleanup import publish_files, scratch


ISCC = ("https://github.com/jrsoftware/issrc/releases/download/is-7_1_1/innosetup-7.1.1-x64.exe",
        "8a5a6711c3766a6e5fb74f280ba0e3551e719ce94538d901fdbd1f8f9920b3f0")
FFMPEG = ("https://github.com/FFmpeg-Builds/FFmpeg-Builds/releases/download/autobuild-2026-11-30-12-45/"
          "ffmpeg-n9.1-7-gb19b76de55-win64-gpl-shared-9.1.zip",
          "65b78c3dd8e2885e1ac98f8ff39ae04fde4d88e9373fe30f24b87a4644ff3df4")
ASSETS = ROOT / "packaging/desktop"


def digest(path):
    h = hashlib.sha256()
    with path.open("rb") as stream:
        while data := stream.read(1024**2):
            h.update(data)
    return h.hexdigest()


def fetch(spec, work):
    url, expected = spec
    target = work / url.rsplit("/", 1)[1]
    with urllib.request.urlopen(url, timeout=120) as source, target.open("xb") as dest:
        if not source.geturl().startswith("https://"):
            raise ValueError("Expected HTTPS")
        while data := source.read(1024**2):
            if dest.tell() + len(data) > 128 * 1024**2:
                raise ValueError("Unexpectedly large download")
            dest.write(data)
    if digest(target) != expected:
        raise ValueError(f"Checksum mismatch for {target.name}")
    return target


def compiler(work):
    setup = fetch(ISCC, work)
    folder = work / "inno"
    subprocess.run([setup, "/VERYSILENT", "/CURRENTUSER", "/PORTABLE=1", "/SUPPRESSMSGBOXES",
                    "/NORESTART", "/SP-", f"/DIR={folder}"], cwd=work, timeout=180, check=True)
    return (folder / "ISCC.exe").resolve(strict=True)


def wizard(iscc, app, out, icon, version):
    if not re.fullmatch(r"\d+\.\d+\.\d+", version):
        raise ValueError(version)
    marker = out / "installed.txt"
    marker.write_text(version, encoding="ascii")
    subprocess.run([iscc, "/Qp", f"/DAppVersion={version}", f"/DPayload={app}",
                    f"/DOutDir={out}", f"/DIconPath={icon}", f"/DMarker={marker}",
                    ASSETS / "FrameShrink.iss"], check=True, cwd=out, timeout=600)
    return (out / f"FrameShrink-{version}-Windows-Setup.exe").resolve(strict=True)


def app_icon(work):
    from PIL import Image
    icon = work / "FrameShrink.ico"
    with Image.open(ROOT / "mobile-local/public/icon-512.png") as src:
        src.save(icon, sizes=[(n, n) for n in (16, 24, 32, 48, 64, 128, 256)])
    return icon


def install_check(setup, folder, work, *, version, isolated=True):
    # Keep local checks away from real shortcuts, settings and the uninstall entry.
    if folder.resolve().parent != work.resolve():
        raise ValueError(folder)
    args = [setup, "/VERYSILENT", "/SUPPRESSMSGBOXES", "/SP-", "/NORESTART",
            f"/DIR={folder}", f"/LOG={work / ('install-' + version + '.log')}"]
    if isolated:
        args += ["/FRAMECHECK=1", "/NOICONS"]
    subprocess.run(args, check=True, cwd=work, timeout=240)
    if (folder / ".frameshrink-installed").read_text("ascii") != version:
        raise ValueError("Installed version mismatch")
    if not (folder / "unins000.exe").is_file():
        raise ValueError("No uninstaller")


def uninstall_check(folder, work):
    if folder.resolve().parent != work.resolve() or not (folder / ".frameshrink-installed").is_file():
        raise ValueError(folder)
    subprocess.run([folder / "unins000.exe", "/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART",
                    f"/LOG={work / 'remove.log'}"], check=True, cwd=work, timeout=180)
    if (folder / "FrameShrink.exe").exists() or (folder / ".frameshrink-installed").exists():
        raise ValueError("Uninstall failed")
    # Inno's relocated uninstaller can still be flushing its log after the
    # original process returns. Wait for the file handle before leaving scratch.
    import time
    for _ in range(100):
        try:
            (work / "remove.log").rename(work / "uninstalled.log")
            break
        except PermissionError:
            time.sleep(.1)
        except OSError as exc:
            if getattr(exc, "winerror", None) != 32:
                raise
            time.sleep(.1)
    else:
        raise RuntimeError("Uninstaller is still busy")


def add_media(work, app):
    from tools.windows_notices import collect
    from compressor.ffmpeg_setup import _usable
    archive = fetch(FFMPEG, work)
    dest = app / "_internal/bin"
    dest.mkdir()
    with ZipFile(archive) as z:
        for name in ("ffmpeg.exe", "ffprobe.exe", "avcodec-63.dll", "avdevice-63.dll",
                     "avfilter-12.dll", "avformat-63.dll", "avutil-61.dll",
                     "swresample-7.dll", "swscale-10.dll"):
            with z.open(f"{archive.stem}/bin/{name}") as src, (dest / name).open("xb") as dst:
                shutil.copyfileobj(src, dst)
        if not _usable(dest):
            raise RuntimeError("FFmpeg pair failed")
        collect(app / "notices", dest / "ffmpeg.exe")
        (app / "notices/FFmpeg.txt").write_bytes(z.read(archive.stem + "/LICENSE.txt"))


def freeze(work, icon, scanner):
    cmd = [sys.executable, "-B", "-m", "PyInstaller", "--noconfirm", "--noupx",
           "--log-level", "WARN", "--workpath", str(work / "build"), "--specpath", str(work),
           "--distpath", str(work / "dist"), "--paths", str(ROOT), "--icon", str(icon),
           "--windowed", "--onedir", "--name", "FrameShrink", "--add-data",
           str(ROOT / "compressor/assets") + ";compressor/assets", str(ROOT / "main.py")]
    subprocess.run(cmd, cwd=ROOT, check=True, timeout=900,
                   env=dict(os.environ, PYINSTALLER_CONFIG_DIR=str(work / "pyi"),
                            PYTHONDONTWRITEBYTECODE="1", TMP=str(work), TEMP=str(work)))
    app = work / "dist/FrameShrink"
    # Let Windows load its native ICU forwarder instead of copying system
    # binaries or unrelated ICU builds discovered on the build machine.
    (app / "_internal/icuuc.dll").unlink(missing_ok=True)
    for name in ("LICENSE", "THIRD_PARTY.md"):
        shutil.copyfile(ROOT / name, app / name)
    if scanner:
        from tools.build_native_scan import FFMPEG as LIB, FFMPEG_SHA256, smoke
        root = app / "_internal/frameshrink-scan"
        root.mkdir()
        for name in ("frameshrink-scan.exe", "avformat-62.dll", "avcodec-62.dll", "avutil-60.dll",
                     "libwinpthread-1.dll", "LICENSE", "COPYING.LGPLv2.1", "mingw-notices.txt",
                     "NOTICE.txt", "build_native_scan.py", "packet_scan.cpp", LIB + ".tar.xz"):
            src = scanner / name
            if src.resolve(strict=True) != src or not src.is_file():
                raise ValueError(src)
            shutil.copyfile(src, root / name)
        if digest(root / (LIB + ".tar.xz")) != FFMPEG_SHA256:
            raise ValueError("Unexpected source archive")
        check = work / "check"
        check.mkdir()
        smoke(root / "frameshrink-scan.exe", check)
    add_media(work, app)
    return app


def manifest(app):
    result = {}
    for p in sorted(app.rglob("*")):
        if p.resolve(strict=True) != p:
            raise ValueError(f"Redirected bundle path: {p}")
        if p.is_file():
            result[p.relative_to(app).as_posix()] = digest(p)
    required = {"FrameShrink.exe", "_internal/bin/ffprobe.exe", "_internal/bin/ffmpeg.exe",
                "LICENSE", "THIRD_PARTY.md", "notices/NOTICE.txt", "notices/FFmpeg.txt"}
    if not required.issubset(result) or ".frameshrink-installed" in result:
        raise ValueError("Incomplete portable application")
    return result


def make_zip(app, output, expected):
    with ZipFile(output, "x", compression=ZIP_DEFLATED, compresslevel=4) as z:
        for name in expected:
            z.write(app / name, "FrameShrink/" + name)
    with ZipFile(output) as z:
        if z.namelist() != ["FrameShrink/" + n for n in expected]:
            raise ValueError("Unexpected ZIP layout")
        for name, checksum in expected.items():
            h = hashlib.sha256()
            with z.open("FrameShrink/" + name) as src:
                while data := src.read(1024**2):
                    h.update(data)
            if h.hexdigest() != checksum:
                raise ValueError(name)


def exercise(app):
    subprocess.run([sys.executable, "-B", ROOT / "tools/verify_desktop_install.py",
                    app / "FrameShrink.exe", "--without-system-ffmpeg"], check=True, timeout=1020,
                   env=dict(os.environ, PYTHONOPTIMIZE="0"))


def verify_handoff(setup, dest, work):
    """Use the real updater, without closing any user process or creating shortcuts."""
    from compressor.updates import Update
    from compressor.win_upgrade import handoff

    expected = digest(setup)
    for checksum in ("0" * 64, expected):
        update = Update(__version__, setup.name, setup.stat().st_size, checksum, False)
        child = handoff(setup, update, "0.0.1", exe=dest / "FrameShrink.exe",
                        parent_pid=2147483647, isolated=True)
        try:
            _, error = child.communicate(timeout=360)
        except subprocess.TimeoutExpired:
            child.wait()
            raise
        correct = checksum == expected
        if child.returncode != (0 if correct else 1):
            raise RuntimeError(error.decode("utf8", errors="replace")[-1000:])
        if (dest / ".frameshrink-installed").read_text("ascii") != (__version__ if correct else "0.0.1"):
            raise RuntimeError("Unexpected installed version after handoff")
    print("Rejected invalid digest and applied valid Windows update", flush=True)


def verify_install(iscc, icon, setup, expected, work):
    # Test the same EXE that will ship. Only disposable hosted CI runners
    # should create real Start Menu entries or Windows uninstall records.
    hosted = os.environ.get("GITHUB_ACTIONS") == "true" and os.environ.get("RUNNER_ENVIRONMENT") == "github-hosted"
    dest = work / "中文 测试"
    seed = work / "old"
    seed.mkdir()
    (seed / "FrameShrink.exe").write_bytes(b"old version")
    prev = work / "previous"
    prev.mkdir()
    old = wizard(iscc, seed, prev, icon, "0.0.1")
    install_check(old, dest, work, version="0.0.1", isolated=not hosted)
    keep = dest / "用户文件.txt"
    try:
        keep.write_bytes(b"keep")
        if hosted:
            install_check(setup, dest, work, version=__version__, isolated=False)
        else:
            verify_handoff(setup, dest, work)
        if keep.read_bytes() != b"keep":
            raise ValueError("Upgrade touched user data")
        for name, checksum in expected.items():
            if digest(dest / name) != checksum:
                raise ValueError(f"Unexpected installed file: {name}")
        if hosted:
            check_registration(dest)
        exercise(dest)
    finally:
        uninstall_check(dest, work)
    if hosted:
        check_registration(dest, removed=True)
    if keep.read_bytes() != b"keep" or any((dest / name).exists() for name in expected):
        raise ValueError("Uninstall did not preserve only user files")
    print("Upgrade, installed GUI and uninstaller verified", flush=True)


def check_registration(dest, removed=False):
    import winreg
    key = r"Software\Microsoft\Windows\CurrentVersion\Uninstall\FrameShrink.Desktop_is1"
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key) as handle:
            if (removed or winreg.QueryValueEx(handle, "DisplayVersion")[0] != __version__
                    or Path(winreg.QueryValueEx(handle, "InstallLocation")[0]) != dest):
                raise ValueError("Unexpected uninstall entry")
    except FileNotFoundError:
        if not removed:
            raise
    for shortcut in (Path(os.environ["APPDATA"]) / "Microsoft/Windows/Start Menu/Programs/FrameShrink.lnk",
                     Path(os.environ["USERPROFILE"]) / "Desktop/帧度 FrameShrink.lnk"):
        if shortcut.is_file() == removed:
            raise ValueError(f"Unexpected shortcut state: {shortcut}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--native-scan", action="store_true")
    group.add_argument("--scanner", type=Path, help="Prebuilt, trusted Windows packet reader folder")
    args = parser.parse_args()
    if os.name != "nt" or sys.maxsize <= 2**32 or sys.flags.optimize:
        raise SystemExit("Build on Windows x64 with regular 64-bit Python")
    with scratch("windows-offline") as work:
        scan = args.scanner.resolve(strict=True) if args.scanner else None
        if args.native_scan:
            from tools.build_native_scan import portable
            scan = portable(work)
        icon = app_icon(work)
        app = freeze(work, icon, scan)
        expected = manifest(app)
        print("Verifying portable GUI", flush=True)
        exercise(app)
        out = work / "out"
        out.mkdir()
        iscc = compiler(work)
        print("Compiling offline installer", flush=True)
        setup = wizard(iscc, app, out, icon, __version__)
        portable_zip = out / f"FrameShrink-{__version__}-Windows-Portable.zip"
        make_zip(app, portable_zip, expected)
        verify_install(iscc, icon, setup, expected, work)
        for item, family in ((setup, "windows-setup-exe"), (portable_zip, "windows-zip")):
            sha = item.with_name(item.name + ".sha256")
            sha.write_text(f"{digest(item)}  {item.name}\n", encoding="ascii", newline="\n")
            built = publish_files([item, sha], ROOT / "dist/installers", family=family, version=__version__)
            print("Verified:", built[0], built[0].stat().st_size, flush=True)


if __name__ == "__main__":
    main()
