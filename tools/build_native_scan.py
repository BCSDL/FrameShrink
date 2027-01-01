"""Build or smoke-test the optional C++17 streaming packet reader.

python -B -m tools.build_native_scan --check-only
python -B -m tools.build_native_scan --cxx C:/msys64/ucrt64/bin/g++.exe

The default destination is bin/frameshrink-scan[.exe]. Only use with compatible
FFmpeg development libraries and runtime shared libraries on the loader path.
Set FRAMESHRINK_NATIVE_SCAN to an absolute path for an alternate installation
or to 0 to force FFprobe. Only --portable downloads checksum-pinned sources
and Windows build tools into the temporary build workspace.
"""
from __future__ import annotations

import argparse
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile

from compressor.native_scan import DIRECTORY, NAME
from tools.artifact_cleanup import ROOT, scratch

SOURCE = ROOT / "compressor/native/packet_scan.cpp"


def compiler(cxx=None):
    requested = cxx or os.environ.get("CXX")
    if requested:
        return shutil.which(requested)
    if os.name == "nt" and Path("C:/msys64/ucrt64/bin/g++.exe").is_file():
        return "C:/msys64/ucrt64/bin/g++.exe"
    return shutil.which("c++") or shutil.which("g++")


def build(work: Path, cxx=None, *, source=SOURCE, output=NAME):
    selected = compiler(cxx)
    if not selected:
        raise RuntimeError("需要支持 C++17 的编译器，请用 --cxx 指定路径。")
    cc = Path(selected).absolute()
    env = dict(os.environ, PATH=str(cc.parent) + os.pathsep + os.environ["PATH"],
               TMPDIR=str(work), TEMP=str(work), TMP=str(work))
    flags = ["-lavformat", "-lavcodec", "-lavutil"]
    pkg = shutil.which("pkg-config", path=env["PATH"])
    if pkg and os.name != "nt":
        info = subprocess.run([pkg, "--libs", "--cflags", "libavformat", "libavcodec", "libavutil"],
                              capture_output=True, text=True, timeout=15, env=env)
        if not info.returncode:
            flags = shlex.split(info.stdout)
    if os.name == "nt":
        flags += ["-municode"] if source == SOURCE else []
    binary = work / output
    # GCC canonicalizes even relative paths for as/ld. Stage private inputs
    # in a separate lease when the checkout is on a different code page.
    args = [cc, "-std=c++17", "-O3", "-Wall", "-Wextra"]
    if os.name == "nt" and not (str(work) + str(source)).isascii():
        with scratch("native-compile", base=Path(tempfile.gettempdir()) / "FrameShrink") as local:
            for file in {source, SOURCE, SOURCE.with_name("merge_verify.h")}:
                shutil.copy2(file, local / file.name)
            tmp = dict(env, TMPDIR=str(local), TEMP=str(local), TMP=str(local))
            subprocess.run([*args, "-I.", source.name, "-o", NAME, *flags],
                           env=tmp, cwd=local, check=True, timeout=120)
            shutil.copy2(local / NAME, binary)
    else:
        subprocess.run([*args, "-I", SOURCE.parent, source, "-o", binary, *flags],
                       env=env, cwd=work, check=True, timeout=120)
    return binary, env



# Same verified upstream source used by the iOS build. There are no external
# codec dependencies and no GPL options in this optional reader build.
FFMPEG = "ffmpeg-8.1.3"
FFMPEG_SHA256 = "7138d28c96d9d3e3af4ee3d8cad72741f8ffb40da90c1112235dea3ecd3178a3"
# GNU make and cmp, if absent, are unpacked inside scratch for MSYS2 only.
# SHA256 values from the MSYS2 x86_64 package index. Never run pacman/install.
MSYS_TOOLS = (
    ("make-4.4.1-2-x86_64.pkg.tar.zst", "2408af61717dae87b00c855b132769a125c708907fc94a46bb16dae076113e5c"),
    ("diffutils-3.12-1-x86_64.pkg.tar.zst", "7902c8ce3d4dd69a0f5e98dc9d5c83c17b23314ba486169db57ef6e2835ce3b6"),
)


def fetch(target, url, digest, archive=None):
    import hashlib
    from urllib.request import urlopen

    with archive.open("rb") if archive else urlopen(url, timeout=90) as source:
        if not archive and not source.geturl().startswith("https://"):
            raise ValueError("Expected HTTPS archive")
        data = source.read(20 * 1024 * 1024)
    if hashlib.sha256(data).hexdigest() != digest:
        raise ValueError(f"SHA-256 mismatch for {target.name}")
    target.write_bytes(data)


def gcc_notices(notices):
    # Older MSYS2 grouped runtime files under gcc-libs. Split runtime
    # packages also ship the pair under gcc or the compiler runtime name.
    for subdir in ("gcc-libs", "gcc", "cc-libs", "libgcc", "libstdc++"):
        names = (subdir + "/COPYING3", subdir + "/COPYING.RUNTIME")
        if all((notices / name).is_file() and (notices / name).stat().st_size for name in names):
            return names
    raise FileNotFoundError(f"Missing GCC GPL and runtime exception under {notices}")


