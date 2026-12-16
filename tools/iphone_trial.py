"""Measure a manual, cabled FrameShrink comparison. Never install, pair, or unlock.

Requires Python 3.11+, FFmpeg / ffprobe 7.1.1 with the original NVENC configuration
or --sample pointing at the identical fixture, and pymobiledevice3 11.77.5.
Use --build 209 for the new trial. audit_pair(source, output) works offline.
"""
import argparse
import asyncio
from contextlib import asynccontextmanager
from fractions import Fraction
import hashlib
import json
import math
from pathlib import Path
import re
import subprocess
import sys
import threading
import time

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tools.artifact_cleanup import scratch


VERSIONS = {208: "0.2.8", 209: "0.2.9"}


def root_for(build):
    if build not in VERSIONS:
        raise ValueError("未知的帧度测试版本")
    return f"/Library/Caches/FrameShrink-Trial-{build}"


ROOT = root_for(208)
SHA = "52017d6d418bb74004d27639a094e5ece9af249af852709541e201720fa49912"
SIZE = 363097953
LIMIT = 128 * 1048576
PHASES = ("foreground", "lock")


def fixture(work, original):
    clip = original or work / "input.mp4"
    if original is None:
        subprocess.run([
            "ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "error", "-n",
            "-f", "lavfi", "-i", "testsrc2=size=1920x1080:rate=60",
            "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000",
            "-t", "180", "-map", "0:v:0", "-map", "1:a:0", "-c:v", "h264_nvenc",
            "-preset", "p3", "-rc", "cbr", "-b:v", "16000k", "-g", "120", "-bf", "2",
            "-pix_fmt", "yuv420p", "-colorspace", "bt709", "-color_primaries", "bt709",
            "-color_trc", "bt709", "-color_range", "tv", "-ac", "2", "-c:a", "aac",
            "-b:a", "128k", "-movflags", "+faststart", clip
        ], check=True, timeout=300)
    with clip.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    if digest != SHA or clip.stat().st_size != SIZE:
        raise ValueError("样片不匹配，请核实 FFmpeg 版本、显卡和驱动。未向手机传输。")
    return clip


@asynccontextmanager
async def connect(build=208):
    version = VERSIONS[build]
    from pymobiledevice3 import usbmux
    from pymobiledevice3.lockdown import create_using_usbmux
    from pymobiledevice3.services.installation_proxy import InstallationProxyService
    from pymobiledevice3.services.house_arrest import HouseArrestService
    usb = [d for d in await usbmux.list_devices() if d.connection_type == "USB"]
    if len(usb) != 1:
        raise RuntimeError("请只连接一台目标 iPhone 或 iPad。")
    async with await create_using_usbmux(serial=usb[0].serial, connection_type="USB", autopair=False) as ld:
        if not ld.paired:
            raise RuntimeError("请先在本机完成信任配对。")
        async with InstallationProxyService(ld) as service:
            apps = await service.get_apps(application_type="User")
            found = [k for k, v in apps.items() if k.startswith("org.frameshrink.mobile")
                     and v.get("CFBundleExecutable") == "FrameShrink"
                     and v.get("CFBundleVersion") == str(build) and v.get("CFBundleShortVersionString") == version]
        if len(found) != 1:
            raise RuntimeError(f"请确认手机上只有一个帧度 {version} 测试版（构建号 {build}）。")
        async with await HouseArrestService.create(ld, found[0], documents_only=False) as files:
            yield files


def _evidence(section, end, key):
    # A return to the foreground or a new encode attempt splits the observation.
    # Never compare progress across that gap as evidence of work while locked.
    samples, intervals = [], []
    current = None
    for row in section:
        if row["event"] != "progress":
            continue
        if not row[key]:
            current = None
            continue
        point = (row["seconds"], row["progress"])
        samples.append(point)
        attempt = row.get("attempt", 1)
        if current is None or attempt != current["attempt"] or point[1] < current["last"][1]:
            current = {"first": point, "attempt": attempt}
            intervals.append(current)
        current["last"] = point
    increased = [i for i in intervals if i["last"][0] > i["first"][0] and i["last"][1] > i["first"][1]]
    longest = max(increased, key=lambda i: i["last"][0] - i["first"][0], default=None)
    return {"samples": len(samples), "first": samples[:1], "last": samples[-1:],
            "progress_increased": bool(increased), "at_end": end[key],
            "longest_observed_increase": longest,
            "observed_seconds": longest["last"][0] - longest["first"][0] if longest else 0}


