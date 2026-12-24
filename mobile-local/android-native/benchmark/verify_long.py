"""Check a local six-track OBS HDR10 recording on one authorized Android phone.

Uses a temporary, same-signed pair of release-mode Android builds. No app data
from a regular installation is read. Keep the device paired throughout. When
prompted, press the power button once to lock it. Unlock only when asked to
start the separate split check. The driver never acquires its own wake lock.
"""
import argparse
import json
from pathlib import Path
import re
import shutil
import sys

import verify_mkv as driver
from tools import iphone_obs_trial as obs
from tools.verify_mobile_parts import audit


def lock_stats(rows):
    end, = [r for r in rows if r["event"] == "end"]
    if any(r.get("bench_wake") is not False for r in rows if r["event"] in ("sample", "end")):
        raise ValueError("Unexpected test wake lock")
    intervals = []
    current = None
    frames = 0
    for row in rows:
        if row["event"] not in ("sample", "end"):
            continue
        stamp = row["mono_ms"]
        match = re.search(r"(\d+) / (\d+) 帧", row.get("progress", ""))
        if match:
            frames = int(match[1])
        if row["screen_on"] or not row["locked"]:
            current = None
            continue
        if current is None or frames < current["last_frame"]:
            current = {"start_ms": stamp, "first_frame": frames}
            intervals.append(current)
        current.update(end_ms=stamp, last_frame=frames)
    continuous = bool(current and current["last_frame"] > current["first_frame"])
    for segment in intervals:
        segment["seconds"] = round((segment.pop("end_ms") - segment.pop("start_ms")) / 1000, 3)
    return {"elapsed_ms": end["elapsed_ms"], "screen_off_to_end": continuous,
            "continuous_from_first_lock": continuous and len(intervals) == 1, "intervals": intervals}


def run(work, args, package):
    src = args.sample.resolve()
    obs.inventory(src)
    cap = args.mib * 1048576
    limit = args.split_mib * 1048576
    if not 0 < cap < src.stat().st_size or not 0 < limit < src.stat().st_size or not 0 < args.split_seconds <= 86400:
        raise ValueError("Invalid export cap or split limits")
    folder = f"/sdcard/Android/data/{package}/files/"
    remote = folder + "long"
    driver.adb("shell", "mkdir", "-p", remote, folder + "parts")
    driver.run("adb", "push", src, remote + "/source.mkv", timeout=1200)
    digest = driver.run("adb", "shell", "sha256sum", remote + "/source.mkv", timeout=600).split()[0]
    if digest != obs.digest(src):
        raise ValueError("Device input digest mismatch")

    def instrument(session, opts):
        command = ["adb", "shell", "am", "instrument", "-w", "-e", "session", session,
                   "-e", "noWake", "1", "-e", "ext", "mkv"]
        for key, value in opts.items():
            command.extend(("-e", key, str(value)))
        result = driver.run(*command, package + ".bench/.ExportBench", timeout=4250)
        if "result=complete" not in result:
            raise RuntimeError(result[-700:])
        text = driver.adb("exec-out", "cat", folder + session + "/events.jsonl")
        return list(map(json.loads, text.splitlines()))

    print("有进度后请锁屏，等电脑提示再解锁。", flush=True)
    rows = instrument("long", dict(modes="off", cap=args.mib, software=int(not args.hardware)))
    print("压缩已完成。请解锁并保持前台，稍后测试原片拆分。", flush=True)
    output = work / "out.mkv"
    driver.run("adb", "pull", remote + "/out-1.mkv", output, timeout=1200)
    driver.engine_evidence(rows, "long", "hdr", not args.hardware, output.stat().st_size)
    lock = lock_stats(rows)
    first = sum(r["event"] == "end" and " · 1 轮" in r["ui"] for r in rows) == 1
    print(json.dumps(dict(first_pass=first, **lock)), flush=True)
    driver.adb("shell", "mv", remote + "/source.mkv", folder + "parts/source.mkv")
    input("确认手机已解锁后按回车继续。")
    rows = instrument("parts", dict(modes="probe", split=1, splitMode=2, partSize=args.split_mib,
                                    partSeconds=args.split_seconds))
    split, = [r for r in rows if r["event"] == "splitEnd"]
    parts = work / "parts"
    parts.mkdir()
    for i in range(split["count"]):
        name = f"part-{i+1:05d}.mkv"
        driver.run("adb", "pull", folder + "parts/" + name, parts / name, timeout=1200)
    report = obs.audit_pair(src, output, cap)
    checks = audit(src, parts, limit, args.split_seconds * 1_000_000)
    print(json.dumps(dict(bytes=output.stat().st_size, split_ms=split["elapsed_ms"],
                          checks=report["checks"], **checks)))
    return first and lock["continuous_from_first_lock"] and report["strict_match"] and len(checks["parts"]) > 1


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sample", required=True, type=Path)
    parser.add_argument("--mib", type=int, required=True)
    parser.add_argument("--split-mib", type=int, default=512)
    parser.add_argument("--split-seconds", type=int, default=54)
    parser.add_argument("--hardware", action="store_true")
    parser.add_argument("--offline", action="store_true")
    args = parser.parse_args()
    gradle = shutil.which("gradle")
    if not gradle or "arm64-v8a" not in driver.adb("shell", "getprop", "ro.product.cpu.abilist"):
        parser.error("Select an authorized 64-bit device and install Gradle 9.1")
    with driver.package_work("android-long") as work, driver.installation(work, gradle, args.offline) as app:
        return 0 if run(work, args, app) else 1


if __name__ == "__main__":
    sys.exit(main())
