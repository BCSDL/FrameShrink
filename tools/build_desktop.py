"""Build desktop installation media from the same pure-Python application wheel.

FFmpeg, the Python interpreter and Qt come from the user's package ecosystem.
This exporter has an explicit source allowlist and never packs user media/logs.
"""
import argparse
from pathlib import Path
import plistlib
import shutil
import subprocess
import sys
import tempfile
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

ROOT = Path(__file__).resolve().parents[1]
ASSETS = ROOT / "packaging" / "desktop"


def archive(tree, output, executables=()):
    with ZipFile(output, "w") as bundle:
        for path in sorted(tree.rglob("*")):
            if path.is_file():
                relative = path.relative_to(tree).as_posix()
                info = ZipInfo(relative)
                info.create_system = 3
                info.external_attr = (0o100755 if relative in executables else 0o100644) << 16
                bundle.writestr(info, path.read_bytes(), compress_type=ZIP_DEFLATED)


def windows(wheel, tree, out, version):
    shutil.copy2(wheel, tree)
    for name in ("install.cmd", "install.ps1"):
        shutil.copy2(ASSETS / name, tree)
    shutil.copy2(ROOT / "docs" / "DESKTOP.md", tree)
    shutil.copy2(ROOT / "LICENSE", tree)
    archive(tree, out / f"FrameShrink-{version}-Windows-Setup.zip")


def macos(wheel, tree, out, version):
    app = tree / "FrameShrink.app" / "Contents"
    exe = app / "MacOS" / "FrameShrink"
    exe.parent.mkdir(parents=True)
    shutil.copyfile(ASSETS / "macos-launch", exe)
    exe.chmod(0o755)
    (app / "Resources").mkdir()
    shutil.copy2(wheel, app / "Resources")
    shutil.copy2(ROOT / "LICENSE", app / "Resources")
    (app / "Info.plist").write_bytes(plistlib.dumps({
        "CFBundleName": "FrameShrink", "CFBundlePackageType": "APPL",
        "CFBundleIdentifier": "org.frameshrink.desktop", "CFBundleExecutable": "FrameShrink",
        "CFBundleShortVersionString": version, "CFBundleVersion": version,
        "NSHighResolutionCapable": True,
    }))
    shutil.copy2(ROOT / "docs" / "DESKTOP.md", tree)
    archive(tree, out / f"FrameShrink-{version}-macOS.zip", ["FrameShrink.app/Contents/MacOS/FrameShrink"])
    if sys.platform == "darwin":
        (tree / "Applications").symlink_to("/Applications")
        subprocess.run(["hdiutil", "create", "-ov", "-format", "UDZO", "-volname", "FrameShrink",
                        "-srcfolder", str(tree), str(out / f"FrameShrink-{version}-macOS.dmg")], check=True)


def debian(wheel, tree, out, version):
    # Debian manages all libraries and interpreter upgrades on this path.
    (tree / "DEBIAN").mkdir()
    (tree / "DEBIAN/control").write_text(
        f"Package: frameshrink\nVersion: {version}\nSection: video\nPriority: optional\n"
        "Architecture: all\nMaintainer: FrameShrink project\n"
        "Depends: python3 (>= 3.10), python3-pyside6.qtwidgets (>= 6.8), python3-pyside6.qtsvg, "
        "python3-psutil, ffmpeg (>= 7:6.1)\nRecommends: fonts-noto-cjk\n"
        "Description: Desktop video compression and stream-copy splitting\n",
        encoding="utf-8",
    )
    modules = tree / "usr/share/frameshrink"
    modules.mkdir(parents=True)
    with ZipFile(wheel) as source:
        for name in source.namelist():
            if name.startswith("compressor/"):
                source.extract(name, modules)
    programs = tree / "usr/bin"
    programs.mkdir(parents=True)
    launcher = programs / "frameshrink"
    launcher.write_text('#!/usr/bin/python3\nimport sys\nsys.path.insert(0, "/usr/share/frameshrink")\n'
                        'from compressor.desktop import main\nraise SystemExit(main())\n', encoding="utf-8")
    launcher.chmod(0o755)
    entries = tree / "usr/share/applications"
    entries.mkdir()
    shutil.copy2(ASSETS / "frameshrink.desktop", entries)
    docs = tree / "usr/share/doc/frameshrink"
    docs.mkdir(parents=True)
    shutil.copy2(ROOT / "LICENSE", docs / "copyright")
    subprocess.run(["dpkg-deb", "--root-owner-group", "--build", str(tree),
                    str(out / f"frameshrink_{version}_all.deb")], check=True)


def main():
    formats = {"windows": windows, "macos": macos, "debian": debian}
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("formats", choices=formats, nargs="+")
    parser.add_argument("--output", type=Path, default=ROOT / "dist" / "installers")
    args = parser.parse_args()
    out = args.output.resolve()
    out.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as temp:
        workspace = Path(temp)
        subprocess.run([sys.executable, "-m", "pip", "wheel", "--no-deps", "--wheel-dir", str(workspace),
                        str(ROOT)], check=True)
        wheel, = workspace.glob("*.whl")
        shutil.copy2(wheel, out)
        version = wheel.name.split("-")[1]
        for name in dict.fromkeys(args.formats):
            tree = workspace / name
            tree.mkdir()
            formats[name](wheel, tree, out, version)


if __name__ == "__main__":
    main()