def summary(rows, *, build=208):
    verified, = [row for row in rows if row["event"] == "verified"]
    if (verified["sha256"], verified["bytes"], verified["cap"]) != (SHA, SIZE, LIMIT):
        raise ValueError("手机读到的样片或大小上限不符")
    result = {"build": build, "version": VERSIONS[build], "input_sha256": SHA, "bytes": SIZE, "cap": LIMIT}
    for row in rows:
        if row["event"] in ("hardwareError", "encoded"):
            probe = {k: row[k] for k in ("error", "hardware", "required", "frames", "bytes", "elapsed") if k in row}
            if row["event"] == "encoded" and row["elapsed"] > 0:
                probe["fps"] = row["frames"] / row["elapsed"]
            result["independent_vt"] = probe
    for name in PHASES:
        section = [r for r in rows if r["phase"] == name]
        end, = [r for r in section if r["event"] in ("completed", "failed")]
        evidence = {key: _evidence(section, end, key) for key in ("background", "protectedUnavailable")}
        item = {"seconds": end["elapsed"], "event": end["event"], "evidence": evidence,
                "input_bytes": SIZE, "cap": LIMIT,
                "completed_with_protected_data_unavailable": end["event"] == "completed" and end["protectedUnavailable"]}
        result[name] = item
        # Only a measurement from this export's session certifies hardware use.
        item["export_hardware_use"] = "unconfirmed"
        if type(end.get("hardware")) is bool:
            item["hardware"] = end["hardware"]
            item["export_hardware_use"] = "hardware" if end["hardware"] else "software"
        for field in ("encoder", "attempts", "backgroundMode", "codedFrames"):
            if field in end:
                item[field] = end[field]
        if "attempts" in end:
            item["first_attempt"] = end["attempts"] == 1
        if end["event"] == "failed":
            item["error"] = end["error"]
        else:
            if not 0 < end["bytes"] < LIMIT or not math.isfinite(end["elapsed"]) or end["elapsed"] <= 0:
                raise ValueError("非有效成品或上限校验失败")
            item.update(bytes=end["bytes"], percent=end["bytes"] / LIMIT * 100,
                        remaining_bytes=LIMIT - end["bytes"], under_cap=True)
    return result


COMMON = ("codec_name", "profile", "codec_tag_string", "duration_exact", "start_exact",
          "nb_frames", "bits_per_raw_sample", "language", "disposition")
VIDEO = COMMON + ("width", "height", "sample_aspect_ratio", "pix_fmt", "color_range", "color_space",
                  "color_transfer", "color_primaries", "chroma_location", "field_order",
                  "avg_frame_rate", "r_frame_rate", "rotation", "displaymatrix", "decoded_frames")
AUDIO = COMMON + ("sample_fmt", "sample_rate", "channels", "channel_layout", "bits_per_sample", "extradata_hash")


def _packet_hashes(lines, time_base):
    # Hash ordered sequences independently: equal payload alone does not prove
    # that the edit list, AAC priming or packet timestamps were preserved.
    hashes = {key: hashlib.sha256() for key in ("size", "payload", "pts", "duration", "skip_samples", "discard_padding")}
    count = size = 0
    for line in lines:
        if not line.strip():
            continue
        fields = {key.rsplit(":", 1)[-1]: raw for part in line.strip().split("|") if part
                  for key, raw in [part.split("=", 1)]}
        if not re.fullmatch("SHA256:[a-fA-F0-9]{64}", fields.get("data_hash", "")):
            raise ValueError("缺少音频包的 SHA-256，无法核对音频")
        size += int(fields["size"])
        count += 1
        values = {"size": int(fields["size"]), "payload": fields["data_hash"].lower(),
                  "pts": int(fields["pts"]) * time_base, "duration": int(fields["duration"]) * time_base,
                  "skip_samples": int(fields.get("skip_samples", 0)),
                  "discard_padding": int(fields.get("discard_padding", 0))}
        for key, value in values.items():
            hashes[key].update(f"{value}\n".encode("ascii"))
    if not count or not size:
        raise ValueError("音轨不含可核对的数据包")
    return {"count": count, "bytes": size, **{key: h.hexdigest() for key, h in hashes.items()}}


