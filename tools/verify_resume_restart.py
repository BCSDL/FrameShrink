"""Interrupt and restore a real Windows GUI export in isolated preferences and a fresh directory."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time


def stop_tree(process):
    if process.poll() is None:
        subprocess.run(["taskkill", "/PID", str(process.pid), "/T", "/F"], check=True, capture_output=True)
        process.wait(timeout=30)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("work", type=Path, help="Must be a new directory")
    parser.add_argument("--exe", type=Path)
    parser.add_argument("--size", type=int, default=48, help="MiB")
    parser.add_argument("--chunk", type=int, default=4)
    parser.add_argument("--damage-one", action="store_true")
    args = parser.parse_args()
    if os.name != "nt":
        parser.error("This harness uses the Windows process tree and the Windows desktop build.")
    source = args.source.resolve(strict=True)
    root = args.work.resolve()
    root.mkdir(parents=True, exist_ok=False)
    command = [str(args.exe.resolve(strict=True))] if args.exe else [sys.executable, str(Path(__file__).resolve().parents[1] / "main.py")]
    command += ["--bundle-self-test", "--bundle-gpu"]
    state = root / "test-output"
    checkpoints = state / "bundle-check" / ".frameshrink-checkpoints"
    environment = dict(os.environ, FRAMESHRINK_QA_HOME=str(root / "preferences"), QT_QPA_PLATFORM="offscreen", PYTHONUTF8="1")
    with (root / "process.log").open("w", encoding="utf-8") as console:
        def launch(options):
            return subprocess.Popen(command + options, cwd=root, env=environment, stdout=console, stderr=console)

        first = launch(["--bundle-size", str(args.size), "--bundle-resume-seconds", str(args.chunk), str(source)])
        try:
            deadline = time.monotonic() + 300
            while len(list(checkpoints.glob("*/*/rate-*/segment-*.json"))) < 3:
                if first.poll() is not None or time.monotonic() > deadline:
                    raise RuntimeError(f"Three committed segments did not appear. See {state / 'bundle-state.json'}")
                time.sleep(.05)
        finally:
            stop_tree(first)
        # Preserve the queue as the OS would see it if the UI had not yet
        # acknowledged a successful media+report handoff.
        saved_queue = root / "interrupted-preferences"
        shutil.copytree(root / "preferences", saved_queue)
        committed = {}
        for receipt in sorted(checkpoints.glob("*/*/rate-*/segment-*.json")):
            metadata = json.loads(receipt.read_text(encoding="utf-8"))
            segment = receipt.with_suffix(".mkv")
            with segment.open("rb") as stream:
                digest = hashlib.file_digest(stream, "sha256").hexdigest()
            assert digest == metadata["sha256"]
            committed[metadata["index"]] = {"sha256": digest, "mtime_ns": segment.stat().st_mtime_ns, "path": str(segment)}
        expected = set(committed)
        damaged = None
        if args.damage_one:
            damaged = min(expected)
            with Path(committed[damaged]["path"]).open("r+b") as stream:
                stream.seek(-1, os.SEEK_END)
                tail = stream.read(1)[0]
                stream.seek(-1, os.SEEK_END)
                stream.write(bytes([tail ^ 1]))
            expected.remove(damaged)
        second = launch(["--bundle-recover"])
        try:
            second.wait(timeout=900)
            assert second.returncode == 0
        finally:
            stop_tree(second)
        delivery = list((state / "bundle-check").glob("*.report.json"))
        if len(delivery) != 1:
            raise RuntimeError(f"Expected one verified output. See {state / 'bundle-state.json'}")
        saved_report = delivery[0].read_bytes()
        delivered_file = Path(json.loads(saved_report)["output"])
        identity = delivered_file.stat()
        shutil.copytree(saved_queue, root / "preferences", dirs_exist_ok=True)
        third = launch(["--bundle-recover"])
        try:
            third.wait(timeout=300)
            assert third.returncode == 0
        finally:
            stop_tree(third)
        current = delivered_file.stat()
        assert (current.st_ino, current.st_mtime_ns, current.st_size) == (identity.st_ino, identity.st_mtime_ns, identity.st_size)
        assert delivery[0].read_bytes() == saved_report
        last_state = json.loads((state / "bundle-state.json").read_text(encoding="utf-8"))
        assert "✓ " in last_state["log"] and "✕ " not in last_state["log"], last_state["log"]
    reports = list((state / "bundle-check").glob("*.report.json"))
    if len(reports) != 1:
        raise RuntimeError(f"No unique verified delivery. See {state / 'bundle-state.json'}")
    report = json.loads(reports[0].read_text(encoding="utf-8"))
    first_round = report["attempts"][0]["command"]
    seen = set(first_round["reused_segments"])
    assert seen == expected, (seen, expected)
    log = Path(report["log_path"]).read_text(encoding="utf-8")
    executed = [int(i) - 1 for i in re.findall(r"\[命令\] 并行轮 1 · 分段 (\d+) ·", log)]
    assert sorted(executed) == sorted(set(range(len(first_round["segments"]))) - expected), executed
    assert report["encoder"].endswith("_nvenc") and report["decode_pipeline"] == "cuda"
    assert report["target_bytes"] == args.size * 1024**2 and Path(report["output"]).stat().st_size == report["bytes"] < report["target_bytes"]
    assert report["checks"]["timestamps"] and report["checks"]["properties"] and report["checks"]["copied_audio_packets"]
    assert not list(checkpoints.glob("*/*/rate-*"))
    result = {"device": report["device"].get("name"), "encoder": report["encoder"], "decoder": report["decode_pipeline"],
              "committed_before_kill": committed, "deliberately_corrupted": damaged, "reused": sorted(seen),
              "encoded_after_restart_first_round": executed, "frames_verified": report["frames_verified"],
              "round_encoded_counts": [len(a["command"]["commands"]) for a in report["attempts"]],
              "fit_attempts": len(report["attempts"]), "bytes": report["bytes"], "target_bytes": report["target_bytes"],
              "checks": report["checks"], "output_report": str(reports[0])}
    result["unacknowledged_delivery_recovered"] = True
    (root / "restart-evidence.json").write_text(json.dumps(result, indent=2, ensure_ascii=False), encoding="utf-8")
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
