"""Build the standard Android app with FFmpeg on arm64-v8a and x86_64."""
import argparse
import hashlib
import os
from pathlib import Path
import shutil
import subprocess
from io import BytesIO
import tarfile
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


def stage_split(project):
    # Use public headers from the exact FFmpeg revision linked by our AAR.
    # Only headers and link-time inputs enter this temporary build directory.
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    from tools import collect_android_sources as source
    local = os.environ.get("FRAMESHRINK_ENGINE_DIR")
    path = Path(local) / "ffmpeg.tar.gz" if local else None
    data = (source.checked(path.read_bytes(), source.REPOS["ffmpeg"][3], "FFmpeg headers")
            if path and path.is_file() else next(iter(source.repo("ffmpeg").values())))
    lib = project / "engine/link"
    names = ("libavcodec", "libavformat", "libavutil")
    with tarfile.open(fileobj=BytesIO(data), mode="r:gz") as archive:
        for item in archive:
            parts = item.name.split("/")
            if len(parts) == 3 and parts[1] in names and item.isfile() and parts[2].endswith(".h"):
                dest = lib / parts[1] / parts[2]
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(archive.extractfile(item).read())
    # Both supported Android ABIs are little endian with unaligned access.
    (lib / "libavutil/avconfig.h").write_text(
        "#define AV_HAVE_BIGENDIAN 0\n#define AV_HAVE_FAST_UNALIGNED 1\n", encoding="ascii")
    with ZipFile(project / "engine/ffmpeg-kit.aar") as archive:
        for abi in ("arm64-v8a", "x86_64"):
            (lib / abi).mkdir()
            for name in names:
                (lib / abi / (name + ".so")).write_bytes(archive.read(f"jni/{abi}/{name}.so"))


def stage_project(work):
    here = Path(__file__).resolve().parent
    project = stage_android(here, work)
    stage_engine(project / "engine")
    stage_split(project)
    bridge = project.parent / "ios" / "Sources"
    bridge.mkdir(parents=True)
    for name in ("FSBridge.c", "FSBridge.h", "FSSplit.c", "FSSplit.h"):
        shutil.copy2(here.parent / "ios" / "Sources" / name, bridge / name)
    return project


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--gradle", default="gradle")
    args = p.parse_args()
    gradle = shutil.which(args.gradle)
    if not gradle:
        p.error("Gradle 9.1 is required.")
    # Keep Gradle and NDK intermediates isolated even on ASCII paths.
    with package_work("android-system") as work:
        project = stage_project(work)
        subprocess.run([gradle, "--console=plain", "assembleLocal", "assembleRelease"], cwd=project, check=True)
        output = project / "build/outputs/apk"
        publish_apks(project, [(output / "local", "local"), (output / "release", "unsigned")],
                     "android-system", "system-")


if __name__ == "__main__":
    main()
