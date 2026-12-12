"""Verify an Android system-encoder export and, optionally, sample a locked USB device.

To record the lock transition use the side-by-side debug build, choose your source
with the app, then run the monitor and start the export. The monitor locks the screen
after it sees the first nonempty output, and leaves the phone locked.
"""
import argparse
from decimal import Decimal
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import time


PACKAGE = "org.frameshrink.systemcodec.debug"


def adb_path():
    sdk = Path(os.environ.get("ANDROID_HOME", Path.home() / "AppData/Local/Android/Sdk"))
    binary = sdk / "platform-tools" / ("adb.exe" if os.name == "nt" else "adb")
    return str(binary) if binary.is_file() else "adb"


def output(*cmd):
    return subprocess.check_output(cmd, encoding="utf-8", errors="replace").strip()


def audit(source, encoded, limit):
    def inspect(path):
        raw = output("ffprobe", "-v", "error", "-count_packets", "-show_entries",
                     "stream=codec_type,codec_name,width,height,sample_rate,channels,nb_read_packets,duration:stream_side_data=rotation",
                     "-of", "json", str(path))
        # The system MP4 muxer may place AAC before AVC. Each accepted type occurs at most once.
        return sorted(json.loads(raw)["streams"], key=lambda track: track["codec_type"])

    def audio_hash(path):
        return output("ffmpeg", "-nostdin", "-v", "error", "-i", str(path), "-map", "0:a",
                      "-c", "copy", "-f", "streamhash", "-hash", "sha256", "-")

    before, after = inspect(source), inspect(encoded)
    if not 0 < encoded.stat().st_size < limit <= source.stat().st_size:
        raise RuntimeError("Expected an actual transcode below the specified byte cap.")
    if len(before) != len(after):
        raise RuntimeError("Track count changed.")
    for original, result in zip(before, after):
        fields = ("codec_type", "codec_name", "nb_read_packets", "channels", "sample_rate")
        if any(original.get(key) != result.get(key) for key in fields):
            raise RuntimeError("Stream format or packet count changed.")
        if original["codec_type"] == "video":
            def oriented(track):
                rotation = next((side["rotation"] for side in track.get("side_data_list", []) if "rotation" in side), 0)
                wh = (track["width"], track["height"])
                return wh[::-1] if rotation % 180 else wh
            if oriented(original) != oriented(result) or abs(float(original["duration"]) - float(result["duration"])) > .05:
                raise RuntimeError("Picture dimensions or duration changed.")
    audio = None
    if any(track["codec_type"] == "audio" for track in before):
        audio = audio_hash(encoded)
        if audio != audio_hash(source):
            raise RuntimeError("Copied audio differs.")
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-xerror", "-threads", "2", "-i", str(encoded),
                    "-map", "0:v", "-map", "0:a?", "-f", "null", "-"], check=True)
    with encoded.open("rb") as f:
        digest = hashlib.file_digest(f, "sha256").hexdigest()
    return dict(streams=after, source_bytes=source.stat().st_size, cap_bytes=limit, output_bytes=encoded.stat().st_size,
                sha256=digest, audio_streamhash=audio, full_decode=True)


