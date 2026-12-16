"""Measure a manual, cabled FrameShrink comparison. Never install, pair, or unlock.

Requires Python 3.11+, FFmpeg 7.1.1 with the original NVENC configuration, or --sample
pointing at the identical fixture, and pymobiledevice3 11.77.5.
"""
import argparse
import asyncio
from contextlib import asynccontextmanager
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import time

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tools.artifact_cleanup import scratch


ROOT = "/Library/Caches/FrameShrink-Trial-208"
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
async def connect():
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
                     and v.get("CFBundleVersion") == "208" and v.get("CFBundleShortVersionString") == "0.2.8"]
        if len(found) != 1:
            raise RuntimeError("请确认手机上只有一个帧度 0.2.8 测试版（构建号 208）。")
        async with await HouseArrestService.create(ld, found[0], documents_only=False) as files:
            yield files


def summary(rows):
    verified = next(row for row in rows if row["event"] == "verified")
    if (verified["sha256"], verified["bytes"], verified["cap"]) != (SHA, SIZE, LIMIT):
        raise ValueError("手机读到的样片或大小上限不符")
    result = {"input_sha256": SHA, "bytes": SIZE, "cap": LIMIT}
    for row in rows:
        if row["event"] in ("hardwareError", "encoded"):
            result["independent_vt"] = {k: row[k] for k in ("error", "hardware", "frames", "bytes", "elapsed") if k in row}
    for name in PHASES:
        section = [r for r in rows if r["phase"] == name]
        end, = [r for r in section if r["event"] in ("completed", "failed")]
        evidence = {}
        for key in ("background", "protectedUnavailable"):
            samples = [(r["seconds"], r["progress"]) for r in section if r["event"] == "progress" and r[key]]
            evidence[key] = {"samples": len(samples), "first": samples[:1], "last": samples[-1:],
                             "progress_increased": bool(samples and samples[-1][1] > samples[0][1]),
                             "at_end": end[key]}
        result[name] = {"seconds": end["elapsed"], "event": end["event"], "evidence": evidence}
        if end["event"] == "failed":
            result[name]["error"] = end["error"]
        else:
            if not 0 < end["bytes"] < LIMIT or end["elapsed"] <= 0:
                raise ValueError("非有效成品或上限校验失败")
            result[name].update(bytes=end["bytes"], percent=end["bytes"] / LIMIT * 100)
    return result


def inspect(path, expected):
    if path.stat().st_size != expected:
        raise ValueError("拉取的成品大小不符")
    info = json.loads(subprocess.check_output([
        "ffprobe", "-v", "error", "-of", "json", "-show_entries",
        "stream=codec_type,codec_name,width,height,nb_frames,duration,avg_frame_rate,channels,sample_rate", path
    ], timeout=30))
    video, = [s for s in info["streams"] if s["codec_type"] == "video"]
    audio, = [s for s in info["streams"] if s["codec_type"] == "audio"]
    if ((video["width"], video["height"], int(video["nb_frames"])) != (1920, 1080, 10800)
            or any(abs(float(t["duration"]) - 180) > 0.12 for t in [video, audio])):
        raise ValueError("实际输出的画面尺寸、帧数或时长不符")
    subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-xerror", "-i", path, "-map", "0:v:0",
                    "-map", "0:a:0", "-f", "null", "-"], check=True, timeout=300)
    return {"video": video, "audio": audio}


async def collect(files, work, data):
    rows = [json.loads(s) for s in data.splitlines()]
    report = summary(rows)
    for name in PHASES:
        item = report[name]
        if item["event"] != "completed":
            continue
        target = work / (name + ".mp4")
        await files.pull(ROOT + "/" + target.name, str(target), progress_bar=False)
        details = inspect(target, item["bytes"])
        item.update(details, fps=int(details["video"]["nb_frames"]) / item["seconds"],
                    realtime=180 / item["seconds"])
    return report


async def reclaim(files, report, data):
    expected = {"input.mp4": SIZE, "events.jsonl": len(data)}
    for name in PHASES:
        if "bytes" in report[name]:
            expected[name + ".mp4"] = report[name]["bytes"]
    if set(await files.listdir(ROOT)) != set(expected) or await files.get_file_contents(ROOT + "/events.jsonl") != data:
        raise ValueError("手机测试目录已改变，已保留现场")
    for name, size in expected.items():
        entry = await files.stat(ROOT + "/" + name)
        if entry["st_ifmt"] != "S_IFREG" or int(entry["st_size"]) != size:
            raise ValueError("手机上的测试文件不符，已保留现场")
    for name in expected:
        await files.rm_single(ROOT + "/" + name)
    if not await files.listdir(ROOT):
        await files.rm_single(ROOT)


async def compare(work, args):
    async with connect() as files:
        if not args.resume:
            if await files.exists(ROOT):
                raise RuntimeError("检测到已有任务，使用 --resume 继续读取。")
            clip = fixture(work, args.sample)
            await files.makedirs(ROOT)
            try:
                await files.push(str(clip), ROOT + "/input.part", progress_bar=False)
                if int((await files.stat(ROOT + "/input.part"))["st_size"]) != SIZE:
                    raise ValueError("样片传输不完整")
                await files.rename(ROOT + "/input.part", ROOT + "/input.mp4")
            except BaseException:
                if await files.listdir(ROOT) == ["input.part"]:
                    await files.rm_single(ROOT + "/input.part")
                if not await files.listdir(ROOT):
                    await files.rm_single(ROOT)
                raise
        print("请在帧度内点击「开始亮屏与锁屏对照」，第二次显示「请锁屏」后再锁屏。", flush=True)
        until = time.monotonic() + 600
        previous = None
        while time.monotonic() < until:
            if await files.exists(ROOT + "/events.jsonl"):
                data = await files.get_file_contents(ROOT + "/events.jsonl")
                lines = data.split(b"\n")[:-1]
                if lines:
                    last = json.loads(lines[-1])
                    if last["phase"] != previous:
                        previous = last["phase"]
                        print(previous, flush=True)
                    if last["event"] == "stopped":
                        raise RuntimeError(last["error"])
                    if last["event"] == "finished":
                        report = await collect(files, work, data)
                        print(json.dumps(report, ensure_ascii=False, indent=2))
                        await reclaim(files, report, data)
                        return
            await asyncio.sleep(1)
        raise TimeoutError("未收到完整记录，请解锁后运行 --resume。")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sample", type=Path)
    parser.add_argument("--resume", action="store_true")
    with scratch("iphone-benchmark") as folder:
        asyncio.run(compare(folder, parser.parse_args()))
