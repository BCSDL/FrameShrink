"""Prepare the retimed timeline, then optionally use the normal compression plan."""
from dataclasses import asdict, replace
import json
from pathlib import Path
import tempfile
import time

from .media import probe
from .planner import build_plan, positive_ratio


def _part_progress(progress, offset, weight):
    def stage(fraction, message):
        progress(offset + weight * fraction, message)
    stage.command = getattr(progress, "command", None)
    stage.log_path = getattr(progress, "log_path", None)
    return stage


def run_speed_job(plan, output_path, progress, cancel, device, telemetry):
    from .engine import _check_cancel, _run_job, _tool, publish_verified
    from .checkpoint import _write_report
    from .retime import retime_media

    settings = plan.settings
    source = Path(plan.info.path).resolve()
    output = Path(output_path).resolve()
    report_path = output.with_name(output.name + ".report.json")
    if output.exists() or report_path.exists():
        raise FileExistsError("成品或校验报告已存在，请使用新文件名。")
    before = source.stat()
    fingerprint = plan.info.raw.get("source_fingerprint")
    if fingerprint and (before.st_size, before.st_mtime_ns) != (fingerprint["size"], fingerprint["mtime_ns"]):
        raise ValueError("源文件在分析后发生变化，请重新分析。")
    start = time.perf_counter()
    combined = settings.mode != "speed"
    weight = .25 if combined else .98
    speed = positive_ratio(settings.speed_factor, "倍速")
    cap = positive_ratio(settings.speed_max_fps, "帧率上限") if settings.speed_max_fps else None
    with tempfile.TemporaryDirectory(prefix=".frameshrink-speed-", dir=output.parent) as folder:
        directory = Path(folder)
        candidate = directory / ("retimed" + plan.info.suffix)
        details = retime_media(plan.info, candidate, speed, max_fps=cap,
                               audio_engine=settings.speed_audio_engine,
                               change_pitch=settings.speed_change_pitch, percent=settings.resource_percent,
                               progress=_part_progress(progress, 0., weight), cancel=cancel, telemetry=telemetry)
        elapsed = time.perf_counter() - start
        if combined:
            progress(weight, "按变速后的实际时长、音轨和封装开销计算压缩方案…")
            measured = probe(candidate, ffprobe=_tool("ffprobe"), exact=True, cancel=cancel)
            compress = replace(settings, speed_enabled=False, speed_factor="1", speed_max_fps="", speed_change_pitch=False)
            next_plan = build_plan(measured, compress)
            if next_plan.errors:
                raise ValueError("\n".join(next_plan.errors))
            candidate = directory / ("compressed" + next_plan.output_suffix)
            result = _run_job(next_plan, str(candidate), _part_progress(progress, weight, .98 - weight),
                              cancel, device, telemetry)
            report = json.loads(Path(result["report_path"]).read_text(encoding="utf-8"))
            if next_plan.passthrough:
                report["notes"] = ["变速后的临时文件已低于上限，未再次编码。摘要只比较变速后的文件与交付副本。"]
                report["checks"]["retimed_copy_identical"] = report["checks"].pop("byte_identical")
                result["checks"] = report["checks"]
            report.setdefault("timings", {})["compression_input_probe_seconds"] = measured.raw.get("probe_wall_seconds")
        else:
            report = {"version": 1, "target_bytes": None, "encoder": "copy" if details["video_copy"] else plan.video_codec,
                      "validation_mode": "retime", "checks": details["checks"], "attempts": [],
                      "notes": list(plan.notes), "timings": {}}
            result = {"warnings": [], "validation_mode": "retime", "checks": details["checks"],
                      "frames_verified": details.get("frames_verified"), "packets_verified": details.get("packets_verified")}
            report.update(frames_verified=result["frames_verified"], packets_verified=result["packets_verified"])
        _check_cancel(cancel)
        after = source.stat()
        if (before.st_size, before.st_mtime_ns, before.st_ino) != (after.st_size, after.st_mtime_ns, after.st_ino):
            raise RuntimeError("源文件在变速任务中发生变化，请重新分析。")
        size = candidate.stat().st_size
        if plan.target_bytes is not None and size >= plan.target_bytes:
            raise RuntimeError("成品超过目标大小。")
        report.update(source=str(source), output=str(output), bytes=size, settings=asdict(settings),
                      retime=details, log_path=getattr(progress, "log_path", None))
        report["timings"].update(retime_seconds=elapsed, source_probe_seconds=plan.info.raw.get("probe_wall_seconds"))
        if getattr(cancel, "watch_item", None):
            report["watch_item"] = cancel.watch_item
        report["publication"] = publish_verified(candidate, output, cancel)
        try:
            report["timings"]["job_to_publication_seconds"] = time.perf_counter() - start
            _write_report(directory, output, report)
        except BaseException:
            output.unlink(missing_ok=True)
            raise
        progress(1, f"完成：{size:,} 字节 · {speed}×")
        return dict(result, path=str(output), size=size, target_bytes=plan.target_bytes,
                    retime=details, report_path=str(report_path))