def _msys_tools(work, compiler_bin, env):
    usr = compiler_bin.parents[1] / "usr/bin"
    shell = usr / "bash.exe"
    if not shell.is_file() or compiler_bin.parent.name != "ucrt64":
        raise RuntimeError("Windows native bundles require MSYS2/UCRT64 GCC and bash.")
    tools = work / "usr/bin"
    env.update(PATH=os.pathsep.join(map(str, [compiler_bin, usr, tools,
                                               Path(os.environ["SystemRoot"]) / "System32"])),
               MSYSTEM="UCRT64", CHERE_INVOKING="1")
    for (name, digest), command in zip(MSYS_TOOLS, ["make", "cmp"]):
        if not (usr / (command + ".exe")).is_file():
            fetch(work / name, "https://repo.msys2.org/msys/x86_64/" + name, digest)
            subprocess.run([usr / "tar.exe", "-xf", name, "usr/bin/"], env=env, cwd=work,
                           check=True, timeout=30)
    # The strict verifier actually decodes every frame. Keep FFmpeg's x86 SIMD
    # implementations, using a build-only assembler inside the same scratch.
    if not shutil.which("nasm", path=env["PATH"]):
        name = "mingw-w64-ucrt-x86_64-nasm-3.02-1-any.pkg.tar.zst"
        fetch(work / name, "https://repo.msys2.org/mingw/ucrt64/" + name,
              "e60cf678bedee3d6c9a9264f8dec5897520e5ff7e3ae80c2b90b2628c5f51d58")
        subprocess.run([usr / "tar.exe", "-xf", name, "ucrt64/bin/nasm.exe"], env=env,
                       cwd=work, check=True, timeout=30)
        env["PATH"] += os.pathsep + str(work / "ucrt64/bin")
    return shell


def _build_portable(work, stage, cxx=None, archive=None):
    import tarfile

    if sys.platform not in {"win32", "darwin", "linux"}:
        raise ValueError("Unsupported native reader platform.")
    selected = compiler(cxx)
    if not selected:
        raise RuntimeError("No C++ compiler")
    cc = Path(selected).absolute()
    env = dict(os.environ, TMPDIR=str(work), TMP=str(work), TEMP=str(work),
               LANG="C", LC_ALL="C")
    windows = os.name == "nt"
    shell = _msys_tools(work, cc.parent, env) if windows else "/bin/bash"
    source = work / (FFMPEG + ".tar.xz")
    fetch(source, f"https://ffmpeg.org/releases/{source.name}", FFMPEG_SHA256, archive)
    with tarfile.open(source) as tar:
        tar.extractall(work, filter="data")
    ff = work / FFMPEG
    flags = [
        "--disable-autodetect", "--disable-everything", "--disable-static", "--enable-shared",
        "--disable-programs", "--disable-doc", "--disable-network", "--disable-debug",
        "--disable-avdevice", "--disable-avfilter", "--disable-swresample", "--disable-swscale",
        "--enable-protocol=file", "--enable-parsers",
        "--enable-demuxer=mov,matroska,hevc,h264,avi,mpegts,mpegps,ogg,flv",
        "--enable-decoder=h264,hevc,vp8,vp9,av1,aac,aac_latm,ac3,eac3,alac,flac,opus,vorbis,mp3float,"
        "mp2float,dca,truehd,mlp,pcm_f32le,pcm_f32be,pcm_s16le,pcm_s16be,pcm_s24le,pcm_s24be,"
        "pcm_s32le,pcm_s32be,pcm_f64le,pcm_f64be,pcm_u8,movtext,subrip,ass,webvtt,ffv1",
    ]
    if windows:
        flags.extend(["--target-os=mingw32", "--cc=gcc", "--extra-ldflags=-static-libgcc"])
    elif sys.platform == "darwin":
        flags.extend(["--cc=clang", "--install-name-dir=@loader_path"])
        if not shutil.which("nasm"):
            flags.append("--disable-x86asm")
    elif not shutil.which("nasm"):
        flags.append("--disable-x86asm")
    jobs = str(min(10, os.cpu_count() or 2))
    # Relative paths inside the extracted tree keep GNU make free from shell
    # quoting problems when the checkout path contains spaces or Chinese.
    print("Building the optional packet reader with", FFMPEG, flush=True)
    subprocess.run([shell, "./configure", "--prefix=../runtime", *flags], cwd=ff,
                   env=env, check=True, timeout=1200)
    subprocess.run([shell, "-c", "make -j" + jobs + " install"], cwd=ff,
                   env=env, check=True, timeout=1800)
    runtime = work / "runtime"
    stage.mkdir()
    binary = stage / NAME
    linker = ["-L", runtime / "lib", "-lavformat", "-lavcodec", "-lavutil"]
    if windows:
        linker += ["-municode", "-static-libgcc", "-static-libstdc++", "-Wl,-Bstatic", "-lstdc++", "-lwinpthread",
                   "-Wl,-Bdynamic", "-s"]
    elif sys.platform == "linux":
        # DT_RPATH also resolves the reader's indirect libav* dependencies.
        linker += ["-Wl,--disable-new-dtags,-rpath,$ORIGIN", "-Wl,-rpath-link," + str(runtime / "lib")]
    subprocess.run([cc, "-std=c++17", "-O3", "-Wall", "-Wextra", "-I", runtime / "include",
                    SOURCE, "-o", binary, *linker], env=env, cwd=work, check=True, timeout=120)
    for name, abi in (("avformat", 62), ("avcodec", 62), ("avutil", 60)):
        library = (runtime / "bin" / f"{name}-{abi}.dll" if windows else
                   runtime / "lib" / (f"lib{name}.so.{abi}" if sys.platform == "linux"
                                      else f"lib{name}.{abi}.dylib"))
        shutil.copy2(library, stage / library.name)
    for file in [source, ff / "COPYING.LGPLv2.1", SOURCE, SOURCE.with_name("merge_verify.h"),
                 ROOT / "LICENSE", Path(__file__)]:
        shutil.copy2(file, stage / file.name)
    if windows:
        # libavutil imports POSIX synchronization even with native W32 threads.
        shutil.copy2(cc.parent / "libwinpthread-1.dll", stage / "libwinpthread-1.dll")
        notices = cc.parent.parent / "share/licenses"
        with (stage / "mingw-notices.txt").open("w", encoding="utf8") as parts:
            for name in ("winpthreads/COPYING", "crt/COPYING", "crt/COPYING.MinGW-w64.txt",
                         "crt/COPYING.MinGW-w64-runtime.txt", *gcc_notices(notices)):
                parts.write(name + "\n" + (notices / name).read_text("utf8") + "\n")
    (stage / "NOTICE.txt").write_text(
        f"FrameShrink packet reader (MIT) uses shared, unmodified FFmpeg 8.1.3 (LGPL 2.1+).\n"
        f"Source: https://ffmpeg.org/releases/{source.name}\nSHA-256: {FFMPEG_SHA256}\n"
        "This package includes FFmpeg source, license text, packet_scan.cpp and the build recipe.\n"
        "Configuration: ./configure --prefix=../runtime " + " ".join(flags) + "\n"
        "Rebuild from the FrameShrink source using python -m tools.build_native_scan --portable.\n"
        "The shared libraries are replaceable. Provided without warranty.\n", encoding="utf8")
    return binary


