"""Run a real job through the packaged GUI using only synthetic test media."""
import json
from pathlib import Path
import subprocess
import sys

from PySide6.QtCore import QSettings

root = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(root))
from compressor import __version__
from compressor.journal import log_directory
binary = root / "dist" / __version__ / "FrameShrink" / "FrameShrink.exe"
gpu_check = "--gpu" in sys.argv
fast_check = "--fast" in sys.argv
parallel_check = '--parallel' in sys.argv
source = Path(sys.argv[sys.argv.index("--gpu") + 1]).resolve() if gpu_check else root / "test-output" / "synthetic.mkv"
if not source.is_file():
    raise SystemExit("Generate the synthetic integration fixture first.")
prefs = QSettings("FrameShrink", "帧度 FrameShrink")
had_output = prefs.contains("output_dir")
original = prefs.value("output_dir")
had_queue = prefs.contains("queue_backup")
original_queue = prefs.value("queue_backup")
before = set((root / "test-output" / "bundle-check").glob("*.report.json"))
try:
    completed = subprocess.run([str(binary), "--bundle-self-test", *( ["--bundle-gpu"] if gpu_check else []),
                                *(["--bundle-fast"] if fast_check else []),
                                *(['--bundle-parallel'] if parallel_check else []), str(source)], cwd=root, timeout=180 if gpu_check else 90)
    if completed.returncode:
        raise RuntimeError(f"Packaged app exited with {completed.returncode}")
    after = set((root / "test-output" / "bundle-check").glob("*.report.json"))
    new_reports = after - before
    if len(new_reports) != 1:
        raise RuntimeError("Expected exactly one new packaged-app verification report.")
    report = json.loads(new_reports.pop().read_text(encoding="utf-8"))
    required = ("decode", "timestamps", "properties", "copied_audio_packets") + (() if gpu_check or fast_check else ("lossless_pixels",))
    if not all(report["checks"][key] for key in required):
        raise RuntimeError("Packaged-app media validation failed.")
    if gpu_check and (report["decode_pipeline"] != "cuda" or 'nvenc' not in report["encoder"]):
        raise RuntimeError("Packaged GPU test did not use NVDEC/NVENC.")
    if parallel_check and (len(report['parallel_devices']) < 2 or not report['attempts'][0]['command'].get('index_reused')):
        raise RuntimeError('Packaged parallel test did not use the indexed work queue.')
    if fast_check and (report["validation_mode"] != "fast" or report["checks"]["full_decode"] or report["frames_verified"] is not None):
        raise RuntimeError("Packaged fast test did not declare its sample-only decode scope.")
    state = json.loads((root / "test-output" / "bundle-state.json").read_text(encoding="utf-8"))
    metrics = state.get("metrics", {}).get(str(source), {})
    if (not fast_check and metrics.get("frame") != report["frames_verified"]) or "任务日志" not in state["log"]:
        raise RuntimeError("Packaged-app frame telemetry or activity log is missing.")
    journal = Path(report['log_path'])
    if journal.parent != log_directory() or not journal.is_file() or "[成功]" not in journal.read_text(encoding="utf-8"):
        raise RuntimeError("Packaged-app success activity log is missing.")
    print(json.dumps({"packaged_gui": "PASS", "bytes": report["bytes"], "frames": report["frames_verified"],
                      "checks": report["checks"], "encoder": report["encoder"], "decode_pipeline": report["decode_pipeline"],
                      "validation_mode": report["validation_mode"], "packets": report["packets_verified"],
                      "log_path": str(journal)}, ensure_ascii=False))
finally:
    if had_queue:
        prefs.setValue("queue_backup", original_queue)
    else:
        prefs.remove("queue_backup")
    if had_output:
        prefs.setValue("output_dir", original)
    else:
        prefs.remove("output_dir")
    prefs.sync()