def _audio_packets(path, time_base):
    cmd = ["ffprobe", "-v", "error", "-select_streams", "a:0", "-show_packets",
           "-show_data_hash", "sha256", "-show_entries",
           "packet=pts,duration,size,data_hash:packet_side_data=skip_samples,discard_padding",
           "-of", "compact=p=0:nk=0", path]
    with subprocess.Popen(cmd, stdout=subprocess.PIPE, text=True, encoding="ascii") as process:
        watchdog = threading.Timer(120, process.kill)
        watchdog.start()
        try:
            result = _packet_hashes(process.stdout, time_base)
            if process.wait():
                raise subprocess.CalledProcessError(process.returncode, cmd)
            return result
        finally:
            watchdog.cancel()
            watchdog.join()
            if process.poll() is None:
                process.kill()


def _full_decode(path):
    # Pass through all decoded video frames without dropping/duplicating to CFR.
    progress = subprocess.check_output([
        "ffmpeg", "-v", "error", "-nostdin", "-xerror", "-progress", "pipe:1", "-i", path,
        "-map", "0:v:0", "-map", "0:a:0", "-fps_mode", "passthrough", "-f", "null", "-"
    ], text=True, timeout=300)
    stats = dict(line.split("=", 1) for line in progress.splitlines() if "=" in line)
    if stats.get("progress") != "end" or int(stats.get("frame", 0)) <= 0:
        raise ValueError("全片解码未完成")
    return int(stats["frame"])


def _media(path: Path) -> dict:
    fields = ("codec_type,codec_name,profile,codec_tag_string,duration_ts,duration,start_pts,time_base,"
              "avg_frame_rate,r_frame_rate,nb_frames,width,height,pix_fmt,color_range,color_space,color_transfer,"
              "color_primaries,chroma_location,field_order,sample_aspect_ratio,bit_rate,bits_per_raw_sample,"
              "sample_fmt,sample_rate,channels,channel_layout,bits_per_sample,extradata_hash")
    info = json.loads(subprocess.check_output([
        "ffprobe", "-v", "error", "-of", "json", "-show_data_hash", "sha256", "-show_entries",
        f"stream={fields}:stream_tags=rotate,language:stream_side_data=rotation,displaymatrix:"
        "stream_disposition=default,forced,original,comment,hearing_impaired,visual_impaired", path
    ], timeout=30))
    streams = info["streams"]
    if sorted(s["codec_type"] for s in streams) != ["audio", "video"]:
        raise ValueError("测试样片应恰好包含一条视频和一条音轨")
    video, = [s for s in streams if s["codec_type"] == "video"]
    audio, = [s for s in streams if s["codec_type"] == "audio"]
    for stream in streams:
        ticks = Fraction(stream["time_base"])
        stream["duration_exact"] = str(int(stream["duration_ts"]) * ticks)
        stream["start_exact"] = str(int(stream["start_pts"]) * ticks)
        stream["language"] = stream.get("tags", {}).get("language")
    transform = next((s for s in video.get("side_data_list", []) if "displaymatrix" in s or "rotation" in s), {})
    video["rotation"] = int(transform.get("rotation", video.get("tags", {}).get("rotate", 0))) % 360
    video["displaymatrix"] = transform.get("displaymatrix")
    video.pop("extradata_hash", None)  # Video is re-encoded. Decoder initialization data may change.
    packets = _audio_packets(path, Fraction(audio["time_base"]))
    video["decoded_frames"] = _full_decode(path)
    with path.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    return {"video": video, "audio": audio, "audio_packets": packets, "bytes": path.stat().st_size,
            "sha256": digest, "verified_full_av_decode": True}


def _compare_media(source, output):
    checks = {}
    for kind, fields in (("video", VIDEO), ("audio", AUDIO), ("audio_packets", source["audio_packets"])):
        before, after = source[kind], output[kind]
        checks[kind] = {key: before.get(key) == after.get(key) for key in fields}
    checks["video"]["frame_count_verified"] = all(
        int(info["video"]["nb_frames"]) == info["video"]["decoded_frames"] for info in (source, output))
    checks["audio"]["packet_count_verified"] = all(
        int(info["audio"]["nb_frames"]) == info["audio_packets"]["count"] for info in (source, output))
    return {"source": source, "output": output, "checks": checks,
            "strict_match": all(all(group.values()) for group in checks.values()),
            "verified_full_av_decode": True}


