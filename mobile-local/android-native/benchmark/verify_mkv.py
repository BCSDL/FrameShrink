"""Run end-to-end MKV checks against temporary, uniquely identified Android apps.

Requires a single paired ARM64 Android 10+ device with USB debugging, JDK 21,
SDK 36 / NDK 27.3, Gradle 9.1 and FFmpeg. Never updates the installed app,
changes lock state or accesses an existing document. See benchmark/README.md.

--native-engine requires an actual CPU HEVC Main 10 export with the bundled
engine. Add --hdr-only for just the initial four-second HDR10 smoke test.
"""
import argparse
from contextlib import contextmanager
from decimal import Decimal
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import sys

import build_probe

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[2]))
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


def build_pair(work, gradle, offline, package, upgrade=False):
    """Use the real release UI and R8, changing only IDs and test file plumbing."""
    project = stage_project(work, abis=("arm64-v8a",))
    test = work / "driver"
    test.mkdir()
    for name in ("ExportBench.java", "FixtureProvider.java", "AndroidManifest.xml"):
        text = (HERE / name).read_text(encoding="utf8").replace(APP, package)
        text = text.replace('APP+".MainActivity"', f'"{APP}.MainActivity"')
        (test / name).write_text(text, encoding="utf8")
    if upgrade:
        # Compile the real update checks into the temporary driver so the legacy
        # app can validate its prospective replacement before the ADB upgrade.
        src = project / "src/main/java/org/frameshrink/systemcodec"
        for java in [src / "ReleaseApk.java", src / "PendingExport.java", HERE / "updates/UpdateTest.java"]:
            content = java.read_text(encoding="utf8").replace(f"package {APP};", f"package {package}.bench;")
            (test / java.name).write_text(content, encoding="utf8")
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
    flags = ["--offline"] if offline else []
    if upgrade:
        # The public pre-updater development revision already supports MKV
        # hardware resume. Use its real Java code, never the installed profile.
        baseline = "841f4fc9c28d1932253166c4bce2421f8f9c612a"
        files = ["VERSION", "src/main/AndroidManifest.xml"]
        source = project / "src/main/java/org/frameshrink/systemcodec"
        files += [p.relative_to(project).as_posix() for p in source.glob("*.java")]
        original = {project / f: (project / f).read_bytes() for f in files}
        for f in files:
            if Path(f).name in {"ReleaseApk.java","UpdatePanel.java","UpdateFiles.java"}:
                (project / f).unlink()
                continue
            data = subprocess.check_output(["git","show",baseline + ":mobile-local/android-native/" + f],cwd=HERE)
            if f.endswith(".xml"):
                data=data.replace(b"</application>",provider.encode()+b"</application>")
            (project / f).write_bytes(data)
        run(gradle, "--console=plain", *flags, "assembleLocal", cwd=project)
        previous, = (project / "build/outputs/apk/local").glob("*.apk")
        shutil.copyfile(previous,work / "previous.apk")
        for file,data in original.items():
            file.write_bytes(data)
    run(gradle, "--console=plain", *flags, "assembleLocal", cwd=project)
    apk, = (project / "build/outputs/apk/local").glob("*.apk")
    sdk = android_tools(project).parents[1]
    probe = build_probe.build(test, test, sdk, Path.home() / ".android/debug.keystore")
    for identifier, file in ((package, apk), (package + ".bench", probe)):
        tool = android_tools(project) / ("aapt.exe" if os.name == "nt" else "aapt")
        if not run(tool, "dump", "badging", file).startswith(f"package: name='{identifier}'"):
            raise RuntimeError("Temporary application ID mismatch")
    return apk, probe


