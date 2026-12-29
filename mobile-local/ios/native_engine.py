"""Build the static mobile codec stack from pinned sources inside scratch."""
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
X264 = "x264-0.164.3108+git31e19f9"
PINNED = {
    X264: ("https://deb.debian.org/debian/pool/main/x/x264/x264_0.164.3108+git31e19f9.orig.tar.gz",
           "41606cb8e788a7f8c4514290646d4ba5c7bc68d9e1ccd1a73f446a90546913eb"),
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
    # Static multilib, following upstream build/linux/multilib.sh. Use the
    # non-exporting 10-bit namespace and let the 8-bit API dispatch both.
    x265 = [
        "cmake", "-S", xsrc, "-B", build, "-DCMAKE_SYSTEM_NAME=iOS",
        "-DCMAKE_POLICY_VERSION_MINIMUM=3.5", "-DCMAKE_OSX_SYSROOT=" + sdkroot,
        "-DCMAKE_OSX_ARCHITECTURES=" + arch, "-DCMAKE_OSX_DEPLOYMENT_TARGET=16.0",
        "-DCMAKE_BUILD_TYPE=Release", "-DCMAKE_INSTALL_PREFIX=" + str(prefix),
        "-DCMAKE_TRY_COMPILE_TARGET_TYPE=STATIC_LIBRARY", "-DENABLE_CLI=OFF",
        "-DENABLE_SHARED=OFF", "-DENABLE_PIC=ON",
        "-DMAIN12=OFF", "-DENABLE_ASSEMBLY=" + neon, "-DENABLE_NEON=" + neon, *asm_flags,
        # x265 disables runtime feature detection on CMAKE_SYSTEM_NAME=iOS.
        # Use baseline arm64 NEON only, including on older iOS 16 devices.
        "-DENABLE_NEON_DOTPROD=OFF", "-DENABLE_NEON_I8MM=OFF",
        "-DENABLE_SVE=OFF", "-DENABLE_SVE2=OFF", "-DENABLE_LIBNUMA=OFF",
        "-DENABLE_LIBVMAF=OFF", "-DENABLE_HDR10_PLUS=OFF",
    ]
    ten = root / "x265-10"
    subprocess.run([*x265[:4], ten, *x265[5:], "-DHIGH_BIT_DEPTH=ON", "-DEXPORT_C_API=OFF"],
                   check=True, cwd=root)
    subprocess.run(["cmake", "--build", ten, "--parallel", jobs, "--target", "x265-static"], check=True)
    subprocess.run([*x265, "-DHIGH_BIT_DEPTH=OFF", "-DEXTRA_LIB=x265_main10.a", "-DLINKED_10BIT=ON"],
                   check=True, cwd=root)
    subprocess.run(["cmake", "--build", build, "--parallel", jobs, "--target", "install"], check=True)
    subprocess.run(["xcrun", "libtool", "-static", "-o", prefix / "lib/libx265.a",
                    build / "libx265.a", ten / "libx265.a"], check=True)
    if device:
        symbols = subprocess.check_output(["xcrun", "nm", "-gU", prefix / "lib/libx265.a"], text=True)
        if not all(sym in symbols for sym in ("x265_dct16_neon", "x265_10bit_dct16_neon", "setupNeonPrimitives")):
            raise RuntimeError("Missing x265 Main 10 arm64 NEON assembly or dispatch")
        print("Verified x265 Main 10 NEON assembly and dispatch", target, flush=True)
    ff = root / "ffmpeg-8.1.3"
    flags = f"-target {target} -isysroot {sdkroot}"
    env = dict(os.environ, PKG_CONFIG_PATH="", PKG_CONFIG_LIBDIR=str(prefix / "lib/pkgconfig"))
    subprocess.run([
        "./configure", "--prefix=" + str(prefix), "--host=" + ("aarch64" if arm else arch) + "-apple-darwin",
        "--enable-static", "--enable-pic", "--disable-cli", "--disable-opencl",
        "--bit-depth=8", "--chroma-format=420", "--extra-cflags=" + flags,
        "--extra-asflags=" + flags, "--extra-ldflags=" + flags,
        *([] if arm else ["--disable-asm"]),
    ], cwd=root / X264, env=dict(env, CC="clang"), check=True)
    subprocess.run(["make", "-j" + jobs, "install"], cwd=root / X264, env=env, check=True)
    subprocess.run([
        "./configure", "--prefix=" + str(prefix), "--target-os=darwin",
        "--arch=" + ("aarch64" if arm else arch), "--enable-cross-compile",
        "--cc=clang", "--cxx=clang++", "--sysroot=" + sdkroot,
        "--extra-cflags=" + flags, "--extra-ldflags=" + flags,
        "--extra-libs=-lc++", "--disable-autodetect", "--disable-everything",
        "--disable-shared", "--enable-static", "--enable-pic",
        "--disable-programs", "--disable-doc", "--disable-debug", "--disable-network",
        "--disable-avdevice", "--disable-avfilter", "--enable-swresample", "--disable-swscale",
        "--disable-videotoolbox", "--disable-audiotoolbox", "--disable-x86asm",
        "--enable-gpl", "--enable-libx265", "--enable-libx264",
        "--enable-encoder=libx264,libx265,aac,ac3,eac3,alac,flac",
        "--enable-decoder=h264,hevc,vp8,vp9,av1,aac,aac_latm,ac3,eac3,alac,flac,opus,vorbis,"
        "mp3float,mp2float,dca,truehd,mlp,wavpack,ape,pcm_f32le,pcm_f32be,pcm_s16le,pcm_s16be,pcm_s24le,"
        "pcm_s24be,pcm_s32le,pcm_s32be,pcm_f64le,pcm_f64be,pcm_u8,movtext,subrip,ass,webvtt",
        "--enable-parsers", "--enable-bsfs", "--enable-demuxer=mov,matroska",
        "--enable-muxer=mp4,mov,ipod,matroska,webm", "--enable-protocol=file",
    ], cwd=ff, env=env, check=True)
    subprocess.run(["make", "-j" + jobs, "install"], cwd=ff, env=env, check=True)
    for lib in ("avformat", "avcodec", "avutil", "swresample", "x265", "x264"):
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
        OTHER_LDFLAGS: "$(inherited) -lavformat -lavcodec -lswresample -lavutil -lx264 -lx265 -lc++"
""".rstrip()), encoding="utf-8")
    for src, dest in (("ffmpeg-8.1.3/COPYING.GPLv2", "FFmpeg-GPLv2.txt"),
                      (X264 + "/COPYING", "x264-COPYING.txt"),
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
    # A short last IDR group changes the slice's rounded average rate. All
    # chunks must still agree on the stream parameters and frame timestamps.
    subprocess.run(["ffmpeg", "-n", "-v", "error", "-f", "lavfi", "-i",
                    "testsrc2=size=320x180:rate=30:duration=4.5", "-an",
                    "-c:v", "libx265", "-pix_fmt", "yuv420p10le", "-preset", "ultrafast",
                    "-color_trc", "smpte2084", "-color_primaries", "bt2020", "-colorspace", "bt2020nc",
                    "-x265-params", "keyint=60:open-gop=0:bframes=3:b-adapt=0:scenecut=0:pools=2:"
                    "repeat-headers=1:log-level=error:colorprim=9:transfer=16:colormatrix=9:range=limited:"
                    "master-display=G(13250,34500)B(7500,3000)R(34000,16000)WP(15635,16450)L(10000000,1):"
                    "max-cll=1000,400", "Fixtures/rounded-hdr.mkv"], cwd=project, check=True)
    # Silent fixtures exercise the actual demuxers, decoder layouts and
    # containers, including different movie/track clocks and AAC priming.
    base = ["ffmpeg", "-n", "-v", "error", "-f", "lavfi", "-i",
            "testsrc2=size=320x180:rate=30:duration=2", "-f", "lavfi", "-i",
            "anullsrc=channel_layout=5.1:sample_rate=48000:duration=2"]
    subprocess.run([*base, "-c:v", "libx265", "-tag:v", "hvc1", "-pix_fmt", "yuv420p",
                    "-preset", "ultrafast", "-x265-params", "pools=2:log-level=error",
                    "-c:a", "pcm_s16le", "Fixtures/main8.mov"], cwd=project, check=True)
    subprocess.run(["ffmpeg", "-n", "-v", "error", "-f", "lavfi", "-i",
                    "anullsrc=channel_layout=stereo:sample_rate=48000:duration=2",
                    "-c:a", "pcm_s24le", "Fixtures/stereo24.mov"], cwd=project, check=True)
    subprocess.run(["ffmpeg", "-n", "-v", "error", "-i", "Fixtures/main8.mov", "-map", "0:v",
                    "-map", "0:a", "-map", "0:a", "-map", "0:a", "-c:v", "copy",
                    "-c:a:0", "flac", "-c:a:1", "ac3", "-c:a:2", "aac", "Fixtures/audio6.mkv"],
                   cwd=project, check=True)


if __name__ == "__main__":
    sys.path.insert(0, str(HERE.parents[1]))
    from tools.artifact_cleanup import scratch

    parser = argparse.ArgumentParser()
    parser.add_argument("--sdk", choices=("iphoneos", "iphonesimulator"), required=True)
    with scratch("ios-native-engine") as work:
        compile_engine(work, parser.parse_args().sdk)