def smoke(binary, work, env=None):
    clip = work / "测试 文件.mkv"
    subprocess.run(["ffmpeg", "-hide_banner", "-nostdin", "-v", "error", "-n", "-f", "lavfi",
                    "-i", "testsrc2=size=128x72:rate=24:duration=1", "-c:v", "ffv1", clip],
                   cwd=work, check=True, timeout=30)
    if env is None:
        env = dict(os.environ)
        if os.name == "nt":
            env["PATH"] = str(Path(os.environ["SystemRoot"]) / "System32")
    rows = subprocess.check_output([binary, clip], cwd=binary.parent, env=env, timeout=30).splitlines()
    if len(rows) != 24 or not all(row.startswith(b"0|") and row.count(b"|") >= 4 for row in rows):
        raise RuntimeError("原生扫描器样片检查失败。")
    print("24 帧原生扫描检查通过。")


def portable(work, cxx=None, archive=None):
    stage = work / DIRECTORY
    if os.name == "nt" and not str(work).isascii():
        with scratch("native-toolchain", base=Path(tempfile.gettempdir()) / "FrameShrink") as local:
            _build_portable(local, local / DIRECTORY, cxx, archive)
            shutil.copytree(local / DIRECTORY, stage)
        binary = stage / NAME
    else:
        binary = _build_portable(work, stage, cxx, archive)
    smoke(binary, work)
    return stage


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cxx")
    parser.add_argument("--check-only", action="store_true")
    parser.add_argument("--portable", action="store_true")
    parser.add_argument("--source-archive", type=Path, help="Verified FFmpeg source archive for --portable")
    parser.add_argument("--output", type=Path, help="New file, or new directory with --portable")
    args = parser.parse_args()
    with scratch("native-scan") as work:
        if args.portable:
            stage = portable(work, args.cxx, args.source_archive)
            dest = (args.output or ROOT / DIRECTORY).absolute()
        else:
            binary, env = build(work, args.cxx)
            smoke(binary, work, env)
            dest = (args.output or ROOT / "bin" / NAME).absolute()
        if args.check_only:
            return
        dest.parent.mkdir(parents=True, exist_ok=True)
        if dest.exists() or dest.is_symlink():
            raise FileExistsError(f"目标已存在，请用 --output 选择新路径：{dest}")
        if args.portable:
            shutil.copytree(stage, dest)
        else:
            with binary.open("rb") as src, dest.open("xb") as out:
                shutil.copyfileobj(src, out)
            shutil.copymode(binary, dest)
        print(dest)


if __name__ == "__main__":
    main()