@contextmanager
def installation(work, gradle, offline, upgrade=False):
    package = APP + ".test" + secrets.token_hex(8)
    apk, probe = build_pair(work, gradle, offline, package, upgrade)
    if upgrade:
        shutil.copyfile(apk,work / "upgrade.apk")
        apk = work / "previous.apk"
        tool = android_tools(work / "mobile-local/android-native") / ("aapt.exe" if os.name=="nt" else "aapt")
        info = run(tool,"dump","badging",apk)
        if not info.startswith(f"package: name='{package}'") or "versionCode='2014'" not in info:
            raise RuntimeError("Unexpected prior release identity")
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


def make_clip(path, codec, channels, *, bframes=False, hd=False):
    cmd = ["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i",
           "testsrc2=size=" + ("1920x1080" if hd else "640x360") + ":rate=30:duration=4"]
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
            "-preset", "ultrafast", "-crf", "3", "-bf", "3" if bframes else "0", "-g", "30"]
    if hdr:
        cmd += ["-x265-params", "repeat-headers=1:master-display=G(13250,34500)B(7500,3000)"
                "R(34000,16000)WP(15635,16450)L(10000000,1):max-cll=1000,400"]
        if bframes:
            cmd[-1] += ":bframes=3:b-adapt=0"
    run(*cmd, "-ac", channels, "-c:a", "pcm_f32le", path)
    if bframes:
        pts = run("ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "packet=pts",
                  "-of", "csv=p=0", path)
        stamps = [int(t) for t in pts.splitlines() if t]
        if stamps == sorted(stamps):
            raise ValueError("The B-frame fixture did not exercise presentation reordering")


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


def engine_evidence(events, session, codec, cpu, output_size):
    """Require an actual re-encode and identify its path from the completed app export."""
    end, = [e for e in events if e["event"] == "end" and e["trial"] == 1]
    ui = end["ui"]
    if events[-1]["event"] != "complete" or "校验通过" not in ui:
        raise ValueError(f"{session}: incomplete device receipt")
    if not cpu and ("系统标记为硬件" not in ui or "libx265" in ui):
        raise ValueError(f"{session}: expected hardware encoding, got {ui}")
    if cpu and ("系统标记为硬件" in ui or (codec == "hdr" and "libx265" not in ui)):
        raise ValueError(f"{session}: unexpected CPU path, got {ui}")
    # The OS log ring may wrap before the driver reads it. Match the actual
    # on-screen receipt to the file copied back, including first-attempt size.
    receipt = re.search(r"校验通过 · ([\d,]+) 字节 · (\d+\.\d{3}) 秒 · (\d+) 轮", ui)
    if not receipt:
        raise ValueError(f"{session}: no completed compression receipt")
    size = int(receipt[1].replace(",", ""))
    attempts, seconds = int(receipt[3]), Decimal(receipt[2])
    first = re.search(r"首轮 ([\d,]+) 字节", ui)
    first_size = int(first[1].replace(",", "")) if first else size
    if (size != output_size or seconds <= 0 or not 1 <= attempts <= 3 or first_size <= 0
            or (attempts > 1) != bool(first)):
        raise ValueError(f"{session}: inconsistent attempts, output size or elapsed time")
    print(session, ui.splitlines()[0], f"{seconds}s", f"attempts={attempts}",
          f"first_bytes={first_size}", f"output_bytes={size}", flush=True)


