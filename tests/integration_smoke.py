"""Real encoding fixtures; only creates synthetic files under test-output."""
from pathlib import Path
import json
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from compressor.media import probe
from compressor.planner import Settings, build_plan
from compressor.engine import run_job


def main():
    root = Path(__file__).resolve().parents[1] / "test-output"
    root.mkdir(exist_ok=True)
    source = root / "synthetic.mkv"
    subprocess.run(["ffmpeg", "-hide_banner", "-v", "error", "-y", "-f", "lavfi", "-i",
                    "testsrc2=size=320x180:rate=24:duration=2", "-f", "lavfi", "-i",
                    "sine=frequency=440:sample_rate=48000:duration=2", "-c:v", "libx264", "-crf", "12",
                    "-preset", "fast", "-c:a", "aac", "-b:a", "64k", "-color_range", "tv",
                    "-colorspace", "bt709", "-color_trc", "bt709", "-color_primaries", "bt709", str(source)], check=True)
    info = probe(source)
    cases = [("cpu", Settings(target_bytes=65000, encoder="libx264", preset="fast", audio_policy="copy")),
             ("nvenc", Settings(target_bytes=65000, encoder="h264_nvenc", preset="best", audio_policy="copy")),
             ("lossless", Settings(mode="quality", encoder="libx264", preset="fast"))]
    if len(sys.argv) > 1:
        cases = [case for case in cases if case[0] in sys.argv[1:]]
    results = []
    for name, settings in cases:
        plan = build_plan(info, settings)
        output = root / f"result-{name}.mkv"
        if output.exists():
            print(f"SKIP existing {output}")
            continue
        try:
            result = run_job(plan, str(output), progress=lambda value, message: print(name, round(value, 2), message, flush=True))
            results.append({"name": name, "ok": True, **result})
        except Exception as error:
            results.append({"name": name, "ok": False, "error": str(error)})
            print("FAIL", name, str(error), flush=True)
    print(json.dumps(results, ensure_ascii=False, indent=2))
    return int(any(not result["ok"] for result in results))


if __name__ == "__main__":
    raise SystemExit(main())
