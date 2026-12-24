"""Private OBS HDR10 acceptance test over paired Wi-Fi or USB. No signing or mounting.

Run with --sample clip.mkv or --video full-range-pq.mp4 --audio six-pcm.mkv.
Once staged, tap the OBS test in FrameShrink, wait for progress and lock the device.
If disconnected, --resume uses the device's verified input; no local media is kept.
Use --native-cpu to request the bundled engine on build 212 or later.
Build 213 and later must also report every completed MKV attempt.
With build 214, --split-mib or --split-seconds requests a second, lossless
split of the original under the same background task.
"""
import argparse
import asyncio
from fractions import Fraction
import hashlib
import json
import math
from pathlib import Path
import subprocess
import sys

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tools import iphone_trial as trial
from tools.artifact_cleanup import scratch


ROOT = "/Library/Caches/FrameShrink-OBS-211"
BUILD = trial.CURRENT
NATIVE_ENCODER = "HEVC Main 10 · FFmpeg / libx265"
# A two-minute HDR clip can take half an hour per CPU pass, with up to three passes.
WAIT_SECONDS = 2 * 60 * 60


def fixture(work, video, audio):
    """Use the first two minutes of a full-range BT.2020 PQ clip and six OBS tracks."""
    output = work / "input.mkv"
    src = streams(video)["streams"]
    first = next(s for s in src if s["codec_type"] == "video")
    if [first.get(k) for k in ("color_range", "color_transfer", "color_primaries")] != ["pc", "smpte2084", "bt2020"]:
        raise ValueError("合成样片需要全范围 BT.2020 PQ 素材")
    command = [
        "ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "error", "-n", "-i", video, "-i", audio,
        "-t", "120", "-map", "0:v:0", "-map", "1:a", "-map_metadata", "-1", "-map_chapters", "-1",
        "-vf", "scale=2560:1600:in_range=full:out_range=limited,format=yuv420p10le",
        "-color_range", "tv", "-colorspace", "bt2020nc", "-color_primaries", "bt2020", "-color_trc", "smpte2084",
        "-c:v", "libx265", "-preset", "ultrafast", "-x265-params",
        "pools=12:log-level=error:hdr10=1:repeat-headers=0:master-display=G(13250,34500)B(7500,3000)"
        "R(34000,16000)WP(15635,16450)L(10000000,1):max-cll=1000,400:keyint=120:bframes=3:bitrate=26000",
        "-c:a", "copy",
    ]
    for n in range(6):
        command.extend([f"-metadata:s:a:{n}", f"title=Track{n + 1}"])
    subprocess.run(command + ["-disposition:a:0", "default", "-metadata", "title=FrameShrink-OBS-HDR10", output],
                   check=True)
    return output


def streams(path):
    return json.loads(subprocess.check_output([
        "ffprobe", "-v", "error", "-show_format", "-show_streams", "-of", "json", path
    ], timeout=90))


def inventory(path):
    info = streams(path)
    video, *tracks = info["streams"]
    if ("matroska" not in info["format"]["format_name"] or len(tracks) != 6
            or any(s.get("codec_name") != "pcm_f32le" or s.get("bits_per_sample") != 32 for s in tracks)
            or [video.get(k) for k in ("codec_name", "profile", "color_transfer", "color_primaries", "color_space")]
            != ["hevc", "Main 10", "smpte2084", "bt2020", "bt2020nc"]):
        raise ValueError("需要单条 HEVC Main 10、BT.2020 PQ 视频和六条 32 位浮点 PCM 的 MKV")
    duration = float(info["format"]["duration"])
    if not 0 < duration <= 600:
        raise ValueError("请使用 10 分钟以内的验收样片")
    return duration, video, tracks


