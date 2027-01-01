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


def build_main8(project, abis=("arm64-v8a", "x86_64")):
    """x265 3.4 loads libx265_main.so for 8-bit requests from a 10-bit build.

    Build the companion at the same pinned ABI. Do not convert 8-bit sources to
    10-bit or replace FFmpegKit's existing Main 10 path.
    """
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    from tools import collect_android_sources as source
    from package_tools import android_tools
    ndk = android_tools(project).parents[1] / "ndk/27.3.13750724"
    cmake = shutil.which("cmake")
    if not cmake or not shutil.which("ninja"):
        raise RuntimeError("CMake and Ninja are required for the Android x265 Main encoder")
    folder = project / "engine/main8"
    folder.mkdir(exist_ok=True)
    local = os.environ.get("FRAMESHRINK_ENGINE_DIR")
    path = Path(local) / "x265.tar.gz" if local else None
    data = (source.checked(path.read_bytes(), source.REPOS["x265"][3], "x265 3.4")
            if path and path.is_file() else next(iter(source.repo("x265").values())))
    with tarfile.open(fileobj=BytesIO(data), mode="r:gz") as archive:
        archive.extractall(folder, filter="data")
    # CMake 4 removed these legacy behaviours. Modify only the staged recipe.
    script = folder / "x265-3.4/source/CMakeLists.txt"
    script.write_text(script.read_text(encoding="utf8").replace("CMP0025 OLD", "CMP0025 NEW")
                      .replace("CMP0054 OLD", "CMP0054 NEW")
                      .replace("list(APPEND PLATFORM_LIBS pthread)", "# pthread is provided by Android libc"), encoding="utf8")
    (folder / "CMakeLists.txt").write_text(
        "cmake_minimum_required(VERSION 3.16)\nproject(main8 LANGUAGES C CXX)\n"
        "add_subdirectory(x265-3.4/source x265)\n"
        'set_target_properties(x265-shared PROPERTIES OUTPUT_NAME x265_main LIBRARY_OUTPUT_DIRECTORY "${CMAKE_BINARY_DIR}/out")\n',
        encoding="utf8")
    for abi in abis:
        build = folder / abi
        subprocess.run([cmake, "-G", "Ninja", "-S", folder, "-B", build,
                        "-DCMAKE_TOOLCHAIN_FILE=" + (ndk / "build/cmake/android.toolchain.cmake").as_posix(),
                        "-DCMAKE_POLICY_VERSION_MINIMUM=3.5", "-DANDROID_ABI=" + abi, "-DANDROID_PLATFORM=android-29",
                        "-DANDROID_STL=c++_static", "-DANDROID_SUPPORT_FLEXIBLE_PAGE_SIZES=ON",
                        "-DCMAKE_BUILD_TYPE=Release", "-DENABLE_SHARED=ON", "-DENABLE_CLI=OFF",
                        "-DENABLE_ASSEMBLY=OFF", "-DENABLE_PIC=ON", "-DENABLE_LIBNUMA=OFF",
                        "-DHIGH_BIT_DEPTH=OFF", "-DNATIVE_BUILD=OFF", "-DENABLE_HDR10_PLUS=OFF",
                        "-DCMAKE_SHARED_LINKER_FLAGS=-Wl,-z,max-page-size=16384"], check=True)
        subprocess.run([cmake, "--build", build, "--target", "x265-shared", "--parallel", "6"], check=True)
        lib = build / "out/libx265_main.so"
        if b"x265_api_get_192" not in lib.read_bytes():
            raise ValueError("Incompatible x265 Main companion library")
        dest = project / "src/main/jniLibs" / abi
        dest.mkdir(parents=True, exist_ok=True)
        shutil.copy2(lib, dest / lib.name)


def stage_project(work, *, abis=("arm64-v8a", "x86_64")):
    here = Path(__file__).resolve().parent
    project = stage_android(here, work)
    stage_engine(project / "engine")
    stage_split(project)
    build_main8(project, abis)
    bridge = project.parent / "ios" / "Sources"
    bridge.mkdir(parents=True)
    for name in ("FSBridge.c", "FSBridge.h", "FSSplit.c", "FSSplit.h", "FSMerge.c", "FSMerge.h"):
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
