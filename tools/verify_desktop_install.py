"""Exercise the four desktop operations through the installed GUI, outside the checkout."""
import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("executable", type=Path)
    parser.add_argument("--without-system-ffmpeg", action="store_true",
                        help="Remove system FFmpeg from the installed app's PATH during all four tests")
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
        if args.without_system_ffmpeg:
            tools = ("ffmpeg", "ffprobe")
            env["PATH"] = os.pathsep.join(p for p in os.get_exec_path() if p and
                                          not any(shutil.which(t, path=p) for t in tools))
            if any(shutil.which(t, path=env["PATH"]) for t in tools):
                raise RuntimeError("System FFmpeg still available on test PATH")
        jobs = {
            "quality": [],
            "split": ["--bundle-split"],
            "speed": ["--bundle-speed", "0.5"],
            "orient": ["--bundle-orient", "90", "--bundle-mirror", "horizontal"],
        }
        for name, options in jobs.items():
            task = cwd / name
            task.mkdir()
            subprocess.run([str(executable), "--bundle-self-test", *options, str(fixture)],
                           cwd=task, env=env, timeout=240, check=True)
            reports = list((task / "test-output" / "bundle-check").rglob("*.report.json"))
            if len(reports) != 1:
                state = task / "test-output" / "bundle-state.json"
                raise RuntimeError(f"Missing finished GUI report: {state.read_text('utf-8') if state.exists() else 'no GUI state'}")
            result = json.loads(reports[0].read_text(encoding="utf-8"))
            checks = result["checks"]
            if name == "split":
                assert len(result["parts"]) >= 3
                assert all(Path(p["path"]).stat().st_size == p["bytes"] < result["settings"]["target_bytes"]
                           and p["duration_seconds"] <= 2.5 for p in result["parts"])
                assert checks["packet_payloads_and_timestamps"]
            elif name == "speed":
                speed = result["retime"]
                assert speed["speed"] == "1/2" and speed["video_copy"] and speed["audio_mode"] == "preserve_pitch"
                assert checks["packet_counts_verified"]["0"] == 192
                assert abs(speed["output_duration"] - 2 * speed["source_duration"]) < 0.1
            elif name == "orient":
                orient = result["orientation"]
                assert orient["rotation"] == 90 and orient["mirror"] == "horizontal"
                assert orient["encoded_dimensions"] == [90, 160] and orient["frames_verified"] == 192
                assert checks["transformed_pixels"] and checks["timestamps"] and checks["copied_packets"]["1"] > 0
            else:
                assert checks["lossless_pixels"] and checks["copied_audio_packets"]
                assert result["frames_verified"] == 192
                assert result["timings"]["stage_wall_seconds"]["encode_and_mux"] > 0
            assert "[成功]" in Path(result["log_path"]).read_text(encoding="utf-8")
            print("Installed desktop verified:", name, flush=True)


if __name__ == "__main__":
    main()