def audit_pair(source: Path, output: Path) -> dict:
    """Compare a single video + single audio MP4 pair, without a device or a target size."""
    return _compare_media(_media(source), _media(output))


async def collect(files, work, data, source=None, *, build=208):
    rows = [json.loads(s) for s in data.splitlines()]
    report = summary(rows, build=build)
    root = root_for(build)
    if source is None:
        source = work / "device-input.mp4"
        await files.pull(root + "/input.mp4", str(source), progress_bar=False)
    fixture(work, source)
    report["source"] = _media(source)
    for name in PHASES:
        item = report[name]
        if item["event"] != "completed":
            continue
        target = work / (name + ".mp4")
        await files.pull(root + "/" + target.name, str(target), progress_bar=False)
        if target.stat().st_size != item["bytes"]:
            raise ValueError("拉取的成品大小不符")
        details = _compare_media(report["source"], _media(target))
        details.pop("source")
        frames = details["output"]["video"]["decoded_frames"]
        if "codedFrames" in item:
            details["checks"]["video"]["coded_frames"] = frames == item["codedFrames"]
            details["strict_match"] &= frames == item["codedFrames"]
        item.update(details, fps=frames / item["seconds"],
                    realtime=float(report["source"]["video"]["duration"]) / item["seconds"])
    return report


async def reclaim(files, report, data):
    root = root_for(report.get("build", 208))
    expected = {"input.mp4": SIZE, "events.jsonl": len(data)}
    for name in PHASES:
        if "bytes" in report[name]:
            expected[name + ".mp4"] = report[name]["bytes"]
    if set(await files.listdir(root)) != set(expected) or await files.get_file_contents(root + "/events.jsonl") != data:
        raise ValueError("手机测试目录已改变，已保留现场")
    for name, size in expected.items():
        entry = await files.stat(root + "/" + name)
        if entry["st_ifmt"] != "S_IFREG" or int(entry["st_size"]) != size:
            raise ValueError("手机上的测试文件不符，已保留现场")
    for name in expected:
        await files.rm_single(root + "/" + name)
    if not await files.listdir(root):
        await files.rm_single(root)


async def compare(work, args):
    root = root_for(args.build)
    clip = args.sample
    async with connect(args.build) as files:
        if not args.resume:
            if await files.exists(root):
                raise RuntimeError("检测到已有任务，使用 --resume 继续读取。")
            clip = fixture(work, args.sample)
            await files.makedirs(root)
            try:
                await files.push(str(clip), root + "/input.part", progress_bar=False)
                if int((await files.stat(root + "/input.part"))["st_size"]) != SIZE:
                    raise ValueError("样片传输不完整")
                await files.rename(root + "/input.part", root + "/input.mp4")
            except BaseException:
                if await files.listdir(root) == ["input.part"]:
                    await files.rm_single(root + "/input.part")
                if not await files.listdir(root):
                    await files.rm_single(root)
                raise
        print("请在帧度内点击「开始亮屏与锁屏对照」，第二次显示「请锁屏」后再锁屏。", flush=True)
        until = time.monotonic() + 600
        previous = None
        while time.monotonic() < until:
            if await files.exists(root + "/events.jsonl"):
                data = await files.get_file_contents(root + "/events.jsonl")
                lines = data.split(b"\n")[:-1]
                if lines:
                    last = json.loads(lines[-1])
                    if last["phase"] != previous:
                        previous = last["phase"]
                        print(previous, flush=True)
                    if last["event"] == "stopped":
                        raise RuntimeError(last["error"])
                    if last["event"] == "finished":
                        report = await collect(files, work, data, clip, build=args.build)
                        print(json.dumps(report, ensure_ascii=False, indent=2))
                        await reclaim(files, report, data)
                        return
            await asyncio.sleep(1)
        raise TimeoutError("未收到完整记录，请解锁后运行 --resume。")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sample", type=Path)
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--build", type=int, choices=VERSIONS, default=208)
    with scratch("iphone-benchmark") as folder:
        asyncio.run(compare(folder, parser.parse_args()))