def trial(work, package, session, codec, channels, cap, policy, cpu, *, native_engine=False, bframes=False, hd=False):
    remote = f"/sdcard/Android/data/{package}/files/{session}"
    src, out = work / f"{session}.mkv", work / f"{session}-out.mkv"
    make_clip(src, codec, channels, bframes=bframes, hd=hd)
    limit = int(Decimal(cap) * 1048576)
    if native_engine and src.stat().st_size <= limit:
        raise ValueError(f"{session}: sample too small to exercise the encoder")
    adb("shell", "mkdir", "-p", remote)
    adb("push", src, remote + "/source.mkv")
    result = adb("shell", "am", "instrument", "-w", "-e", "session", session, "-e", "ext", "mkv",
                 "-e", "cap", cap, "-e", "software", cpu, "-e", "audio", policy,
                 "-e", "modes", "off", package + ".bench/.ExportBench")
    if "result=complete" not in result:
        if ("该格式不支持硬件加速" in result or "CPU 软件编解码器不支持" in result
                or "当前系统不能保留 HDR" in result):
            if native_engine and cpu and codec == "hdr":
                raise RuntimeError(f"{session}: required native HEVC Main 10 export failed: {result[-800:]}")
            print(session, "unsupported", result.splitlines()[0], flush=True)
            return False
        raise RuntimeError(result[-800:])
    adb("pull", remote + "/out-1.mkv", out)
    if native_engine:
        events = adb("exec-out", "cat", remote + "/events.jsonl")
        engine_evidence([json.loads(line) for line in events.splitlines()], session, codec, cpu, out.stat().st_size)
        if codec == "hdr":
            from tools.iphone_obs_trial import audit_pair
            report = audit_pair(src, out, limit)
            result = report["output"]
            tracks = result["audio"]
            if (not report["strict_match"] or result["video"]["decoded_frames"] != 120 or
                    any(a["channels"] != channels or a["sample_rate"] != "48000" for a in tracks)):
                raise ValueError(f"{session}: HDR10 / timeline / audio mismatch: {report['checks']}")
            print(session, f"source_bytes={src.stat().st_size}", f"limit_bytes={limit}",
                  "120 frames, HDR10 static metadata at 5 points, 6 x 8-channel PCM f32,",
                  sum(a["packets"]["count"] for a in tracks), "audio packets passed", flush=True)
            return True
    run("ffmpeg", "-v", "error", "-xerror", "-i", out, "-map", "0", "-f", "null", "-")
    video, audio, size = inspect(src)
    after, tracks, payload = inspect(out)
    if video != after or len(video[1]) != 120 or out.stat().st_size >= limit:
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


