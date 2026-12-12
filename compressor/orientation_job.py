"""Plan and publish a standalone rotation or mirror operation."""
from dataclasses import asdict, replace
from pathlib import Path
import tempfile
import time

from .checkpoint import _file_id, _write_report
from .media import finite_number
from .planner import Plan, SOURCE_SUFFIXES


def build_orientation_plan(info, settings):
    from .orientation import geometry

    pixel_mode = settings.orientation_method == "pixels"
    plan = Plan(info, settings, info.video.get("codec_name", ""), 0, [], [], None, 0, [], [], 0, info.suffix)
    if info.suffix not in SOURCE_SUFFIXES:
        plan.errors.append("旋转与镜像支持 MP4、MOV、M4V、MKV 和 WebM。")
    if not info.video:
        plan.errors.append("源文件缺少视频画面。")
    if type(settings.orientation_rotation) is not int or settings.orientation_rotation not in (0, 90, 180, 270):
        plan.errors.append("旋转角度须为 0°、90°、180° 或 270°。")
    if settings.orientation_mirror not in ("none", "horizontal", "vertical"):
        plan.errors.append("请选择左右镜像、上下镜像或关闭镜像。")
    if settings.orientation_method not in ("pixels", "metadata"):
        plan.errors.append("请选择写入画面像素或仅修改显示标记。")
    if not pixel_mode and info.suffix not in (".mp4", ".mov", ".m4v"):
        plan.errors.append("仅修改显示标记适用于 MP4、MOV 和 M4V；此素材可以选择写入画面像素。")
    if not 1 <= finite_number(settings.resource_percent) <= 100:
        plan.errors.append("资源占用目标必须为 1–100%。")
    if settings.resume_segments:
        plan.errors.append("断点续作适用于压缩任务，请关闭后再导出方向变换。")
    if plan.errors:
        return plan
    try:
        before = geometry(info, replace(settings, orientation_rotation=0, orientation_mirror="none"))
        after = geometry(info, settings)
    except ValueError as exc:
        plan.errors.append(str(exc))
        return plan
    coded = (info.video["width"], info.video["height"])
    plan.notes.append(f"源文件编码尺寸：{coded[0]} × {coded[1]}。")
    plan.notes.append(f"按播放方向排列的画面：{before[0]} × {before[1]} → {after[0]} × {after[1]}。")
    if pixel_mode:
        plan.notes.append(f"成品像素尺寸：{after[0]} × {after[1]}。需要变换像素时，以原视频编码无损重编；成品体积可能增加。")
    else:
        plan.notes.append(f"编码像素尺寸保留 {coded[0]} × {coded[1]}。播放方向取决于读取显示标记的软件。")
    plan.notes.append("按当前播放画面先旋转，再左右或上下镜像。音轨和字幕沿用原时间轴。")
    return plan


def run_orientation_job(plan, output_path, progress, cancel, telemetry):
    from .engine import _check_cancel, publish_verified
    from .orientation import orient_media

    source = Path(plan.info.path).resolve()
    output = Path(output_path).resolve()
    report_path = output.with_name(output.name + ".report.json")
    if output.exists() or report_path.exists():
        raise FileExistsError("成品或校验报告已存在，请使用新文件名。")
    start = time.perf_counter()
    before = source.stat()
    fingerprint = plan.info.raw.get("source_fingerprint")
    if fingerprint and (before.st_size, before.st_mtime_ns) != (fingerprint["size"], fingerprint["mtime_ns"]):
        raise RuntimeError("源文件在分析后发生变化，请重新分析。")
    with tempfile.TemporaryDirectory(prefix=".frameshrink-orient-", dir=output.parent) as workspace:
        directory = Path(workspace)
        candidate = directory / ("oriented" + plan.output_suffix)
        details = orient_media(plan.info, candidate, plan.settings, progress, cancel, telemetry)
        _check_cancel(cancel)
        if _file_id(source.stat()) != _file_id(before):
            raise RuntimeError("源文件在处理期间发生变化，请重新分析。")
        size = candidate.stat().st_size
        result = {"path": str(output), "size": size, "target_bytes": None,
                  "validation_mode": "orient", "frames_verified": details.get("frames_verified"),
                  "packets_verified": details.get("packets_verified"), "checks": details["checks"],
                  "orientation": details, "warnings": [], "report_path": str(report_path)}
        report = {"version": 1, "source": str(source), "output": str(output), "bytes": size,
                  "encoder": details["encoder"], "target_bytes": None, "settings": asdict(plan.settings),
                  "validation_mode": "orient", "orientation": details, "checks": details["checks"],
                  "frames_verified": result["frames_verified"], "packets_verified": result["packets_verified"],
                  "notes": plan.notes, "log_path": getattr(progress, "log_path", None)}
        if getattr(cancel, "watch_item", None):
            report["watch_item"] = cancel.watch_item
        report["publication"] = publish_verified(candidate, output, cancel)
        published = output.stat()
        try:
            report["timings"] = {"job_to_publication_seconds": time.perf_counter() - start}
            _write_report(directory, output, report)
        except BaseException:
            if output.exists() and published.st_ino and _file_id(output.stat()) == _file_id(published):
                output.unlink()
            raise
        progress(1, f"方向变换完成：{size:,} 字节。")
        return result
