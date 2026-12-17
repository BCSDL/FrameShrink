"""Create compact signed-for-local-testing and unsigned-for-distribution APKs."""
import argparse
import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import sys
from urllib.request import urlopen
from zipfile import ZipFile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from package_tools import package_work, publish_apks, stage_android


ENGINE = {
    "smart-exception-common.jar": ("com/arthenica/smart-exception-common/0.2.1/smart-exception-common-0.2.1.jar",
                                  "1cad0fb4dfa01755a014331b5ed199281d2c3fab5aca5c9d7abd0b41d0ec3f7b"),
    "ffmpeg-kit.aar": ("dev/ffmpegkit-maintained/ffmpeg-kit-min-gpl/8.1.9/ffmpeg-kit-min-gpl-8.1.9.aar",
                       "7deaa1b6f300bd12e97babb71a920883302a0e90055821d10a9dce6340eeca44"),
    "smart-exception.jar": ("com/arthenica/smart-exception-java/0.2.1/smart-exception-java-0.2.1.jar",
                           "5b96aaa5f191dedbef72fb0c38f1a2b01807920afc0d92a75a2acd6e0cc7703c"),
}


def stage_engine(folder):
    folder.mkdir()
    local = os.environ.get("FRAMESHRINK_ENGINE_DIR")
    for name, (relative, digest) in ENGINE.items():
        target = folder / name
        if local:
            shutil.copyfile(Path(local) / name, target)
        else:
            with urlopen("https://repo.maven.apache.org/maven2/" + relative, timeout=90) as stream:
                target.write_bytes(stream.read(24 * 1024 * 1024))
        if hashlib.sha256(target.read_bytes()).hexdigest() != digest:
            raise ValueError(f"Native engine checksum mismatch for {name}")
    notices = folder / "licenses"
    notices.mkdir()
    with ZipFile(folder / "ffmpeg-kit.aar") as archive:
        for name in ("license", "license_cpu_features", "license_libvidstab", "license_x264",
                     "license_x265", "license_xvidcore"):
            (notices / (name + ".txt")).write_bytes(archive.read("res/raw/" + name + ".txt"))
    shutil.copyfile(Path(__file__).with_name("ENGINE-NOTICE.txt"), notices / "ENGINE-NOTICE.txt")


def stage_project(work, native_engine=False):
    here = Path(__file__).resolve().parent
    project = stage_android(here, work)
    if native_engine:
        stage_engine(project / "engine")
    bridge = project.parent / "ios" / "Sources"
    bridge.mkdir(parents=True)
    for name in ("FSBridge.c", "FSBridge.h"):
        shutil.copy2(here.parent / "ios" / "Sources" / name, bridge / name)
    return project


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--gradle", default="gradle")
    p.add_argument("--native-engine", action="store_true", help="Build the separate 64-bit GPLv3 FFmpeg edition locally.")
    args = p.parse_args()
    gradle = shutil.which(args.gradle)
    if not gradle:
        p.error("Gradle 9.1 is required.")
    # Keep Gradle and NDK intermediates isolated even on ASCII paths.
    with package_work("android-system") as work:
        project = stage_project(work, native_engine=args.native_engine)
        tasks = ["-PnativeEngine=true", "assembleLocal"] if args.native_engine else ["assembleLocal", "assembleRelease"]
        subprocess.run([gradle, "--console=plain", *tasks], cwd=project, check=True)
        output = project / "build/outputs/apk"
        if args.native_engine:
            publish_apks(project, [(output / "local", "local")], "android-engine", "engine-")
            return
        publish_apks(project, [(output / "local", "local"), (output / "release", "unsigned")],
                     "android-system", "system-")


if __name__ == "__main__":
    main()
