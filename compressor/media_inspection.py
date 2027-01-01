"""Optional read-only tools. Never substitute their summaries for the full merge verifier."""
from contextlib import ExitStack, closing
import hashlib
import json
from pathlib import Path
import re
import subprocess
import tempfile

from . import engine, hardware
from .media import probe


# Use technical fields only. MediaInfo also emits per-recording IDs, timestamps,
# packet counts, encoder settings, paths and measured statistics.
SPEC_FIELDS = (
    "@type", "Format", "Format_Profile", "Format_Level", "Format_Tier", "Format_Version",
    "Format_Settings_Endianness", "Format_Settings_Sign", "CodecID", "Width", "Height",
    "PixelAspectRatio", "Rotation", "FrameRate_Mode", "FrameRate", "FrameRate_Num", "FrameRate_Den",
    "BitDepth", "ColorSpace", "ChromaSubsampling", "ScanType", "ScanOrder", "colour_range",
    "colour_primaries", "transfer_characteristics", "matrix_coefficients", "HDR_Format",
    "HDR_Format_Version", "HDR_Format_Profile", "HDR_Format_Level", "HDR_Format_Compatibility",
    "MasteringDisplay_ColorPrimaries", "MasteringDisplay_Luminance", "MaxCLL", "MaxFALL",
    "Channels", "ChannelLayout", "ChannelPositions", "SamplingRate", "Compression_Mode",
    "Language", "Default", "Forced",
)


def _tool(name):
    tool = hardware._resolve_executable(name)
    if not tool or not Path(tool).is_absolute() or not Path(tool).is_file():
        raise RuntimeError(f"未找到 {name}。请安装可选命令行组件后重试。")
    return tool


def _text(name, args, cancel):
    command = [_tool(name), *args]
    output, size = [], 0
    try:
        with closing(engine._lines(command, cancel, getattr(cancel, "percent", 100), timeout_seconds=180)) as lines:
            for line in lines:
                size += len(line) + 1
                if size > 8 * 1024 * 1024:
                    raise RuntimeError("技术信息超过 8 MiB，不能可靠解析。")
                output.append(line)
    except (RuntimeError, TimeoutError) as exc:
        engine._check_cancel(cancel)
        raise RuntimeError(f"{name} 无法完成检查。{exc}") from exc
    return "\n".join(output)


def _technical(info, tracks):
    rows = [t for t in tracks if t.get("@type") in {"General", "Video", "Audio", "Text"}]
    if not rows or rows[0].get("@type") != "General" or not rows[0].get("Format"):
        raise ValueError("MediaInfo 未提供完整封装信息。")
    for kind, kind_ff, fields in (("Video", "video", (("Width", "width"), ("Height", "height"))),
                                  ("Audio", "audio", (("Channels", "channels"), ("SamplingRate", "sample_rate")))):
        left = [t for t in rows if t["@type"] == kind]
        right = [s for s in info.streams if s["codec_type"] == kind_ff and
                 not s.get("disposition", {}).get("attached_pic")]
        if len(left) != len(right):
            raise ValueError(f"MediaInfo 与 FFprobe 的 {kind} 轨道数量不同。")
        for t, s in zip(left, right):
            if not t.get("Format"):
                raise ValueError(f"MediaInfo 未识别轨道 #{s['index']} 的格式。")
            for mk, fk in fields:
                if not s.get(fk) or str(t.get(mk)) != str(s[fk]):
                    raise ValueError(f"轨道 #{s['index']} 的 {mk} 不一致或缺失，"
                                     f"MediaInfo {t.get(mk)}，FFprobe {s.get(fk)}。")
            if t.get("BitDepth") and s.get("codec_name", "").startswith("pcm_") and s.get("bits_per_sample"):
                if str(t["BitDepth"]) != str(s["bits_per_sample"]):
                    raise ValueError(f"轨道 #{s['index']} 的 PCM 位深不一致。")
    return [{k: str(row[k]) for k in SPEC_FIELDS if k in row} for row in rows]


def crosscheck(infos, progress, cancel):
    reference = None
    for i, info in enumerate(infos, 1):
        engine._check_cancel(cancel)
        progress(.05, f"MediaInfo 交叉核对第 {i} / {len(infos)} 段…")
        text = _text("mediainfo", ["--Output=JSON", "--Language=raw", info.path], cancel)
        try:
            current = _technical(info, json.loads(text)["media"]["track"])
        except (TypeError, AttributeError, KeyError, ValueError) as exc:
            raise ValueError(f"第 {i} 段 MediaInfo 检查失败。{exc}") from exc
        if reference is None:
            reference = current
        elif reference != current:
            differences = []
            if len(reference) != len(current):
                differences.append(f"轨道数量不同，{len(reference)-1} → {len(current)-1}")
            for j, (a, b) in enumerate(zip(reference, current)):
                for field in SPEC_FIELDS:
                    if a.get(field) != b.get(field):
                        differences.append(f"{j} {a['@type']} · {field}　{a.get(field, '缺失')} → {b.get(field, '缺失')}")
            raise ValueError(f"第 {i} 段与第 1 段的 MediaInfo 规格不同，整组已拒绝。\n" + "\n".join(differences))
    return "\n\nMediaInfo 交叉检查通过\n" + "\n".join(
        "  ".join(f"{k}={v}" for k, v in row.items()) for row in reference)


