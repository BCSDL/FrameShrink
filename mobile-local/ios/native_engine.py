"""Build an optional, local-only static HEVC Main 10 engine from pinned sources.

Always build inside artifact_cleanup.scratch. These GPL components must never
be linked into the normal IPA or attached to a public release by this helper.
"""
import argparse
import hashlib
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import tarfile
from urllib.request import urlopen

HERE = Path(__file__).resolve().parent
PINNED = {
    "x265_4.1": ("https://download.videolan.org/pub/videolan/x265/x265_4.1.tar.gz",
                 "a31699c6a89806b74b0151e5e6a7df65de4b49050482fe5ebf8a4379d7af8f29"),
    "ffmpeg-8.1.3": ("https://ffmpeg.org/releases/ffmpeg-8.1.3.tar.xz",
                     "7138d28c96d9d3e3af4ee3d8cad72741f8ffb40da90c1112235dea3ecd3178a3"),
}


def sources(folder):
    for name, (url, expected) in PINNED.items():
        archive = folder / (name + ".tar")
        with urlopen(url, timeout=90) as response:
            data = response.read(20 * 1024 * 1024)
        if hashlib.sha256(data).hexdigest() != expected:
            raise ValueError("Unexpected source checksum for " + name)
        archive.write_bytes(data)
        with tarfile.open(archive) as tar:
            tar.extractall(folder, filter="data")
        print("Verified", name, expected, flush=True)


def compile_engine(work, sdk):
    if sdk not in ("iphoneos", "iphonesimulator") or sys.platform != "darwin":
        raise ValueError("Use a Mac with Xcode for iOS builds")
    root = work / "native"
    root.mkdir()
    sources(root)
    prefix = root / "install"
    arm = sdk == "iphoneos" or platform.machine() == "arm64"
    arch = "arm64" if arm else "x86_64"
    target = f"{arch}-apple-ios16.0" + ("-simulator" if sdk == "iphonesimulator" else "")
    sdkroot = subprocess.check_output(["xcrun", "--sdk", sdk, "--show-sdk-path"], text=True).strip()
    jobs = str(min(8, os.cpu_count() or 2))
    xsrc = root / "x265_4.1/source"
    build = root / "x265-build"
    # No shared libraries, command-line tools or host Homebrew libraries.
    subprocess.run([
        "cmake", "-S", xsrc, "-B", build, "-DCMAKE_SYSTEM_NAME=iOS",
        "-DCMAKE_POLICY_VERSION_MINIMUM=3.5", "-DCMAKE_OSX_SYSROOT=" + sdkroot,
        "-DCMAKE_OSX_ARCHITECTURES=" + arch, "-DCMAKE_OSX_DEPLOYMENT_TARGET=16.0",
        "-DCMAKE_BUILD_TYPE=Release", "-DCMAKE_INSTALL_PREFIX=" + str(prefix),
        "-DCMAKE_TRY_COMPILE_TARGET_TYPE=STATIC_LIBRARY", "-DENABLE_CLI=OFF",
        "-DENABLE_SHARED=OFF", "-DENABLE_PIC=ON", "-DHIGH_BIT_DEPTH=ON",
        "-DMAIN12=OFF", "-DENABLE_ASSEMBLY=OFF", "-DENABLE_NEON=OFF",
        "-DENABLE_SVE=OFF", "-DENABLE_SVE2=OFF", "-DENABLE_LIBNUMA=OFF",
        "-DENABLE_LIBVMAF=OFF", "-DENABLE_HDR10_PLUS=OFF",
    ], check=True, cwd=root)
    subprocess.run(["cmake", "--build", build, "--parallel", jobs, "--target", "install"], check=True)
    ff = root / "ffmpeg-8.1.3"
    flags = f"-target {target} -isysroot {sdkroot}"
    env = dict(os.environ, PKG_CONFIG_PATH="", PKG_CONFIG_LIBDIR=str(prefix / "lib/pkgconfig"))
    subprocess.run([
        "./configure", "--prefix=" + str(prefix), "--target-os=darwin",
        "--arch=" + ("aarch64" if arm else arch), "--enable-cross-compile",
        "--cc=clang", "--cxx=clang++", "--sysroot=" + sdkroot,
        "--extra-cflags=" + flags, "--extra-ldflags=" + flags,
        "--extra-libs=-lc++", "--disable-autodetect", "--disable-everything",
        "--disable-shared", "--enable-static", "--enable-pic",
        "--disable-programs", "--disable-doc", "--disable-debug", "--disable-network",
        "--disable-avdevice", "--disable-avfilter", "--disable-swresample", "--disable-swscale",
        "--disable-videotoolbox", "--disable-audiotoolbox", "--disable-x86asm",
        "--enable-gpl", "--enable-libx265", "--enable-encoder=libx265",
        "--enable-decoder=hevc", "--enable-parser=hevc", "--enable-demuxer=mov",
        "--enable-muxer=mp4", "--enable-protocol=file",
    ], cwd=ff, env=env, check=True)
    subprocess.run(["make", "-j" + jobs, "install"], cwd=ff, env=env, check=True)
    for lib in ("avformat", "avcodec", "avutil", "x265"):
        subprocess.run(["xcrun", "lipo", "-verify_arch", arch, prefix / f"lib/lib{lib}.a"], check=True)
    print("Validated native libraries", target, flush=True)
    return prefix


if __name__ == "__main__":
    sys.path.insert(0, str(HERE.parents[1]))
    from tools.artifact_cleanup import scratch

    parser = argparse.ArgumentParser()
    parser.add_argument("--sdk", choices=("iphoneos", "iphonesimulator"), required=True)
    with scratch("ios-native-engine") as work:
        compile_engine(work, parser.parse_args().sdk)
