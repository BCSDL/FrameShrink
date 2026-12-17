"""Build an unsigned device IPA on macOS, isolated from simulator data and accounts."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import plistlib
import re
import shutil
import subprocess
import sys

from verify_ipa import verify_ipa

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(ROOT))
from tools.artifact_cleanup import publish_files, scratch


def icon(project: Path) -> None:
    # iOS 16 and later accept one universal 1024 pt AppIcon source.
    catalog = project / "Sources/Assets.xcassets"
    images = catalog / "AppIcon.appiconset"
    images.mkdir(parents=True)
    info = {"author": "xcode", "version": 1}
    (catalog / "Contents.json").write_text(json.dumps({"info": info}))
    data = {"info": info, "images": [{"idiom": "universal", "platform": "ios",
                                      "size": "1024x1024", "filename": "AppIcon.png"}]}
    (images / "Contents.json").write_text(json.dumps(data))
    subprocess.run(["sips", "-z", "1024", "1024", HERE.parent / "public/icon-512.png",
                    "--out", images / "AppIcon.png"], check=True)


def build(work: Path, *, native_engine=False) -> tuple[list[Path], str]:
    project = work / "mobile-local/ios"
    project.mkdir(parents=True)
    shutil.copy2(ROOT / "LICENSE", work / "LICENSE")
    shutil.copy2(HERE / "project.yml", project)
    # XcodeGen also needs the test target's folders to exist. No media is copied.
    for name in ("Sources", "Tests", "UITests", "Fixtures"):
        dest = project / name
        dest.mkdir()
        for path in (HERE / name).iterdir():
            if path.is_file() and (path.suffix == ".swift" or
                    (name == "Sources" and path.suffix in {".c", ".h"})):
                shutil.copy2(path, dest)
    icon(project)
    if native_engine:
        from native_engine import prepare
        prepare(work, project, "iphoneos")
    subprocess.run(["xcodegen", "generate"], check=True, cwd=project)
    subprocess.run([
        "xcodebuild", "-quiet", "-project", "FrameShrink.xcodeproj", "-scheme", "FrameShrink",
        "-configuration", "Release", "-sdk", "iphoneos", "-destination", "generic/platform=iOS",
        "-derivedDataPath", work / "DerivedData", "ARCHS=arm64", "ONLY_ACTIVE_ARCH=NO",
        "ASSETCATALOG_COMPILER_APPICON_NAME=AppIcon", "CODE_SIGNING_ALLOWED=NO",
        "CODE_SIGNING_REQUIRED=NO", "CODE_SIGN_IDENTITY=", "build",
    ], check=True, cwd=project)
    payload = work / "Payload"
    payload.mkdir()
    app = payload / "FrameShrink.app"
    (work / "DerivedData/Build/Products/Release-iphoneos/FrameShrink.app").rename(app)
    meta = plistlib.loads((app / "Info.plist").read_bytes())
    if ("processing" not in meta.get("UIBackgroundModes", []) or
            meta.get("BGTaskSchedulerPermittedIdentifiers") != [meta["CFBundleIdentifier"] + ".export"]):
        raise ValueError("Invalid continued processing task configuration")
    version = meta["CFBundleShortVersionString"]
    if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version) or set(meta["UIDeviceFamily"]) != {1, 2}:
        raise ValueError("Invalid iPhone/iPad target or release version")
    if not (app / "Assets.car").is_file() or meta.get("CFBundleDisplayName") != "帧度":
        raise ValueError("Missing app icon catalog or wrong display name")
    if native_engine:
        for name in ("FFmpeg-GPLv2.txt", "x265-COPYING.txt", "ENGINE-NOTICE.txt"):
            if not (app / name).is_file():
                raise ValueError("Missing optional engine notice: " + name)
    edition = "iOS-native-preview" if native_engine else "iOS"
    ipa = work / f"FrameShrink-{version}-{edition}-unsigned.ipa"
    subprocess.run(["zip", "-q", "-X", "-r", "-y", ipa.name, "Payload"], check=True, cwd=work)
    verified = verify_ipa(ipa, version)
    digest = ipa.with_suffix(".ipa.sha256")
    digest.write_bytes(f"{verified['sha256']}  {ipa.name}\n".encode("ascii"))
    print(json.dumps(verified), flush=True)
    return [ipa, digest], version


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--native-engine", action="store_true", help="Local GPL preview with FFmpeg and x265")
    parser.add_argument("--check-only", action="store_true", help="Validate the build, then discard the IPA")
    options = parser.parse_args()
    if sys.platform != "darwin":
        sys.exit("Use GitHub Actions or a Mac with Xcode and XcodeGen to build an iOS device IPA.")
    with scratch("ios-device") as work:
        files, version = build(work, native_engine=options.native_engine)
        if not options.check_only:
            family = "ios-native-preview" if options.native_engine else "ios-unsigned"
            for path in publish_files(files, ROOT / "dist" / version / "iOS", family=family, version=version):
                print(path)
