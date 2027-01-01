"""Ordered stream-copy joins. A failed check never publishes a partial movie."""
from contextlib import ExitStack
from dataclasses import replace
from pathlib import Path
import os
import shutil
import tempfile

from . import engine as e
from .isobmff import chapter_stream_indices
from .journal import JobJournal
from .matroska import preserve_container_hdr
from .media import _json_command, finite_number, probe
from .merge_check import PacketCheck, scan
from .merge_spec import differences
from .planner import build_plan
from .splitter import _escape


def _probe(path, cancel):
    e._check_cancel(cancel)
    tool = e._tool("ffprobe")
    info = probe(path, ffprobe=tool, exact=False, cancel=cancel)
    if not info.video or info.duration <= 0 or not info.size or info.raw.get("frame_probe_warning"):
        raise ValueError(f"{path} 无法完整读取视频规格或时长。")
    if not info.suffix or any(c in info.path for c in "\r\n"):
        raise ValueError(f"文件名需要有效的封装扩展名且不能含换行符。{path}")
    if [s.get("index") for s in info.streams] != list(range(len(info.streams))):
        raise ValueError(f"{path} 的轨道编号有缺失或重复，不能保证轨道顺序。")
    for stream in info.streams:
        if not stream.get("codec_name") or stream["codec_name"] == "unknown":
            raise ValueError(f"{path} 的轨道 #{stream['index']} 编码无法识别，无法安全合并。")
        if stream.get("extradata_size") and not stream.get("extradata_hash"):
            raise ValueError(f"{path} 的轨道 #{stream['index']} 无法读取编码初始化数据。")
    fmt = info.raw["format"]
    options = []
    for key in ("programs", "stream_groups"):
        if fmt.get("nb_" + key):
            options.append("-show_" + key)
    if options:
        more = _json_command([tool, "-v", "error", *options, "-of", "json", info.path], cancel)
        for key in ("programs", "stream_groups"):
            if fmt.get("nb_" + key):
                info.raw[key] = more[key]
    info.raw["merge_chapter_streams"] = chapter_stream_indices(info)
    return info


def _unchanged(infos):
    for info in infos:
        stat = Path(info.path).stat()
        fp = info.raw["source_fingerprint"]
        if (stat.st_size, stat.st_mtime_ns) != (fp["size"], fp["mtime_ns"]):
            raise RuntimeError(f"处理期间源视频已变化，请等录制完成后重试。\n{info.path}")


def _describe(infos):
    first = infos[0]
    rows = [f"{i:02d}　{Path(info.path).name}　{info.duration:.3f} 秒　"
            f"{info.size * 8 / info.duration / 1000:,.0f} kb/s　"
            f"{getattr(info, 'verification_backend', 'ffprobe')}" for i, info in enumerate(infos, 1)]
    rows += ["", f"封装 {first.suffix}　共 {len(first.streams)} 轨　音轨 {len(first.audios)} 条"]
    if any(info.raw.get("merge_priming") for info in infos):
        rows.insert(0, "音轨含编码预填充。保留原包时，忽略时间戳的播放器可能在接缝处播放少量填充音频。\n")
    for s in first.streams:
        text = [f"#{s['index']}", s.get("codec_name"), s.get("profile")]
        if s["codec_type"] == "video":
            text.extend((f"{s['width']}×{s['height']}", s.get("r_frame_rate"), "fps",
                         s.get("pix_fmt"), s.get("color_primaries"), s.get("color_transfer"), s.get("color_range")))
        if s["codec_type"] == "audio":
            text.extend((s.get("sample_fmt"), f"{s.get('sample_rate')} Hz", f"{s.get('channels')} 声道",
                         s.get("channel_layout")))
        rows.append("  ".join(str(v) for v in text if v))
    return "\n".join(rows)