def inspect(path):
    duration, video, tracks = inventory(path)
    static = []
    for offset in [0, duration / 4, duration / 2, duration * .75, max(0, duration - 1)]:
        values = trial._probe_hdr10(path, round(offset, 6))
        if set(values) != {"mastering_display", "content_light"}:
            raise ValueError(f"{offset:g} 秒附近缺少 HDR10 静态元数据")
        static.append(values)

    def describe(s, keys):
        result = {key: s.get(key) for key in keys}
        result.update({name: s.get("tags", {}).get(name) for name in ("title", "language")})
        return result

    picture = describe(video, trial.VIDEO)
    picture["presentation_sha256"] = trial._presentation_digest(path, Fraction(video["time_base"]))
    picture["decoded_frames"] = trial._full_decode(path, all_audio=True)
    audio = []
    for i, stream in enumerate(tracks):
        record = describe(stream, trial.AUDIO)
        record["packets"] = trial._audio_packets(path, Fraction(stream["time_base"]), i)
        audio.append(record)
    return {"video": picture, "audio": audio, "hdr10": static}


def audit_pair(source, output, cap):
    a, b = inspect(source), inspect(output)
    size = output.stat().st_size
    checks = {"size": 0 < size < cap, "video": a["video"] == b["video"], "hdr10": a["hdr10"] == b["hdr10"]}
    for i, (before, after) in enumerate(zip(a["audio"], b["audio"]), 1):
        checks[f"audio_{i}"] = before == after
    return {"source": a, "output": b, "bytes": size, "cap": cap, "checks": checks, "strict_match": all(checks.values())}


def digest(path):
    with path.open("rb") as data:
        return hashlib.file_digest(data, "sha256").hexdigest()


def _valid_seconds(value):
    return type(value) in (int, float) and 0 < value < math.inf


def _check_passes(end, cap, lock):
    """The phone records complete MKVs, including the six original audio tracks."""
    passes, count = end.get("passes"), end.get("attempts")
    if (type(count) is not int or not 1 <= count <= 3
            or not isinstance(passes, list) or len(passes) != count):
        raise ValueError("逐轮记录缺失或与编码轮数不符")
    previous_budget = cap
    total = 0
    for index, item in enumerate(passes, 1):
        if not isinstance(item, dict):
            raise ValueError(f"第 {index} 轮记录格式异常")
        budget, size, seconds = (item.get(k) for k in ("videoBudget", "bytes", "seconds"))
        if type(budget) is not int or not 0 < budget < previous_budget:
            raise ValueError(f"第 {index} 轮视频预算无效或重试时未降低")
        if type(size) is not int or size <= 0:
            raise ValueError(f"第 {index} 轮成品大小无效")
        if index < count and size < cap:
            raise ValueError(f"第 {index} 轮成品已低于上限，不应重试")
        if not _valid_seconds(seconds):
            raise ValueError(f"第 {index} 轮耗时无效")
        previous_budget = budget
        total += seconds
    if passes[-1]["bytes"] != end["bytes"]:
        raise ValueError("末轮大小与实际成品不符")
    if total > end["elapsed"] + 1e-6:
        raise ValueError("逐轮耗时之和超过总耗时")
    previous = 1
    for row in lock:
        if row["event"] == "progress" and "attempt" in row:
            attempt = row["attempt"]
            if type(attempt) is not int or not previous <= attempt <= count:
                raise ValueError("进度记录与编码轮次不符")
            previous = attempt


