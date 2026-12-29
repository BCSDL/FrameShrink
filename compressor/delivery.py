"""Publish an already compliant source without encoding or aliasing the original."""
from __future__ import annotations
import dataclasses
import hashlib
import json
import os
import time
from pathlib import Path
from tempfile import TemporaryDirectory


def deliver_copy(plan, output, cancel, progress):
    from . import engine as e
    started = time.perf_counter()
    source = Path(plan.info.path).resolve()
    report_path = output.with_name(output.name + ".report.json")
    if report_path.exists():
        raise FileExistsError("报告已存在，请更换输出名称。")
    def stamp():
        info = source.stat()
        return info.st_size, info.st_mtime_ns, info.st_ino
    before = stamp()
    size = before[0]
    if not 0 < size == plan.info.size < plan.target_bytes:
        raise ValueError("原片大小变化，请重新分析。")
    with TemporaryDirectory(prefix=".frameshrink-copy-", dir=output.parent) as tmp:
        candidate = Path(tmp) / output.name
        hashes = []
        for index, path in enumerate((source, candidate)):
            digest = hashlib.sha256()
            with path.open("rb") as src:
                out = candidate.open("xb") if not index else None
                try:
                    while chunk := src.read(4 * 1024**2):
                        e._check_cancel(cancel)
                        digest.update(chunk)
                        if out:
                            out.write(chunk)
                        progress(.49 * (index + src.tell() / size), "回读校验成品" if index else "原片已达标，按字节复制")
                    if out:
                        out.flush()
                        os.fsync(out.fileno())
                finally:
                    if out:
                        out.close()
            hashes.append(digest.hexdigest())
        if hashes[0] != hashes[1] or stamp() != before or candidate.stat().st_size != size:
            raise RuntimeError("复制期间原片改变或成品校验失败。")
        checks = dict(size=True, byte_identical=True, full_decode=False, decode=False)
        report = dict(version=1, source=str(source), output=str(output), bytes=size, target_bytes=plan.target_bytes,
                      encoder="copy", audio=plan.audio_actions, attempts=[], sha256=hashes[0], validation_mode="copy",
                      checks=checks, fill_ratio=size / plan.target_bytes, settings=dataclasses.asdict(plan.settings),
                      notes=["原样复制，回读校验 SHA-256，未检查原片本身是否存在解码损坏。"],
                      log_path=getattr(progress, "log_path", None))
        if getattr(cancel, "watch_item", None):
            report["watch_item"] = cancel.watch_item
        report["publication"] = e.publish_verified(candidate, output, cancel)
        seconds = time.perf_counter() - started
        report["timings"] = {"source_probe_seconds": plan.info.raw.get("probe_wall_seconds"),
                             "job_to_publication_seconds": seconds, "stage_wall_seconds": {"copy_and_verify": seconds}}
        created = False
        try:
            with report_path.open("x", encoding="utf-8") as stream:
                created = True
                json.dump(report, stream, ensure_ascii=False, indent=2)
        except BaseException:
            if created:
                report_path.unlink(missing_ok=True)
            output.unlink(missing_ok=True)
            raise
    progress(1., "完成 · 原样复制，逐字节内容摘要相同")
    return dict(path=str(output), size=size, target_bytes=plan.target_bytes, report_path=str(report_path),
                warnings=[], checks=checks, validation_mode="copy", frames_verified=None, packets_verified=None)