def _extract(info, target, name, cancel):
    # Stream Annex B to the parser without writing a second copy of the movie.
    # Only the metadata document and error messages go to temporary storage.
    tool = _tool(name)
    cmd = [engine._tool("ffmpeg"), "-nostdin", "-loglevel", "error", "-xerror", "-err_detect", "explode",
           "-i", info.path, "-map", f"0:{info.video['index']}", "-c:v", "copy",
           "-bsf:v", "hevc_mp4toannexb", "-f", "hevc", "pipe:1"]
    verb = "extract-rpu" if name == "dovi_tool" else "extract"
    with tempfile.TemporaryFile() as errors, ExitStack() as stack:
        def launch(command, stdin, stdout):
            proc = subprocess.Popen(command, stdin=stdin, stdout=stdout, stderr=errors,
                                    cwd=target.parent, creationflags=engine.CREATE_FLAGS)
            def finish():
                if proc.poll() is None:
                    proc.kill()
                proc.wait()
                if proc.stdout:
                    proc.stdout.close()
            stack.callback(finish)
            stack.enter_context(hardware.ResourceGovernor(proc, getattr(cancel, "percent", 100), cancel))
            return proc

        src = launch(cmd, subprocess.DEVNULL, subprocess.PIPE)
        reader = launch([tool, verb, "-o", str(target), "-"], src.stdout, subprocess.DEVNULL)
        src.stdout.close()
        for proc in (reader, src):
            while proc.poll() is None:
                engine._check_cancel(cancel)
                try:
                    proc.wait(timeout=.15)
                except subprocess.TimeoutExpired:
                    continue
            engine._check_cancel(cancel)
            if proc.returncode or not target.is_file() or not target.stat().st_size:
                errors.seek(0)
                raise RuntimeError(f"{name} 未能提取有效元数据。请检查格式和工具版本。\n" +
                                   errors.read(2048).decode("utf-8", "replace"))


def _metadata_summary(path, name, cancel):
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            engine._check_cancel(cancel)
            digest.update(chunk)
    if name == "dovi_tool":
        summary = _text(name, ["info", "-i", str(path), "--summary"], cancel)
        if not re.search(r"Frames:\s*[1-9]\d*", summary):
            raise ValueError("Dolby Vision 的 RPU 没有有效帧信息。")
    else:
        profile, count, scenes = _hdr10plus_summary(path, cancel)
        summary = f"HDR10+ 档次 {profile}，{count:,} 条帧记录，{scenes:,} 个场景。"
    return f"{summary}\n提取元数据的 SHA-256　{digest.hexdigest()}"


def _hdr10plus_summary(path, cancel):
    """Parse hdr10plus_tool's indented export one frame at a time, including long clips."""
    profile, count, scenes = None, 0, 0
    inside = False
    frame = []
    with path.open(encoding="utf8") as src:
        for line in src:
            if not inside:
                if line.startswith('    "HDR10plusProfile":'):
                    profile = json.loads(line.split(":", 1)[1].strip().rstrip(","))
                elif line.rstrip() == '  "SceneInfo": [':
                    inside = True
                continue
            if line.rstrip() in ("  ],", "  ]") and not frame:
                if profile and count:
                    return profile, count, scenes
                break
            frame.append(line)
            if len(frame) > 4096:
                break
            if line.rstrip() not in ("    },", "    }"):
                continue
            engine._check_cancel(cancel)
            entry = json.loads("".join(frame).rstrip().rstrip(","))
            frame.clear()
            if not isinstance(entry.get("SequenceFrameIndex"), int) or not isinstance(entry.get("SceneFrameIndex"), int):
                break
            count += 1
            scenes += int(entry["SceneFrameIndex"] == 0)
    raise ValueError("无法读取 HDR10+ 工具输出的档次及帧信息。")


def inspect_dynamic(path, name, progress, cancel):
    if name not in {"hdr10plus_tool", "dovi_tool"}:
        raise ValueError("未知的 HDR 分析工具。")
    engine._check_cancel(cancel)
    _tool(name)
    info = probe(path, ffprobe=engine._tool("ffprobe"), exact=False, cancel=cancel)
    if info.video.get("codec_name") != "hevc" or info.suffix not in {".mkv", ".mov", ".mp4", ".m4v"}:
        raise ValueError("HDR 专项检查支持 MKV、MP4、MOV、M4V 中的 HEVC 主视频轨。")
    progress(.1, f"使用 {name} 读取整段 HEVC 动态元数据…")
    with tempfile.TemporaryDirectory(prefix="frameshrink-hdr-") as work:
        target = Path(work) / ("rpu.bin" if name == "dovi_tool" else "metadata.json")
        _extract(info, target, name, cancel)
        progress(.9, "核对动态元数据摘要…")
        summary = _metadata_summary(target, name, cancel)
    fp = info.raw["source_fingerprint"]
    stat = Path(info.path).stat()
    if (stat.st_size, stat.st_mtime_ns) != (fp["size"], fp["mtime_ns"]):
        raise RuntimeError("检查期间源视频已变化，请重试。")
    return f"{Path(info.path).name} · 主视频轨 #{info.video['index']} · {name}\n{summary}\n仅分析原片，未更改文件。"