def evidence(rows, plan, *, native_cpu=False, build=None):
    verified, = [r for r in rows if r["event"] == "verified"]
    if any(verified.get(k) != plan[k] for k in ("bytes", "cap", "sha256")):
        raise ValueError("设备样片校验不匹配")
    lock = [r for r in rows if r["phase"] == "lock"]
    end, = [r for r in lock if r["event"] == "completed"]
    starts = [r for r in lock if r["event"] == "start"]
    requires_passes = build is not None and build >= 213
    # Older stock builds do not record nativeCPU. They must still prove hardware.
    unique_start = len(starts) == 1 and lock.index(starts[0]) < lock.index(end)
    if native_cpu:
        matched = (unique_start and starts[0].get("nativeCPU") is True
                   and end.get("hardware") is False and end.get("encoder") == NATIVE_ENCODER)
    else:
        matched = (unique_start and starts[0].get("nativeCPU", False) is False
                   and (not requires_passes or "nativeCPU" in starts[0])
                   and end.get("hardware") is True and end.get("encoder") == "HEVC")
    if (type(end.get("bytes")) is not int or not 0 < end["bytes"] < plan["cap"]
            or not _valid_seconds(end.get("elapsed"))):
        raise ValueError("设备报告的大小或耗时异常")
    # Offline, unversioned historical logs can still supply lock evidence.
    # A live run always passes the installed build, including on --resume.
    if requires_passes or "passes" in end:
        _check_passes(end, plan["cap"], lock)
    stats = {key: trial._evidence(lock, end, key) for key in ("background", "protectedUnavailable")}
    stats["build"] = build
    stats["passes_verified"] = "passes" in end
    stats["first_attempt"] = end["attempts"] == 1 if stats["passes_verified"] else None
    stats["requested_engine"] = "ffmpeg_cpu" if native_cpu else "hardware"
    stats["engine_verified"] = matched
    # Do not accept a foreground completion or an intervening return to the foreground.
    observed = [row for row in lock if row["event"] in ("progress", "completed")]
    first = next((i for i, r in enumerate(observed) if r["protectedUnavailable"]), len(observed))
    tail = observed[first:]
    # The progress bar also moves during remux. Only new encoded frames
    # within one attempt prove that encoding continued while locked.
    encoding = [dict(r, progress=r["frames"]) for r in tail
                if r["event"] == "progress" and r.get("frames", 0) > 0]
    stats["frame_evidence"] = trial._evidence(encoding, end, "protectedUnavailable")
    stats["locked_to_finish"] = bool(tail and all(r["background"] and r["protectedUnavailable"] for r in tail)
                                     and stats["frame_evidence"]["progress_increased"])
    stats["export"] = end
    return stats


async def collect_parts(files, work, plan, rows):
    start, = [r for r in rows if r["event"] == "splitStarted"]
    end, = [r for r in rows if r["event"] == "splitCompleted"]
    count = end["count"]
    if (type(count) is not int or not 1 <= count <= 10_000 or not _valid_seconds(end["elapsed"])
            or (start["cap"], start["micros"]) != (plan["splitBytes"], plan["splitMicros"])):
        raise ValueError("设备拆分记录异常")
    folder = ROOT + "/parts"
    names = [f"part-{i+1:05d}.mkv" for i in range(count)]
    if set(await files.listdir(folder)) != set(names):
        raise ValueError("设备拆分目录与记录不符")
    outputs = work / "parts"
    outputs.mkdir(exist_ok=True)
    lengths = {}
    for name in names:
        st = await files.stat(folder + "/" + name)
        length = int(st["st_size"])
        if (st["st_ifmt"] != "S_IFREG" or length <= 0
                or (plan["splitBytes"] and length >= plan["splitBytes"])):
            raise ValueError("分段超过预定大小或文件异常")
        dest = outputs / name
        await files.pull(folder + "/" + name, str(dest), progress_bar=False)
        if dest.stat().st_size != length:
            raise ValueError("分段传输不完整")
        lengths[name] = length
    return lengths


async def reclaim(files, plan, data, size, parts=None):
    expected = {"input.mkv": plan["bytes"], "plan.json": None, "events.jsonl": len(data)}
    if size:
        expected["lock.mkv"] = size
    names = set(expected) | ({"parts"} if parts else set())
    if (set(await files.listdir(ROOT)) != names
            or json.loads(await files.get_file_contents(ROOT + "/plan.json")) != plan
            or await files.get_file_contents(ROOT + "/events.jsonl") != data):
        raise ValueError("设备记录已变化，保留测试目录")
    for name, length in expected.items():
        st = await files.stat(ROOT + "/" + name)
        if st["st_ifmt"] != "S_IFREG" or (length is not None and int(st["st_size"]) != length):
            raise ValueError("设备测试文件不符，暂不删除")
    if parts:
        folder = ROOT + "/parts"
        if (set(parts) != {f"part-{i+1:05d}.mkv" for i in range(len(parts))}
                or set(await files.listdir(folder)) != set(parts)):
            raise ValueError("设备分段目录已变化")
        for name, length in parts.items():
            st = await files.stat(folder + "/" + name)
            if st["st_ifmt"] != "S_IFREG" or int(st["st_size"]) != length:
                raise ValueError("设备分段文件已变化")
        for name in parts:
            await files.rm_single(folder + "/" + name)
        await files.rm_single(folder)
    for name in expected:
        await files.rm_single(ROOT + "/" + name)
    if not await files.listdir(ROOT):
        await files.rm_single(ROOT)