def _inspect(paths, progress, cancel, check=None, *, mediainfo=False):
    if len(paths) < 2:
        raise ValueError("请至少添加两段视频。")
    infos, problems = [], []
    for i, path in enumerate(paths, 1):
        progress(.05 * (i - 1) / len(paths), f"读取第 {i} / {len(paths)} 段的封装和全部轨道…")
        try:
            info = _probe(path, cancel)
        except Exception as exc:
            e._check_cancel(cancel)
            raise ValueError(f"第 {i} 段 {Path(path).name}\n{exc}") from exc
        if infos:
            diff = differences(infos[0], info)
            if diff:
                problems.append(f"第 {i} 段　{path}\n" + "\n".join(diff))
        infos.append(info)
    if problems:
        raise ValueError(f"规格不同，整组已拒绝。以第 1 段为基准\n{infos[0].path}\n\n" + "\n\n".join(problems))
    extra_report = ""
    if mediainfo:
        from .media_inspection import crosscheck
        extra_report = crosscheck(infos, progress, cancel)
        _unchanged(infos)

    total = sum(x.duration for x in infos)
    offset = 0.
    for i, info in enumerate(infos, 1):
        def update(local, message):
            fraction = (offset + info.duration * local) / total
            progress(.05 + (.42 if check else .94) * fraction, f"第 {i} / {len(infos)} 段 · {message}")

        try:
            scan(info, update, cancel, check, offset)
        except Exception as exc:
            e._check_cancel(cancel)
            raise RuntimeError(f"第 {i} 段 {info.path}\n{exc}") from exc
        if i > 1:
            diff = differences(infos[0], info)
            if diff:
                problems.append(f"第 {i} 段　{info.path}\n" + "\n".join(diff))
        offset += info.duration
    _unchanged(infos)
    if problems:
        raise ValueError("全片规格不同，整组已拒绝。\n" + "\n\n".join(problems))
    return infos, extra_report


def compare_files(paths, progress, cancel, *, mediainfo=False):
    infos, extra = _inspect(paths, progress, cancel, mediainfo=mediainfo)
    return f"全部 {len(infos)} 段规格一致，已完成全片检查。\n\n" + _describe(infos) + extra


def _chapters(infos):
    offset = 0.
    for info in infos:
        start = finite_number(info.raw["format"].get("start_time"))
        for chapter in info.raw.get("chapters", []):
            a, b = (float(chapter[k]) - start for k in ("start_time", "end_time"))
            yield (offset + a, offset + b, chapter.get("tags", {}))
        offset += info.duration


def _command(infos, candidate):
    folder = candidate.parent
    first = infos[0]
    manifest = folder / "sources.ffconcat"
    with manifest.open("x", encoding="utf-8", newline="\n") as f:
        f.write("ffconcat version 1.0\n")
        for info in infos:
            path = Path(info.path).as_posix().replace("'", "'\\''")
            f.write(f"file 'file:{path}'\nduration {info.duration:.9f}\n")
    # AAC priming may overlap the previous tail. Permit the muxer to adjust
    # DTS, then enforce the payload and presentation timeline independently.
    cmd = [e._tool("ffmpeg"), "-hide_banner", "-nostdin", "-v", "error", "-n",
           "-progress", "pipe:1", "-nostats", "-copyts", "-noautorotate",
           "-f", "concat", "-safe", "0", "-auto_convert", "0", "-protocol_whitelist", "file",
           "-i", str(manifest),
           # The concat demuxer does not forward the original container tags.
           "-noautorotate", "-i", first.path]
    chapters = list(_chapters(infos))
    if chapters:
        metadata = folder / "chapters.ffmetadata"
        with metadata.open("x", encoding="utf-8", newline="\n") as f:
            f.write(";FFMETADATA1\n")
            for a, b, tags in chapters:
                f.write(f"[CHAPTER]\nTIMEBASE=1/1000000\nSTART={round(a * 1e6)}\nEND={round(b * 1e6)}\n")
                for name, value in tags.items():
                    f.write(f"{_escape(name)}={_escape(value)}\n")
        cmd += ["-f", "ffmetadata", "-i", str(metadata)]
    cmd += ["-copy_unknown", "-map_metadata", "1", "-map_chapters", "2" if chapters else "-1",
            "-c", "copy", "-copytb", "1", "-avoid_negative_ts", "disabled"]
    for slot, stream in enumerate(e._media_streams(first)):
        idx = stream["index"]
        flags = "+".join(k for k, v in stream.get("disposition", {}).items() if v)
        cmd += ["-map", f"0:{idx}", f"-map_metadata:s:{slot}", f"1:s:{idx}", f"-disposition:{slot}", flags or "0"]
        tag = stream.get("codec_tag_string")
        if first.suffix in {".mp4", ".mov", ".m4v"} and tag and "[" not in tag:
            cmd += [f"-tag:{slot}", tag]
    if first.suffix in {".mov", ".mp4", ".m4v"}:
        cmd += ["-movflags", "+use_metadata_tags"]
        brand = first.raw["format"].get("tags", {}).get("major_brand")
        if brand:
            cmd += ["-brand", brand]
        if first.suffix == ".m4v":
            cmd += ["-f", "mp4"]
    return [*cmd, str(candidate)]


