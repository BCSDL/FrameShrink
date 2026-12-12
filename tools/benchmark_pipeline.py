"""Local short-clip comparison; does not alter the original input or active job."""
import json
from pathlib import Path
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from compressor.engine import run_job
from compressor.media import probe
from compressor.planner import Settings, build_plan
from compressor import __version__

source = Path(sys.argv[1]).resolve()
info = probe(source)
results = []
root = Path(__file__).resolve().parents[1] / "test-output"
for mode in ("auto", "forced", "parallel"):
    output = root / f"v{__version__.replace('.', '')}-benchmark-{mode}-{time.time_ns()}.mkv"
    metrics = []
    plan = build_plan(info, Settings(encoder='auto' if mode == 'parallel' else "hevc_nvenc", mode="quality", quality=20,
                                   preset="best", decode_mode="auto", nvenc_split="auto" if mode == "auto" else "forced",
                                   acceleration='parallel' if mode == 'parallel' else 'auto', workers=2,
                                   parallel_chunk_seconds=2, validation_mode='fast'))
    began = time.perf_counter()
    result = run_job(plan, str(output), telemetry=metrics.append)
    report = json.loads(Path(result["report_path"]).read_text(encoding="utf-8"))
    last = next(m for m in reversed(metrics) if m.get('finished') and m['phase'].startswith(('最高画质', '第 ')))
    results.append({"decode_mode": mode, "actual_pipeline": report["decode_pipeline"], "frames": last["frame"],
                    "encode_seconds": last["elapsed_seconds"], "average_fps": last["frame"] / last["elapsed_seconds"],
                    'total_seconds': time.perf_counter() - began, 'actual_split': report['device'].get('nvenc_split', plan.settings.nvenc_split),
                    "checks": report["checks"], "report": result["report_path"]})
summary = {"width": info.video["width"], "height": info.video["height"], "codec": info.video["codec_name"],
           "pixel_format": info.video["pix_fmt"], "duration": info.duration, "results": results,
           "limitation": "短片含启动成本，且另一任务可能共享 GPU；不是整片性能保证。"}
(root / f"v{__version__.replace('.', '')}-pipeline-benchmark.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
print(json.dumps(summary, ensure_ascii=False))
