"""Build the static HEVC Main 10 engine from pinned sources inside scratch."""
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
    device = sdk == "iphoneos"
    # x265 4.1 invokes clang++ directly for .S files, bypassing the iOS
    # toolchain flags. Otherwise an arm64 Mac emits macOS objects that pass
    # lipo's arch check. ASM_FLAGS is a CMake list, not a shell command.
    asm_flags = [f"-DASM_FLAGS:STRING=-target;{target};-isysroot;{sdkroot}"] if device else []
    neon = "ON" if device else "OFF"
    # No shared libraries, command-line tools or host Homebrew libraries.
    subprocess.run([
        "cmake", "-S", xsrc, "-B", build, "-DCMAKE_SYSTEM_NAME=iOS",
        "-DCMAKE_POLICY_VERSION_MINIMUM=3.5", "-DCMAKE_OSX_SYSROOT=" + sdkroot,
        "-DCMAKE_OSX_ARCHITECTURES=" + arch, "-DCMAKE_OSX_DEPLOYMENT_TARGET=16.0",
        "-DCMAKE_BUILD_TYPE=Release", "-DCMAKE_INSTALL_PREFIX=" + str(prefix),
        "-DCMAKE_TRY_COMPILE_TARGET_TYPE=STATIC_LIBRARY", "-DENABLE_CLI=OFF",
        "-DENABLE_SHARED=OFF", "-DENABLE_PIC=ON", "-DHIGH_BIT_DEPTH=ON",
        "-DMAIN12=OFF", "-DENABLE_ASSEMBLY=" + neon, "-DENABLE_NEON=" + neon, *asm_flags,
        # x265 disables runtime feature detection on CMAKE_SYSTEM_NAME=iOS.
        # Use baseline arm64 NEON only, including on older iOS 16 devices.
        "-DENABLE_NEON_DOTPROD=OFF", "-DENABLE_NEON_I8MM=OFF",
        "-DENABLE_SVE=OFF", "-DENABLE_SVE2=OFF", "-DENABLE_LIBNUMA=OFF",
        "-DENABLE_LIBVMAF=OFF", "-DENABLE_HDR10_PLUS=OFF",
    ], check=True, cwd=root)
    subprocess.run(["cmake", "--build", build, "--parallel", jobs, "--target", "install"], check=True)
    if device:
        symbols = subprocess.check_output(["xcrun", "nm", "-gU", prefix / "lib/libx265.a"], text=True)
        if "_x265_dct16_neon" not in symbols or "setupNeonPrimitives" not in symbols:
            raise RuntimeError("Missing x265 Main 10 arm64 NEON assembly or dispatch")
        print("Verified x265 Main 10 NEON assembly and dispatch", target, flush=True)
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
        subprocess.run(["xcrun", "lipo", prefix / f"lib/lib{lib}.a", "-verify_arch", arch], check=True)
    print("Validated native libraries", target, flush=True)
    return prefix


def prepare(work, project, sdk):
    """Enable the engine only on a disposable copy of the app target."""
    if project.resolve() != (work / "mobile-local/ios").resolve() or project.resolve() == HERE:
        raise ValueError("Engine builds require an isolated iOS project")
    compile_engine(work, sdk)
    spec = project / "project.yml"
    data = spec.read_text(encoding="utf-8")
    anchor = "        SWIFT_OBJC_BRIDGING_HEADER: Sources/FSAppBridge.h"
    if data.count(anchor) != 1:
        raise ValueError("Unexpected XcodeGen app settings")
    spec.write_text(data.replace(anchor, anchor + """
        SWIFT_ACTIVE_COMPILATION_CONDITIONS: "$(inherited) FSR_NATIVE_ENGINE"
        GCC_PREPROCESSOR_DEFINITIONS: "$(inherited) FSR_NATIVE_ENGINE=1"
        HEADER_SEARCH_PATHS: ['$(inherited)', '$(SRCROOT)/../../native/install/include']
        LIBRARY_SEARCH_PATHS: ['$(inherited)', '$(SRCROOT)/../../native/install/lib']
        OTHER_LDFLAGS: "$(inherited) -lavformat -lavcodec -lavutil -lx265 -lc++"
""".rstrip()), encoding="utf-8")
    for src, dest in (("ffmpeg-8.1.3/COPYING.GPLv2", "FFmpeg-GPLv2.txt"),
                      ("x265_4.1/COPYING", "x265-COPYING.txt")):
        shutil.copyfile(work / "native" / src, project / "Sources" / dest)
    shutil.copyfile(HERE / "ENGINE-NOTICE.txt", project / "Sources/ENGINE-NOTICE.txt")


def make_fixture(project):
    command = ["ffmpeg", "-n", "-v", "error", "-f", "lavfi", "-i",
               "testsrc2=size=640x360:rate=30:duration=4"]
    # Distinct tones make accidental reordering and duplication observable.
    for index in range(6):
        command += ["-f", "lavfi", "-i", f"sine=frequency={430 + 40*index}:sample_rate=48000:duration=4"]
    for index in range(7):
        command += ["-map", str(index)]
    command += ["-c:v", "libx265", "-pix_fmt", "yuv420p10le", "-preset", "ultrafast", "-crf", "3",
                "-bf", "3", "-color_range", "tv", "-color_trc", "smpte2084", "-colorspace", "bt2020nc",
                "-color_primaries", "bt2020", "-vf", "format=yuv420p10le,setparams=range=tv:"
                "color_primaries=bt2020:color_trc=smpte2084:colorspace=bt2020nc",
                "-x265-params", "bframes=3:b-adapt=0:pools=2:repeat-headers=1:log-level=error:"
                "colorprim=9:transfer=16:colormatrix=9:range=limited:"
                "master-display=G(13250,34500)B(7500,3000)R(34000,16000)WP(15635,16450)L(10000000,1):"
                "max-cll=1000,400", "-c:a", "pcm_f32le", "-ar", "48000", "-ac", "8", "Fixtures/six-hdr.mkv"]
    subprocess.run(command, cwd=project, check=True)


if __name__ == "__main__":
    sys.path.insert(0, str(HERE.parents[1]))
    from tools.artifact_cleanup import scratch

    parser = argparse.ArgumentParser()
    parser.add_argument("--sdk", choices=("iphoneos", "iphonesimulator"), required=True)
    with scratch("ios-native-engine") as work:
        compile_engine(work, parser.parse_args().sdk)