def monitor(args):
    if not 0 < args.timeout or not args.source.is_file() or args.cap <= 0:
        raise ValueError("Supply a local source, a positive cap in MiB and a positive timeout.")
    args.report.mkdir(parents=True, exist_ok=False)
    adb = [adb_path(), "-s", args.serial]

    def shell(*cmd):
        return output(*adb, "shell", *cmd)

    if (args.serial.startswith("emulator-") or any(shell("getprop", key) == "1"
            for key in ("ro.kernel.qemu", "ro.boot.qemu"))):
        raise RuntimeError("Select a physical device.")
    model = shell("getprop", "ro.product.model")
    api = shell("getprop", "ro.build.version.sdk")
    pid = shell("pidof", PACKAGE)
    if not pid.isdecimal():
        raise RuntimeError("Launch the debug app first.")

    def flags():
        power = shell("dumpsys", "power")
        policy = shell("dumpsys", "window", "policy")
        screen = re.search(r"Display Power: state=(\w+)", power)
        keyguard = re.search(r"\bshowing=(true|false)\b", policy)
        if not screen or not keyguard:
            raise RuntimeError("This device reports screen or keyguard state in an unknown format.")
        return screen[1], keyguard[1]

    def files():
        listing = shell("run-as", PACKAGE, "ls", "-ln", "cache")
        return {m[2]: int(m[1]) for line in listing.splitlines() if
                (m := re.search(r"\s(\d+)\s+\d{4}-\d\d-\d\d\s+\S+\s+(fs-native-[\w-]+\.mp4)$", line))}

    if flags() != ("ON", "false"):
        raise RuntimeError("Start with the screen on and the app unlocked.")
    baseline = set(files())
    started = time.monotonic()
    # Android logcat -T timestamps use device local time.
    stamp = shell("date", "+%m-%d\\ %H:%M:%S.000")
    lock_sent = False
    last_locked_sizes = set()
    encoder_events = []
    print("Ready. Tap 开始兼容导出.", flush=True)
    while time.monotonic() - started < args.timeout:
        if shell("pidof", PACKAGE) != pid:
            raise RuntimeError("App process exited or changed.")
        current = {k:v for k,v in files().items() if k not in baseline}
        if len(current) > 1:
            raise RuntimeError("Unexpected concurrent exports.")
        size = next(iter(current.values()), 0)
        screen, keyguard = flags()
        event = dict(elapsed_s=round(time.monotonic()-started, 1), bytes=size, screen=screen, keyguard=keyguard)
        with (args.report / "samples.jsonl").open("a", encoding="utf-8") as f:
            f.write(json.dumps(event) + "\n")
        if screen == "OFF" and keyguard == "true" and size:
            last_locked_sizes.add(size)
        if not lock_sent and size >= 262144:
            if screen != "ON" or keyguard != "false":
                raise RuntimeError("Lock transition occurred before the test could observe active encoding.")
            shell("input", "keyevent", "KEYCODE_SLEEP")
            lock_sent = True
        logs = output(*adb, "logcat", "--pid=" + pid, "-d", "-v", "brief", "-T", stamp,
                      "FrameShrinkExport:I", "*:S")
        for line in logs.splitlines():
            if "FrameShrinkExport" in line and line not in encoder_events:
                encoder_events.append(line)
        if "failed attempts=" in logs:
            raise RuntimeError(logs)
        if "verified bytes=" in logs:
            if not lock_sent or screen != "OFF" or keyguard != "true" or len(last_locked_sizes) < 2:
                raise RuntimeError("No sustained progress and completion under the lock screen.")
            if len(current) != 1 or "系统标记为硬件" not in logs:
                raise RuntimeError("Expected one verified hardware-encoded result: " + logs)
            path = args.report / "verified.mp4"
            with path.open("xb") as f:
                subprocess.run(adb + ["exec-out", "run-as", PACKAGE, "cat", "cache/" + next(iter(current))],
                               stdout=f, check=True)
            report = audit(args.source, path, int(args.cap*1048576))
            power = re.findall(r"^\s*(AC powered|USB powered|Wireless powered|level):\s*(\w+)",
                               shell("dumpsys", "battery"), re.M)
            report.update(model=model, api=api, status=encoder_events, locked_sizes=len(last_locked_sizes),
                          last_sample=event, power=dict(power))
            (args.report / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
            print("Verified.", path)
            return
        time.sleep(3)
    raise TimeoutError("Export did not complete before the monitoring deadline.")


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--serial", required=True)
    p.add_argument("--source", required=True, type=Path)
    p.add_argument("--cap", required=True, type=Decimal, help="The same MiB limit as the app")
    p.add_argument("--report", type=Path, required=True, help="New report directory")
    p.add_argument("--timeout", type=int, default=1800)
    args = p.parse_args()
    if any(shutil.which(cmd) is None for cmd in ("ffmpeg", "ffprobe")):
        p.error("FFmpeg and ffprobe are required.")
    monitor(args)


if __name__ == "__main__":
    main()
