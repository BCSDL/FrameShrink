"""On-device merge order, input integrity, delivery and composition checks.

Uses the isolated production-like APK and private, non-exported fixture provider
from verify_mkv. Never launches a picker, unlocks the phone or uses a user clip.
"""
import argparse
import hashlib
import json
import re
import shutil
from verify_mkv import APP, adb, installation, package_work, run


def probe(path):
    run("ffmpeg", "-nostdin", "-v", "error", "-xerror", "-i", path, "-map", "0", "-f", "null", "-")
    result = json.loads(run("ffprobe", "-v", "error", "-show_packets", "-show_streams",
                            "-show_data_hash", "sha256", "-of", "json", path))
    video, audio = result["streams"]
    assert video["codec_name"] == "h264" and audio["codec_name"] == "aac"
    return (float(video["duration"]),
            [[p["data_hash"] for p in result["packets"] if p["stream_index"] == i] for i in (0, 1)])


def fixtures(work):
    paths = []
    for i in range(1, 4):
        target = work / f"source-{i}.mp4"
        run("ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=640x360:r=30:d=2",
            "-f", "lavfi", "-i", f"sine=f={360+i*90}:r=48000:d=2", "-vf", f"hue=h={i*60}",
            "-c:v", "libx264", "-preset", "ultrafast", "-crf", "12", "-bf", "0", "-g", "30",
            "-color_range", "tv", "-colorspace", "bt709", "-color_trc", "bt709", "-color_primaries", "bt709",
            "-c:a", "aac", target)
        paths.append(target)
    return paths


def trial(work, package, inputs, op, speed="2"):
    if not re.fullmatch(re.escape(APP) + r"[.]test[0-9a-f]{16}", package):
        raise ValueError("Requires an isolated package")
    session = "merge" + str(op) + "x" + speed.replace(".", "")
    remote = f"/sdcard/Android/data/{package}/files/{session}"
    local = work / session
    local.mkdir()
    adb("shell", "mkdir", "-p", remote)
    for path in inputs:
        adb("push", path, remote + "/" + path.name)
    reply = adb("shell", "am", "instrument", "-w", "-e", "session", session,
                "-e", "merge", op, "-e", "noWake", "1", "-e", "speed", speed,
                "-e", "cap", "0.64", "-e", "software", "1", package + ".bench/.ExportBench")
    if "result=complete" not in reply:
        raise RuntimeError(reply[-900:])
    for path in inputs:
        actual = adb("shell", "sha256sum", remote + "/" + path.name).split()[0]
        if actual != hashlib.sha256(path.read_bytes()).hexdigest():
            raise ValueError("A fixture was modified")
    names = sorted(name for name in adb("shell", "ls", remote).split()
                   if re.fullmatch("part-[0-9]+[.]mp4" if op == 4 else "out-1[.]mp4", name))
    assert len(names) >= 2 if op == 4 else len(names) == 1
    for name in names:
        adb("pull", remote + "/" + name, local / name)
    results = [probe(local / name) for name in names]
    expected = [probe(inputs[i]) for i in (0, 2, 1)]  # one upward move
    duration = sum(data[0] for data in results)
    assert abs(duration - 6 / (float(speed) if op in (1, 3) else 1)) < .08, duration
    if op in (0, 3):
        assert (local / names[0]).stat().st_size < int(.64 * 1048576)
    else:
        for stream in range(1 if op == 1 else 2):
            assert sum([data[1][stream] for data in results], []) == sum([data[1][stream] for data in expected], [])
    print(f"{session}: {duration:.3f}s, {len(results)} outputs, input and delivery checks passed", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--gradle", default=shutil.which("gradle") or "gradle")
    parser.add_argument("--offline", action="store_true")
    args = parser.parse_args()
    with package_work("android-merge") as work:
        inputs = fixtures(work)
        with installation(work, args.gradle, args.offline) as package:
            for mode in (-1, 0, 1, 2, 3, 4):
                trial(work, package, inputs, mode)
            trial(work, package, inputs, 1, "0.5")


if __name__ == "__main__":
    main()
