"""Run end-to-end MKV checks against temporary, uniquely identified Android apps.

Requires a single paired ARM64 Android 10+ device with USB debugging, JDK 21,
SDK 36 / NDK 27.3, Gradle 9.1 and FFmpeg. Never updates the installed app,
changes lock state or accesses an existing document. See benchmark/README.md.
"""
import argparse
from contextlib import contextmanager
from decimal import Decimal
import json
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import sys

import build_probe

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from package import package_work, stage_project
from package_tools import android_tools

APP = "org.frameshrink.systemcodec"


def run(*args, cwd=None, timeout=600):
    result = subprocess.run(list(map(str, args)), cwd=cwd, timeout=timeout, check=False,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if result.returncode:
        raise RuntimeError((result.stderr or result.stdout)[-2000:].decode("utf8", "replace"))
    return result.stdout.decode("utf8", "replace")


def adb(*args):
    return run("adb", *args, timeout=240)


def build_pair(work, gradle, offline, package):
    """Use the real release UI and R8, changing only IDs and test file plumbing."""
    project = stage_project(work)
    test = work / "driver"
    test.mkdir()
    for name in ("ExportBench.java", "FixtureProvider.java", "AndroidManifest.xml"):
        text = (HERE / name).read_text(encoding="utf8").replace(APP, package)
        text = text.replace('APP+".MainActivity"', f'"{APP}.MainActivity"')
        (test / name).write_text(text, encoding="utf8")
    # Keep fixture IPC private even when OEM power policy blocks cross-app
    # providers. Only this test build includes the provider in the tested APP.
    manifest = project / "src/main/AndroidManifest.xml"
    provider = (f'<provider android:name="{package}.bench.FixtureProvider" '
                f'android:authorities="{package}.bench.fixture" android:exported="false" />')
    manifest.write_text(manifest.read_text(encoding="utf8").replace(
        "</application>", provider + "</application>"), encoding="utf8")
    driver = test / "AndroidManifest.xml"
    text = driver.read_text(encoding="utf8")
    driver.write_text(text[:text.index("<provider")] + text[text.index("</application>"):], encoding="utf8")
    shutil.move(test / "FixtureProvider.java", project / "src/main/java/FixtureProvider.java")
    settings = project / "build.gradle"
    text = settings.read_text(encoding="utf8").replace(f"applicationId '{APP}'", f"applicationId '{package}'")
    text = text.replace("minSdk 29", "minSdk 29\n        ndk { abiFilters 'arm64-v8a' }")
    settings.write_text(text, encoding="utf8")
    run(gradle, "--console=plain", *(["--offline"] if offline else []), "assembleLocal", cwd=project)
    apk, = (project / "build/outputs/apk/local").glob("*.apk")
    sdk = android_tools(project).parents[1]
    probe = build_probe.build(test, test, sdk, Path.home() / ".android/debug.keystore")
    for identifier, file in ((package, apk), (package + ".bench", probe)):
        tool = android_tools(project) / ("aapt.exe" if os.name == "nt" else "aapt")
        if not run(tool, "dump", "badging", file).startswith(f"package: name='{identifier}'"):
            raise RuntimeError("Temporary application ID mismatch")
    return apk, probe


@contextmanager
def installation(work, gradle, offline):
    package = APP + ".test" + secrets.token_hex(8)
    apk, probe = build_pair(work, gradle, offline, package)
    if adb("shell", "pm", "list", "packages", package).strip():
        raise RuntimeError("Temporary app already exists")
    owned = []
    try:
        for identifier, file in ((package, apk), (package + ".bench", probe)):
            if "Success" not in adb("install", "-t", file):
                raise RuntimeError("Test installation failed")
            owned.append(identifier)
        yield package
    finally:
        for identifier in reversed(owned):
            if identifier in {package, package + ".bench"}:
                adb("uninstall", identifier)
        if adb("shell", "pm", "list", "packages", package).strip():
            raise RuntimeError("Test apps were not removed")


def make_clip(path, codec, channels):
    cmd = ["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i",
           "testsrc2=size=640x360:rate=30:duration=4"]
    for i in range(6):
        cmd += ["-f", "lavfi", "-i", f"sine=frequency={430+40*i}:sample_rate=48000:duration=4"]
    cmd += ["-map", "0:v"]
    for i in range(6):
        cmd += ["-map", f"{i+1}:a"]
    hdr = codec == "hdr"
    cmd += ["-c:v", "libx264" if codec == "avc" else "libx265", "-pix_fmt", "yuv420p10le" if hdr else "yuv420p",
            "-colorspace", "bt2020nc" if hdr else "bt709", "-color_range", "tv",
            "-color_primaries", "bt2020" if hdr else "bt709", "-color_trc", "smpte2084" if hdr else "bt709",
            "-vf", ("format=yuv420p10le,setparams=range=tv:color_primaries=bt2020:color_trc=smpte2084:colorspace=bt2020nc"
                    if hdr else "setparams=range=tv:color_primaries=bt709:color_trc=bt709:colorspace=bt709"),
            "-preset", "ultrafast", "-crf", "3", "-bf", "0", "-g", "30"]
    if hdr:
        cmd += ["-x265-params", "repeat-headers=1:master-display=G(13250,34500)B(7500,3000)"
                "R(34000,16000)WP(15635,16450)L(10000000,1):max-cll=1000,400"]
    run(*cmd, "-ac", channels, "-c:a", "pcm_f32le", path)


def inspect(path):
    data = json.loads(run("ffprobe", "-v", "error", "-show_streams", "-show_packets",
                          "-show_data_hash", "sha256", "-of", "json", path))
    packets = data["packets"]
    audio = []
    for stream in data["streams"]:
        own = [p for p in packets if p["stream_index"] == stream["index"]]
        if stream["codec_type"] == "video":
            video = ([stream.get(k) for k in ("codec_name", "width", "height", "pix_fmt", "color_transfer",
                                                "color_range", "color_space", "color_primaries")],
                     sorted(p["pts_time"] for p in own))
        else:
            audio.append(([stream.get(k) for k in ("codec_name", "sample_rate", "channels", "bits_per_sample")],
                          [(p["pts_time"], p["data_hash"]) for p in own]))
    size = sum(int(p["size"]) for p in packets if p["codec_type"] == "audio")
    return video, audio, size


def trial(work, package, session, codec, channels, cap, policy, cpu):
    remote = f"/sdcard/Android/data/{package}/files/{session}"
    src, out = work / f"{session}.mkv", work / f"{session}-out.mkv"
    make_clip(src, codec, channels)
    adb("shell", "mkdir", "-p", remote)
    adb("push", src, remote + "/source.mkv")
    result = adb("shell", "am", "instrument", "-w", "-e", "session", session, "-e", "ext", "mkv",
                 "-e", "cap", cap, "-e", "software", cpu, "-e", "audio", policy,
                 "-e", "modes", "off", package + ".bench/.ExportBench")
    if "result=complete" not in result:
        if ("该格式不支持硬件加速" in result or "CPU 软件编解码器不支持" in result
                or "当前系统不能保留 HDR" in result):
            print(session, "unsupported", result.splitlines()[0], flush=True)
            return False
        raise RuntimeError(result[-800:])
    adb("pull", remote + "/out-1.mkv", out)
    run("ffmpeg", "-v", "error", "-xerror", "-i", out, "-map", "0", "-f", "null", "-")
    video, audio, size = inspect(src)
    after, tracks, payload = inspect(out)
    if video != after or len(video[1]) != 120 or out.stat().st_size >= int(Decimal(cap)*1048576):
        raise ValueError(f"{session}: video or size mismatch {video[0]} vs {after[0]}, "
                         f"{len(video[1])} vs {len(after[1])} frames, {out.stat().st_size} bytes")
    if len(tracks) != (1 if policy in (1, 2) else 6):
        raise ValueError(f"{session}: unexpected retained audio count")
    if not policy and audio != tracks:
        raise ValueError(f"{session}: changed audio packets or timing")
    if policy and any(row[0][:3] != ["aac", "48000", channels] for row in tracks):
        raise ValueError(f"{session}: unexpected AAC properties")
    if policy == 3 and payload * src.stat().st_size > size * out.stat().st_size:
        raise ValueError("Audio proportion exceeded")
    print(session, src.stat().st_size, out.stat().st_size, len(tracks), "passed", flush=True)
    return True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--gradle", default="gradle")
    parser.add_argument("--offline", action="store_true")
    opts = parser.parse_args()
    if "arm64-v8a" not in adb("shell", "getprop", "ro.product.cpu.abilist"):
        raise RuntimeError("Select one ARM64 device via ANDROID_SERIAL")
    with package_work("android-mkv") as work, installation(work, opts.gradle, opts.offline) as app:
        result = adb("shell", "am", "instrument", "-w", "-e", "session", "probe",
                     "-e", "modes", "codecs", app + ".bench/.ExportBench")
        if "result=complete" not in result:
            raise RuntimeError(result[-800:])
        print(result, flush=True)
        passed = 0
        for args in [
            ("hevcHardware", "hevc", 8, "36.5", 0, 0), ("avcHardware", "avc", 2, "9.5", 0, 0),
            ("avcSoftware", "avc", 2, "9.5", 0, 1), ("auto", "avc", 2, "1", 1, 1),
            ("proportional", "avc", 2, "2", 3, 1), ("aacHardware", "avc", 2, "1", 1, 0),
            ("hdrHardware", "hdr", 8, "36", 0, 0), ("hdrSoftware", "hdr", 8, "36", 0, 1),
        ]:
            passed += trial(work, app, *args)
        if not passed:
            raise RuntimeError("No supported exports were verified")


if __name__ == "__main__":
    main()