def _verify(infos, actual, check, progress, cancel):
    scan(actual, lambda p, m: progress(.65 + .34 * p, "成品校验 · " + m), cancel, check, 0, output=True)
    check.finish()
    diff = differences(infos[0], actual, remux=True)
    if diff:
        raise RuntimeError("成品规格有变化，已放弃交付。\n" + "\n".join(diff))
    expected = list(_chapters(infos))
    observed = list(_chapters([actual]))
    if len(expected) != len(observed) or any(abs(a - c) > .0021 or abs(b - d) > .0021 or tags != actual_tags
            for (a, b, tags), (c, d, actual_tags) in zip(expected, observed)):
        raise RuntimeError("章节或章节时间轴变化，未交付。")


def final_suffix(source, settings):
    if settings and settings.mode in ("size", "quality") and settings.output_container != "source":
        return "." + settings.output_container.lstrip(".")
    return Path(source).suffix.lower()


def _process_merged(merged, dest, settings, devices, progress, cancel):
    # A resume manifest may not refer to a transient intermediate.
    settings = replace(settings, resume_segments=False)
    progress(.51, "合并已校验，正在按处理目标分析完整视频…")
    info = probe(merged, ffprobe=e._tool("ffprobe"), exact=True, cancel=cancel)
    plan = build_plan(info, settings)
    if plan.errors:
        raise ValueError("后续处理无法执行。\n" + "\n".join(plan.errors))
    device = None
    if (not plan.passthrough and settings.mode in ("size", "quality")
            and settings.acceleration in ("gpu", "mixed")):
        for d in devices:
            encoder = e.SOFTWARE.get(plan.video_codec) if d["kind"] == "cpu" else f"{plan.video_codec}_{d['kind']}"
            if encoder in d.get("encoders", []):
                device = d
                break
        if not device:
            raise ValueError("所选设备不支持合并后的编码，请重新选择设备。")
    result = e.run_job(plan, str(dest), lambda p, m: progress(.52 + .48 * p, m), cancel, device)
    return f"后续处理已完成，成品 {result['path']}\n报告 {result['report_path']}"


def merge_files(paths, output, progress, cancel, *, settings=None, devices=(), mediainfo=False):
    """Join into a new file on the destination volume, verify it, then publish."""
    e._check_cancel(cancel)
    dest = Path(output).expanduser().absolute()
    if not paths or len(paths) < 2:
        raise ValueError("请至少添加两段视频。")
    if os.path.lexists(dest):
        raise FileExistsError("输出文件已存在。请另选新文件名，不能覆盖原片或已有成品。")
    suffix = final_suffix(paths[0], settings)
    if dest.suffix.lower() != suffix:
        raise ValueError(f"输出扩展名应为 {suffix}。")
    if settings and dest.with_name(dest.name + ".report.json").exists():
        raise FileExistsError("已有同名处理报告，请更换成品名称。")
    notify = progress
    if settings:
        def progress(value, message):
            notify(value * .5, message)
    journal = JobJournal(dest)
    try:
        journal.write("合并", "\n".join([*map(str, paths), f"输出 {dest}"]))
        with ExitStack() as stack:
            check = PacketCheck(stack)
            infos, extra = _inspect(paths, progress, cancel, check, mediainfo=mediainfo)
            dest.parent.mkdir(parents=True, exist_ok=True)
            if shutil.disk_usage(dest.parent).free < sum(info.size for info in infos):
                raise RuntimeError("输出盘空间不足以保存合并文件。")
            work = Path(stack.enter_context(tempfile.TemporaryDirectory(dir=dest.parent, prefix=".frameshrink-merge-")))
            candidate = work / ("merged" + infos[0].suffix)
            total = sum(i.duration for i in infos)
            cmd = _command(infos, candidate)
            journal.write("原码流合并", _describe(infos) + extra)
            e._run_encode(cmd, total, lambda p, m: progress(.47 + p * .18, m), cancel,
                          getattr(cancel, "percent", 100), work, "按顺序复制全部轨道")
            preserve_container_hdr(infos[0].path, candidate)
            actual = _probe(candidate, cancel)
            _verify(infos, actual, check, progress, cancel)
            _unchanged(infos)
            if settings:
                result = _process_merged(candidate, dest, settings, devices, notify, cancel)
            else:
                e.publish_verified(candidate, dest, cancel)
                result = str(dest)
            report = (f"已无损合并 {len(infos)} 段　合并时长 {actual.duration:.3f} 秒\n{result}\n"
                      f"已核对 {sum(actual.packet_counts.values()):,} 个数据包。"
                      f"成品全片校验使用 {getattr(actual, 'verification_backend', 'ffprobe')}。\n\n"
                      + _describe(infos) + extra)
        journal.write("成功", report)
        return report
    except Exception as exc:
        journal.write("未完成", str(exc))
        raise
    finally:
        journal.close()