def checkpoint_trial(work, package, upgrade=False):
    """Cancel after a verified hardware segment, relaunch and exercise a refused destination."""
    source = work / "resume-source.mkv"
    result = work / "resume-output.mkv"
    run("ffmpeg", "-v", "error", "-nostdin", "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=25:duration=125",
        "-f", "lavfi", "-i", "sine=f=470:r=48000:d=125", "-c:v", "libx264", "-crf", "14", "-g", "25",
        "-bf", "0", "-colorspace", "bt709", "-color_range", "tv", "-color_primaries", "bt709",
        "-color_trc", "bt709", "-preset", "ultrafast", "-c:a", "aac", source)
    limit = 23 * 1048576
    if source.stat().st_size < limit:
        raise ValueError("Test clip too small")
    for phase in ("interrupt", "resume"):
        if phase == "resume" and upgrade:
            if not re.fullmatch(re.escape(APP) + r"[.]test[0-9a-f]{16}", package):
                raise ValueError("Not a temporary upgrade test")
            if "Success" not in adb("install","-t","-r",work/"upgrade.apk"):
                raise RuntimeError("In-place update failed")
            if "versionCode=2018 " not in adb("shell","dumpsys","package",package):
                raise ValueError("Updated version mismatch")
            print("In-place update 2014 -> 2018 accepted", flush=True)
        remote = f"/sdcard/Android/data/{package}/files/{phase}"
        adb("shell", "mkdir", "-p", remote)
        adb("push", source, remote + "/source.mkv")
        if upgrade and phase == "interrupt":
            adb("push", work / "upgrade.apk", remote + "/next.apk")
        reply = adb("shell", "am", "instrument", "-w", "-e", "session", phase, "-e", "ext", "mkv",
                    "-e", "cap", "23", "-e", "software", "0", "-e", "audio", "0",
                    "-e", "checkpoint", phase, "-e", "noWake", "1",
                    "-e","upgrade","1" if upgrade else "0",package + ".bench/.ExportBench")
        if "result=complete" not in reply:
            raise RuntimeError(reply[-800:])
        events = [json.loads(line) for line in adb("shell", "cat", remote + "/events.jsonl").splitlines()]
        if phase == "interrupt":
            if not any(row["event"] == "interrupted" for row in events):
                raise ValueError("Missing first verified checkpoint")
            continue
        if not any(row["event"] == "saveDenied" for row in events):
            raise ValueError("Missing denied destination test")
        if upgrade and not any(row["event"] == "upgrade" and row["preset"] for row in events):
            raise ValueError("Missing updater or preset test")
        saved = next(row["ui"] for row in events if row["event"] == "saved")
        if "系统标记为硬件" not in saved:
            raise ValueError(saved)
        print(saved)
        adb("pull", remote + "/out-1.mkv", result)
    if not 0 < result.stat().st_size < limit:
        raise ValueError("Invalid output size")

    def packets(file):
        run("ffmpeg", "-nostdin", "-v", "error", "-xerror", "-i", file, "-map", "0", "-f", "null", "-")
        info = json.loads(run("ffprobe", "-v", "error", "-show_packets", "-show_entries",
                              "packet=stream_index,pts_time", "-of", "json", file))
        digest = run("ffmpeg", "-nostdin", "-v", "error", "-i", file, "-map", "0:a:0",
                     "-c:a", "copy", "-f", "hash", "-hash", "sha256", "-")
        return sorted((p["stream_index"], p["pts_time"]) for p in info["packets"]), digest

    if packets(result) != packets(source):
        raise ValueError("Audio or packet presentation timestamps changed")
    print("Hardware resume, save recovery, full decode, packet timing and audio hash passed")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--gradle", default=shutil.which("gradle") or "gradle")
    parser.add_argument("--offline", action="store_true")
    parser.add_argument("--upgrade", action="store_true",help="Test an in-place APK upgrade between checkpoint and resume")
    parser.add_argument("--checkpoint", action="store_true",
                        help="Test hardware MKV resume and pending export recovery in isolation")
    parser.add_argument("--native-engine", action="store_true",
                        help="Require the bundled CPU engine to export both ordered and reordered HDR10")
    parser.add_argument("--hdr-only", action="store_true",
                        help="With --native-engine, run just the first CPU HDR10 fixture")
    opts = parser.parse_args()
    if opts.upgrade: opts.checkpoint = True
    if opts.checkpoint and (opts.hdr_only or opts.native_engine):
        parser.error("--checkpoint runs separately from CPU engine tests")
    if opts.hdr_only and not opts.native_engine:
        parser.error("--hdr-only requires --native-engine")
    if "arm64-v8a" not in adb("shell", "getprop", "ro.product.cpu.abilist"):
        raise RuntimeError("Select one ARM64 device via ANDROID_SERIAL")
    with package_work("android-mkv") as work, installation(work, opts.gradle, opts.offline,opts.upgrade) as app:
        if opts.checkpoint:
            checkpoint_trial(work, app,opts.upgrade)
            return
        if opts.native_engine:
            trial(work, app, "hdrSoftware", "hdr", 8, "36", 0, 1, native_engine=True)
            if opts.hdr_only:
                return
            trial(work, app, "hdrSoftwareB", "hdr", 8, "36", 0, 1, native_engine=True, bframes=True)
            trial(work, app, "hdr1080", "hdr", 8, "40", 0, 1, native_engine=True, bframes=True, hd=True)
        result = adb("shell", "am", "instrument", "-w", "-e", "session", "probe",
                     "-e", "modes", "codecs", app + ".bench/.ExportBench")
        if "result=complete" not in result:
            raise RuntimeError(result[-800:])
        print(result, flush=True)
        if opts.native_engine:
            # A hardware export may succeed on other devices. On a phone
            # lacking a matching encoder, an explicit rejection is expected.
            for args in [
                ("hdrHardware", "hdr", 8, "36", 0, 0),
                ("hevcHardware", "hevc", 8, "36.5", 0, 0),
                ("avcSoftware", "avc", 2, "9.5", 0, 1),
            ]:
                trial(work, app, *args, native_engine=True)
            return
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
