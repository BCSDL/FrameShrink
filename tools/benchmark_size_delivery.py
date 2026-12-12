"""Run the normal size-limited export and record its first full-file result."""
import argparse
import json
from pathlib import Path
import sys
import time


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("output", type=Path, help="A new filename with the source container extension.")
    parser.add_argument("--target-mib", type=int, required=True)
    parser.add_argument("--encoder", default="nvenc",
                        help="Encoder for the source codec (default: NVIDIA NVENC).")
    parser.add_argument("--engine-root", type=Path, default=Path(__file__).resolve().parents[1],
                        help="Use this checkout for a controlled comparison with another version.")
    args = parser.parse_args()
    if args.target_mib <= 0:
        parser.error("--target-mib must be positive")
    sys.path.insert(0, str(args.engine_root.resolve(strict=True)))
    from compressor import __version__
    from compressor.engine import run_job
    from compressor.media import probe
    from compressor.planner import Settings, build_plan

    started = time.perf_counter()
    info = probe(args.source)
    after_probe = time.perf_counter()
    plan = build_plan(info, Settings(encoder=args.encoder, target_bytes=args.target_mib * 1024**2))
    last_at = 0.

    def progress(value, message):
        nonlocal last_at
        now = time.perf_counter()
        if now - last_at >= 30 or value == 1:
            print(message, file=sys.stderr, flush=True)
            last_at = now

    result = run_job(plan, str(args.output), progress)
    elapsed = time.perf_counter() - started
    report = json.loads(Path(result["report_path"]).read_text("utf-8"))
    cap = report["target_bytes"]
    first = report["attempts"][0]["bytes"]
    size = args.output.stat().st_size
    if not (0 < size == report["bytes"] < cap and all(report["checks"][k] for k in
            ("size", "timestamps", "properties", "decode", "copied_audio_packets"))):
        raise RuntimeError("Delivered file failed cap or media checks")
    calibration = report.get("first_pass_calibration", {})
    print(json.dumps({"version": __version__, "seconds": elapsed, "probe_seconds": after_probe - started,
                      "source_seconds": info.duration, "source_bytes": info.size, "target_bytes": cap,
                      "encoder": report["encoder"], "decode": report["decode_pipeline"],
                      "calibration": calibration.get("status"), "sampling_seconds": calibration.get("elapsed_seconds"),
                      "attempts": len(report["attempts"]), "first_fit": first / cap, "first_bytes": first,
                      "final_fit": size / cap, "final_bytes": size, "report": result["report_path"]},
                     ensure_ascii=False, indent=2), flush=True)


if __name__ == "__main__":
    main()