async def stage(files, source, plan, resume):
    """Publish the plan last. A partial transfer must never expose a runnable job."""
    exists = await files.exists(ROOT)
    if exists and not resume:
        raise ValueError("已有测试，使用 --resume 继续读取")
    names = set(await files.listdir(ROOT)) if exists else set()
    if "plan.json" in names:
        current = json.loads(await files.get_file_contents(ROOT + "/plan.json"))
        if plan and plan != current:
            raise ValueError("已传样片与本机不一致，保留原任务")
        return current
    if not source or not plan:
        raise ValueError("尚未传完样片，请指定相同的 --sample 和 --mib 并加 --resume")
    if names - {"input.part", "input.mkv", "plan.part"} or {"input.part", "input.mkv"} <= names:
        raise ValueError("设备目录内容异常，保留原任务")
    if not exists:
        await files.makedirs(ROOT)
    part = ROOT + "/input.part"
    final = ROOT + "/input.mkv"
    if "input.mkv" in names:
        stat = await files.stat(final)
        if stat["st_ifmt"] != "S_IFREG" or int(stat["st_size"]) != plan["bytes"]:
            raise ValueError("手机样片大小不匹配")
        # Read the full prefix. The existing file is exactly as long as the local one.
        await trial._resume_part(files, final, source)
    else:
        if "input.part" in names:
            await trial._resume_part(files, part, source)
        else:
            await files.push(str(source), part, progress_bar=False)
        if int((await files.stat(part))["st_size"]) != plan["bytes"]:
            raise ValueError("手机样片传输不完整")
        await files.rename(part, final)
    manifest = json.dumps(plan).encode()
    pending = ROOT + "/plan.part"
    if "plan.part" in names:
        stat = await files.stat(pending)
        if (stat["st_ifmt"] != "S_IFREG" or int(stat["st_size"]) > len(manifest)
                or not manifest.startswith(await files.get_file_contents(pending))):
            raise ValueError("未传完的测试计划与本机不匹配")
    await files.set_file_contents(pending, manifest)
    await files.rename(pending, ROOT + "/plan.json")
    return plan


async def _await_result(files, timeout=WAIT_SECONDS, *, split=False):
    try:
        async with asyncio.timeout(timeout):
            while True:
                if await files.exists(ROOT + "/events.jsonl"):
                    data = await files.get_file_contents(ROOT + "/events.jsonl")
                    rows = [json.loads(row) for row in data.split(b"\n")[:-1]]
                    if rows and (rows[-1]["event"] in ("finished", "stopped")
                                 or (not split and rows[-1]["event"] == "completed")):
                        return data, rows
                await asyncio.sleep(2)
    except TimeoutError as exc:
        raise TimeoutError("等待测试记录超时，手机任务已保留，请沿用相同版本和引擎加 --resume 续测。") from exc


