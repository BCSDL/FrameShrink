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
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

ROOT = Path(__file__).resolve().parents[1]
ASSETS = ROOT / "packaging" / "desktop"
sys.path.insert(0, str(ROOT))
from tools.artifact_cleanup import publish_files, scratch
from tools.build_native_scan import DIRECTORY, portable


def archive(tree, output, executables=()):
    with ZipFile(output, "w") as bundle:
        for path in sorted(tree.rglob("*")):
            if path.is_file():
                relative = path.relative_to(tree).as_posix()
                info = ZipInfo(relative)
                info.create_system = 3
                info.external_attr = (0o100755 if relative in executables else 0o100644) << 16
                bundle.writestr(info, path.read_bytes(), compress_type=ZIP_DEFLATED)


def windows(wheel, tree, out, version, scanner=None):
    if scanner:
        shutil.copytree(scanner, tree / DIRECTORY)
        shutil.copy2(ROOT / "docs/native-scan.md", tree)
    shutil.copy2(wheel, tree)
    for name in ("install.cmd", "install.ps1"):
        shutil.copy2(ASSETS / name, tree)
    shutil.copy2(ROOT / "docs" / "DESKTOP.md", tree)
    shutil.copy2(ROOT / "LICENSE", tree)
    archive(tree, out / f"FrameShrink-{version}-Windows-Setup.zip")


def macos(wheel, tree, out, version, scanner=None):
    app = tree / "FrameShrink.app" / "Contents"
    exe = app / "MacOS" / "FrameShrink"
    exe.parent.mkdir(parents=True)
    shutil.copyfile(ASSETS / "macos-launch", exe)
    exe.chmod(0o755)
    (app / "Resources").mkdir()
    executables = ["FrameShrink.app/Contents/MacOS/FrameShrink"]
    if scanner:
        shutil.copytree(scanner, app / "Resources" / DIRECTORY)
        shutil.copy2(ROOT / "docs/native-scan.md", tree)
        executables.append("FrameShrink.app/Contents/Resources/frameshrink-scan/frameshrink-scan")
    shutil.copy2(wheel, app / "Resources")
    shutil.copy2(ROOT / "LICENSE", app / "Resources")
    (app / "Info.plist").write_bytes(plistlib.dumps({
        "CFBundleName": "FrameShrink", "CFBundlePackageType": "APPL",
        "CFBundleIdentifier": "org.frameshrink.desktop", "CFBundleExecutable": "FrameShrink",
        "CFBundleShortVersionString": version, "CFBundleVersion": version,
        "NSHighResolutionCapable": True,
    }))
    shutil.copy2(ROOT / "docs" / "DESKTOP.md", tree)
    archive(tree, out / f"FrameShrink-{version}-macOS.zip", executables)
    if sys.platform == "darwin":
        (tree / "Applications").symlink_to("/Applications")
        subprocess.run(["hdiutil", "create", "-ov", "-format", "UDZO", "-volname", "FrameShrink",
                        "-srcfolder", str(tree), str(out / f"FrameShrink-{version}-macOS.dmg")], check=True)


def debian(wheel, tree, out, version, scanner=None):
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
    default = ROOT / "dist" / "installers"
    parser.add_argument("--output", type=Path, default=default)
    parser.add_argument("--native-scan", action="store_true",
                        help="Build a private packet reader for the current Windows or macOS target")
    args = parser.parse_args()
    if args.native_scan and (len(args.formats) != 1 or
                             args.formats[0] != {"win32": "windows", "darwin": "macos"}.get(sys.platform)):
        parser.error("--native-scan requires a single Windows or macOS target on that host")
    out = args.output.resolve()
    with scratch("desktop-installers") as workspace:
        # Build only from the package inputs. Pip may leave caches or metadata
        # beside its input even when its output directory is temporary.
        project = workspace / "project"
        project.mkdir()
        for entry in ["pyproject.toml", "LICENSE", "requirements.txt"]:
            shutil.copy2(ROOT / entry, project)
        for pattern in ["compressor/*.py", "compressor/assets/*.svg", "compressor/native/*.cpp", "compressor/native/*.h",
                        "mobile/*.py", "mobile/requirements.txt", "mobile/web/*.html",
                        "mobile/web/*.js", "mobile/web/*.css"]:
            for src in ROOT.glob(pattern):
                if not src.is_file() or src.resolve() != src:
                    raise ValueError(f"Unexpected redirected package file: {src}")
                target = project / src.relative_to(ROOT)
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, target)
        subprocess.run([sys.executable, "-m", "pip", "wheel", "--no-deps", "--no-cache-dir",
                        "--wheel-dir", str(workspace), str(project)], check=True)
        wheel, = workspace.glob("*.whl")
        version = wheel.name.split("-")[1]
        scanner = portable(workspace) if args.native_scan else None
        packages = {}
        for name in dict.fromkeys(args.formats):
            tree = workspace / name
            tree.mkdir()
            staged = workspace / (name + "-out")
            staged.mkdir()
            formats[name](wheel, tree, staged, version, scanner)
            packages[name] = sorted(staged.iterdir())
        for name, files in {"wheel": [wheel], **packages}.items():
            for path in files:
                if path.suffix in {".zip", ".whl"}:
                    with ZipFile(path) as check:
                        if check.testzip() or not check.namelist():
                            raise ValueError(f"Invalid package: {path}")
            publish_files(files, out, family="desktop-" + name, version=version, managed=out == default)


if __name__ == "__main__":
    main()
