"""Measure a FrameShrink comparison over USB or paired Wi-Fi. Never install, pair, or unlock.

Requires Python 3.11+, FFmpeg / ffprobe 7.1.1 with the original NVENC configuration
or --sample pointing at the identical fixture, and pymobiledevice3 11.77.5.
Use --wifi for the first paired device discovered on the network, --build 208 for
the older trial. audit_pair(source, output) works offline.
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


VERSIONS = {208: "0.2.8", 209: "0.2.9", 210: "0.2.10", 211: "0.2.11", 212: "0.2.12", 213: "0.2.13", 214: "0.2.14"}
CURRENT = 214


def root_for(build):
    if build not in VERSIONS:
        raise ValueError("未知的帧度测试版本")
    # Subsequent versions keep the 209 fixed-fixture protocol. The standalone HDR trial
    # uses a separate directory. The OBS fixture also allows a manual start.
    return f"/Library/Caches/FrameShrink-Trial-{min(209, build)}"


ROOT = root_for(CURRENT)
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


async def _device(wifi):
    if wifi:
        from pymobiledevice3.lockdown import create_using_mobdev2
        return await create_using_mobdev2(timeout=5)
    from pymobiledevice3 import usbmux
    from pymobiledevice3.lockdown import create_using_usbmux
    usb = [d for d in await usbmux.list_devices() if d.connection_type == "USB"]
    if len(usb) != 1:
        raise RuntimeError("请只连接一台目标 iPhone 或 iPad。")
    return await create_using_usbmux(serial=usb[0].serial, connection_type="USB", autopair=False)


@asynccontextmanager
async def connect(build=CURRENT, *, wifi=False):
    version = VERSIONS[build]
    from pymobiledevice3.services.installation_proxy import InstallationProxyService
    from pymobiledevice3.services.house_arrest import HouseArrestService
    async with await _device(wifi) as ld:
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


def summary(rows, *, build=CURRENT):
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
                  "presentation_sha256",
                  "color_transfer", "color_primaries", "chroma_location", "field_order",
                  "avg_frame_rate", "r_frame_rate", "rotation", "displaymatrix", "decoded_frames")
AUDIO = COMMON + ("sample_fmt", "sample_rate", "channels", "channel_layout", "bits_per_sample", "extradata_hash")
HDR10_FIELDS = {
    "Mastering display metadata": ("mastering_display", (
        "red_x", "red_y", "green_x", "green_y", "blue_x", "blue_y",
        "white_point_x", "white_point_y", "min_luminance", "max_luminance",
    )),
    "Content light level metadata": ("content_light", ("max_content", "max_average")),
}


def _hdr10_static(info):
    """Normalize static HDR values, including equal fractions with different scales."""
    if not info.get("frames"):
        raise ValueError("未能解码视频开头的画面，无法检查 HDR 元数据")
    values = {}
    for section in (*info.get("streams", []), *info["frames"]):
        for entry in section.get("side_data_list", []):
            kind = entry.get("side_data_type")
            if kind not in HDR10_FIELDS:
                continue
            key, fields = HDR10_FIELDS[kind]
            try:
                numbers = {field: Fraction(str(entry[field])) for field in fields}
            except (ValueError, KeyError, ZeroDivisionError) as error:
                raise ValueError(f"HDR 元数据无效或不完整（{kind}）") from error
            if any(value < 0 for value in numbers.values()):
                raise ValueError(f"HDR 元数据包含负值（{kind}）")
            normalized = {field: str(value) for field, value in numbers.items()}
            if key in values and values[key] != normalized:
                raise ValueError(f"视频开头的 HDR 静态元数据存在冲突（{kind}）")
            values[key] = normalized
    return values


def _probe_hdr10(path, offset=None):
    # MP4 can carry fields in the container and/or in HEVC SEI messages.
    # Inspect decoded frames at the start. _full_decode checks the full movie.
    data = subprocess.check_output([
        "ffprobe", "-v", "error", "-select_streams", "v:0", "-read_intervals",
        ("" if offset is None else str(offset)) + "%+#32",
        "-show_entries", "frame=pts:frame_side_data:stream_side_data", "-of", "json", path
    ], timeout=60)
    return _hdr10_static(json.loads(data))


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


def _audio_packets(path, time_base, index=0):
    cmd = ["ffprobe", "-v", "error", "-select_streams", f"a:{index}", "-show_packets",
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


def _full_decode(path, *, all_audio=False):
    # Pass through all decoded video frames without dropping/duplicating to CFR.
    progress = subprocess.check_output([
        "ffmpeg", "-v", "error", "-nostdin", "-xerror", "-progress", "pipe:1", "-i", path,
        "-map", "0:v:0", "-map", "0:a" if all_audio else "0:a:0", "-fps_mode", "passthrough", "-f", "null", "-"
    ], text=True, timeout=300)
    stats = dict(line.split("=", 1) for line in progress.splitlines() if "=" in line)
    if stats.get("progress") != "end" or int(stats.get("frame", 0)) <= 0:
        raise ValueError("全片解码未完成")
    return int(stats["frame"])


def _presentation_digest(path, time_base):
    """Compare display order, including B-frames and variable frame durations."""
    info = json.loads(subprocess.check_output([
        "ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "packet=pts,duration",
        "-of", "json", path
    ], timeout=120))
    ordered = sorted((int(pkt["pts"]), int(pkt["duration"])) for pkt in info["packets"])
    if not ordered:
        raise ValueError("视频轨缺少时间戳")
    digest = hashlib.sha256()
    for pts, duration in ordered:
        digest.update(f"{pts * time_base},{duration * time_base}\n".encode("ascii"))
    return digest.hexdigest()


def _media(path: Path) -> dict:
    fields = ("codec_type,codec_name,profile,level,codec_tag_string,duration_ts,duration,start_pts,time_base,"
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
    if video["codec_name"] == "hevc" or video.get("color_transfer") == "smpte2084":
        video["hdr10_static"] = _probe_hdr10(path)
    video["presentation_sha256"] = _presentation_digest(path, Fraction(video["time_base"]))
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
    original, rendered = source["video"], output["video"]
    if "hdr10_static" in original or "hdr10_static" in rendered:
        checks["video"]["hdr10_static"] = original.get("hdr10_static") == rendered.get("hdr10_static")
        if original.get("color_transfer") == "smpte2084":
            # Our HDR10 fixture requires both records. Two empty probes are not evidence.
            required = {key for key, _ in HDR10_FIELDS.values()}
            checks["video"]["hdr10_complete"] = all(
                required.issubset(video.get("hdr10_static", {})) for video in (original, rendered))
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


def _complete(last):
    # iOS may suspend immediately after closing the locked export. Its own
    # completion event is written after moving the finished file into place.
    return last["event"] == "finished" or (last["phase"] == "lock" and last["event"] == "completed")


async def collect(files, work, data, source=None, *, build=CURRENT):
    rows = [json.loads(s) for s in data.splitlines()]
    report = summary(rows, build=build)
    root = root_for(build)
    if source is None:
        source = work / "device-input.mp4"
        await files.pull(root + "/input.mp4", str(source), progress_bar=False)
    fixture(work, source)
    report["source"] = await asyncio.to_thread(_media, source)
    for name in PHASES:
        item = report[name]
        if item["event"] != "completed":
            continue
        target = work / (name + ".mp4")
        await files.pull(root + "/" + target.name, str(target), progress_bar=False)
        if target.stat().st_size != item["bytes"]:
            raise ValueError("拉取的成品大小不符")
        details = _compare_media(report["source"], await asyncio.to_thread(_media, target))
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
    if set(await files.listdir(root)) != set(expected):
        raise ValueError("手机测试目录已改变，已保留现场")
    recorded = await files.get_file_contents(root + "/events.jsonl")
    if recorded != data and recorded.startswith(data) and data.endswith(b"\n"):
        extra = recorded[len(data):].splitlines()
        last = json.loads(extra[0]) if len(extra) == 1 else {}
        if last.get("event") == "finished" and last.get("phase") == "done":
            data = recorded
            expected["events.jsonl"] = len(recorded)
    if recorded != data:
        raise ValueError("手机测试目录已改变，已保留现场")
    for name, size in expected.items():
        entry = await files.stat(root + "/" + name)
        if entry["st_ifmt"] != "S_IFREG" or int(entry["st_size"]) != size:
            raise ValueError("手机上的测试文件不符，已保留现场")
    for name in expected:
        await files.rm_single(root + "/" + name)
    if not await files.listdir(root):
        await files.rm_single(root)


async def _resume_part(files, part, clip):
    info = await files.stat(part)
    remaining = int(info["st_size"])
    if info["st_ifmt"] != "S_IFREG" or not 0 <= remaining <= clip.stat().st_size:
        raise ValueError("未完成的样片文件异常，已保留现场")
    # Read back the existing prefix before continuing at the same offset.
    handle = await files.fopen(part, "r+")
    try:
        with clip.open("rb") as stream:
            while remaining:
                chunk = stream.read(min(remaining, 4 * 1024 * 1024))
                if not chunk or await files.fread(handle, len(chunk)) != chunk:
                    raise ValueError("手机上的部分样片与原片不一致，已保留现场")
                remaining -= len(chunk)
            while chunk := stream.read(4 * 1024 * 1024):
                await files.fwrite(handle, chunk)
    finally:
        await files.fclose(handle)


async def _prepare(files, work, args, root):
    exists = await files.exists(root)
    if exists and not args.resume:
        raise RuntimeError("检测到已有任务，使用 --resume 继续读取。")
    names = set(await files.listdir(root)) if exists else set()
    if "input.mp4" in names:
        return args.sample  # Already published. Never restart a running trial.
    if names - {"input.part"}:
        raise ValueError("测试目录内容异常，已保留现场")
    clip = fixture(work, args.sample)
    if not exists:
        await files.makedirs(root)
    part = root + "/input.part"
    if "input.part" in names:
        await _resume_part(files, part, clip)
    else:
        await files.push(str(clip), part, progress_bar=False)
    if int((await files.stat(part))["st_size"]) != SIZE:
        raise ValueError("样片传输不完整，可使用 --resume 续传")
    await files.rename(part, root + "/input.mp4")
    return clip


async def compare(work, args):
    root = root_for(args.build)
    async with connect(args.build, wifi=args.wifi) as files:
        async with asyncio.timeout(600):
            clip = await _prepare(files, work, args, root)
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
                    if _complete(last):
                        report = await collect(files, work, data, clip, build=args.build)
                        print(json.dumps(report, ensure_ascii=False, indent=2))
                        await reclaim(files, report, data)
                        return
            await asyncio.sleep(1)
        raise TimeoutError("未收到完整记录，请解锁后运行 --resume。")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sample", type=Path)
    parser.add_argument("--resume", action="store_true", help="续传未完成样片或继续读取已有测试")
    parser.add_argument("--wifi", action="store_true", help="使用局域网发现的首台已配对设备，默认使用 USB")
    parser.add_argument("--build", type=int, choices=VERSIONS, default=CURRENT)
    with scratch("iphone-benchmark") as folder:
        options = parser.parse_args()
        try:
            asyncio.run(compare(folder, options))
        except Exception as exc:
            print(f"未完成。若连接中断，请解锁设备后沿用原参数加 --resume 重试。{exc}", file=sys.stderr)
            raise SystemExit(1) from exc
