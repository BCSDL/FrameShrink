"""Run compression and split jobs through an installed GUI, outside the checkout."""
import argparse
import json
import os
from pathlib import Path
import subprocess
import tempfile


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("executable", type=Path)
    args = parser.parse_args()
    executable = args.executable.resolve(strict=True)
    with tempfile.TemporaryDirectory(prefix="frameshrink-desktop-smoke-") as temp:
        cwd = Path(temp)
        fixture = cwd / "中文 source.mkv"
        subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=160x90:rate=24:duration=8",
                        "-f", "lavfi", "-i", "sine=sample_rate=48000:duration=8",
                        "-c:v", "libx264", "-g", "24", "-keyint_min", "24", "-sc_threshold", "0",
                        "-c:a", "aac", str(fixture)], check=True)
        env = dict(os.environ, QT_QPA_PLATFORM="offscreen", FRAMESHRINK_QA_HOME=str(cwd / "settings"),
                   LOCALAPPDATA=str(cwd / "state"), XDG_STATE_HOME=str(cwd / "state"))
        for split in (False, True):
            task = cwd / ("split" if split else "quality")
            task.mkdir()
            command = [str(executable), "--bundle-self-test"]
            if split:
                command.append("--bundle-split")
            subprocess.run([*command, str(fixture)], cwd=task, env=env, timeout=240, check=True)
            reports = list((task / "test-output" / "bundle-check").rglob("*.report.json"))
            if len(reports) != 1:
                state = task / "test-output" / "bundle-state.json"
                raise RuntimeError(f"Missing finished GUI report: {state.read_text('utf-8') if state.exists() else 'no GUI state'}")
            result = json.loads(reports[0].read_text(encoding="utf-8"))
            checks = result["checks"]
            if split:
                assert len(result["parts"]) >= 3
                assert all(Path(p["path"]).stat().st_size == p["bytes"] < result["settings"]["target_bytes"]
                           and p["duration_seconds"] <= 2.5 for p in result["parts"])
                assert checks["packet_payloads_and_timestamps"]
            else:
                assert checks["lossless_pixels"] and checks["copied_audio_packets"]
                assert result["frames_verified"] == 192
                assert result["timings"]["stage_wall_seconds"]["encode_and_mux"] > 0
            assert "[成功]" in Path(result["log_path"]).read_text(encoding="utf-8")
            print("Installed desktop verified:", "stream-copy split" if split else "lossless compression", flush=True)


if __name__ == "__main__":
    main()