async def run(work, args):
    source, plan = args.sample, None
    if args.video or source:
        if args.video:
            source = fixture(work, args.video, args.audio)
        inventory(source)
        plan = {"sha256": digest(source), "bytes": source.stat().st_size, "cap": args.mib * 1048576}
        split, seconds = getattr(args, "split_mib", 0), getattr(args, "split_seconds", 0)
        if split or seconds:
            if (args.build < 214 or not 0 <= split * 1048576 < plan["bytes"]
                    or not 0 <= seconds <= 86400):
                raise ValueError("拆分测试需要 214 或更新版及有效的上限")
            plan.update(splitBytes=split * 1048576, splitMicros=seconds * 1000000)
        if args.native_cpu:
            plan["nativeCPU"] = True
        if not 0 < plan["cap"] < plan["bytes"]:
            raise ValueError("上限必须为正且小于原片大小")
    async with trial.connect(args.build, wifi=args.wifi) as files:
        plan = await stage(files, source, plan, args.resume)
        if plan.get("nativeCPU", False) is not args.native_cpu:
            raise ValueError("设备上的引擎选择不符，请保持原有 --native-cpu 设置再续测。")
        print("本轮使用 FFmpeg 和 libx265。" if args.native_cpu else "本轮验证硬件编码。", flush=True)
        print("在帧度中点「开始 OBS 六轨锁屏测试」，有进度后锁屏。", flush=True)
        splitting = "splitBytes" in plan
        data, rows = await (_await_result(files, split=True) if splitting else _await_result(files))
        if rows[-1]["event"] == "stopped":
            produced = next((r["bytes"] for r in rows if r["event"] == "completed"), None)
            await reclaim(files, plan, data, produced)
            raise ValueError(rows[-1]["error"])
        stats = evidence(rows, plan, native_cpu=args.native_cpu, build=args.build)
        if source is None:
            source = work / "input.mkv"
            await files.pull(ROOT + "/input.mkv", str(source), progress_bar=False)
        if digest(source) != plan["sha256"]:
            raise ValueError("本地参考样片校验失败")
        output = work / "lock.mkv"
        await files.pull(ROOT + "/lock.mkv", str(output), progress_bar=False)
        if output.stat().st_size != stats["export"]["bytes"]:
            raise ValueError("成品传输不完整")
        # The process can be suspended just after 'completed' but before 'finished'.
        latest = await files.get_file_contents(ROOT + "/events.jsonl")
        if latest != data and latest.startswith(data) and latest[len(data):].count(b"\n") == 1:
            extra = json.loads(latest[len(data):])
            if extra.get("event") == "finished" and extra.get("phase") == "done":
                data = latest
        if splitting:
            parts = await collect_parts(files, work, plan, rows)
            await reclaim(files, plan, data, output.stat().st_size, parts)
        else:
            await reclaim(files, plan, data, output.stat().st_size)
    report = audit_pair(source, output, plan["cap"])
    if splitting:
        from tools.verify_mobile_parts import audit
        report["split"] = audit(source, work / "parts", plan["splitBytes"], plan["splitMicros"])
    end = stats["export"]
    passed = (report["strict_match"] and stats["locked_to_finish"] and stats["engine_verified"]
              and end.get("codedFrames") == report["output"]["video"]["decoded_frames"])
    print(json.dumps({"passed": passed, "device": stats, "media": report}, ensure_ascii=False, indent=2))
    return passed


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    parser.add_argument("--resume", action="store_true")
    mode.add_argument("--video", type=Path)
    mode.add_argument("--sample", type=Path)
    parser.add_argument("--audio", type=Path)
    parser.add_argument("--wifi", action="store_true")
    parser.add_argument("--native-cpu", action="store_true",
                        help="指定 CPU 测试，核对帧度实际使用了 FFmpeg 和 libx265")
    parser.add_argument("--build", type=int, choices=tuple(b for b in trial.VERSIONS if b >= 211), default=BUILD)
    parser.add_argument("--split-mib", type=int, default=0)
    parser.add_argument("--split-seconds", type=int, default=0)
    parser.add_argument("--mib", type=int, default=1216)
    options = parser.parse_args()
    if options.native_cpu and options.build < 212:
        parser.error("内置引擎测试需要帧度 0.2.12 或更新版本")
    if not (options.video or options.sample or options.resume):
        parser.error("请指定 --sample、--video 或 --resume")
    if bool(options.video) != bool(options.audio):
        parser.error("--video 与 --audio 必须一起使用")
    with scratch("iphone-obs") as folder:
        raise SystemExit(0 if asyncio.run(run(folder, options)) else 1)
