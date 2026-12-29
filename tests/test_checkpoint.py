import json
import os
from pathlib import Path
import subprocess
import sys
import threading

import pytest

from compressor import engine
from compressor.checkpoint import Checkpoint, has_pending_publication, recover_publication
from compressor.media import probe
from compressor.parallel import encode_attempt, prepare_single
from compressor.planner import Settings, build_plan
from test_planner import media


def fake_job(tmp_path, monkeypatch):
    source = tmp_path / "source.mkv"
    source.write_bytes(b"simulated source")
    info = media(())
    info.path = str(source)
    info.packet_index.update(first_time=0., end_time=4., frames=40, keyframes=[(i * 10, float(i)) for i in range(4)])
    plan = build_plan(info, Settings(mode="quality", quality=18, parallel_chunk_seconds=1.))
    tool = tmp_path / "mock-ffmpeg"
    tool.write_bytes(b"mock encoder")
    monkeypatch.setattr(engine, "_tool", lambda name: str(tool))
    config = prepare_single(plan, ("libx264", "yuv420p", {"kind": "cpu", "index": 0}), lambda *args: None)
    return plan, tmp_path / "out.mkv", config


def test_identity_integrity_and_sticky_fit(tmp_path, monkeypatch):
    plan, output, config = fake_job(tmp_path, monkeypatch)
    other_actions = [{"index": 1, "codec": "aac", "bitrate": 96000}]
    with Checkpoint.for_job(plan, output, config) as state:
        original = state.directory
        state.save_calibration({"status": "applied", "bitrate": 30000})
        assert state.initial_bitrate(30000) == 30000
        assert state.fit_bitrate(1, 24000, plan.audio_actions) == 24000
        bucket = state.rate_directory(30000)
        for i in range(2):
            temp = state.workdir / f"temp-{i}"
            temp.write_bytes(b"frames")
            state.seal(temp, bucket, i, 10, 29900, "cpu:0")
        with pytest.raises(RuntimeError, match="另一个进程"):
            with Checkpoint.for_job(plan, output, config):
                pytest.fail("concurrent output lock")
    plan.settings.resource_percent, plan.settings.validation_mode = 25, "full"
    with Checkpoint.for_job(plan, output, config) as state:
        assert state.directory == original
        assert state.calibration["bitrate"] == state.initial_bitrate(30600) == 30000
        assert state.fit_bitrate(1, 23600, plan.audio_actions) == 24000
        assert state.fit_bitrate(1, 21000, other_actions) == 21000
        bucket = state.rate_directory(30000)
        (bucket / "segment-1.mkv").write_bytes(b"broken")
        assert state.lookup(bucket, 0, 10, {"cpu:0"})
        assert not state.lookup(bucket, 1, 10, {"cpu:0"})
        assert not state.lookup(state.rate_directory(24000), 0, 10, {"cpu:0"})
        assert not state.lookup(bucket, 0, 11, {"cpu:0"})
        assert not state.lookup(bucket, 0, 10, {"nvenc:0"})
        receipt = bucket / "segment-0.json"
        data = json.loads(receipt.read_bytes())
        data["rate"] -= 1
        receipt.write_text(json.dumps(data))
        assert not state.lookup(bucket, 0, 10, {"cpu:0"})
    source = Path(plan.info.path)
    original_stat = source.stat()
    source.write_bytes(b"X" * original_stat.st_size)
    os.utime(source, ns=(original_stat.st_atime_ns, original_stat.st_mtime_ns))
    with Checkpoint.for_job(plan, output, config) as state:
        assert state.directory != original
    source.write_bytes(b"simulated source")
    config["devices"][0][2]["decode_pipeline"] = "cpu"
    with Checkpoint.for_job(plan, output, config) as state:
        assert state.directory != original
    del config["devices"][0][2]["decode_pipeline"]
    Path(engine._tool("ffmpeg")).write_bytes(b"upgraded build")
    with Checkpoint.for_job(plan, output, config) as state:
        assert state.directory != original


def test_os_releases_output_lock_on_hard_exit(tmp_path, monkeypatch):
    plan, output, config = fake_job(tmp_path, monkeypatch)
    with Checkpoint.for_job(plan, output, config) as state:
        directory = state.directory
    script = """import os, sys
from pathlib import Path
from compressor.checkpoint import _lock
directory = Path(sys.argv[1])
stream = (directory.parent / "job.lock").open("a+b")
_lock(stream)
(directory / "work-crashed").mkdir()
(directory / "work-crashed" / "partial.mkv").write_bytes(b"unfinished output")
os._exit(71)
"""
    assert subprocess.run([sys.executable, "-c", script, str(directory)]).returncode == 71
    with Checkpoint.for_job(plan, output, config) as state:
        assert not (directory / "work-crashed").exists()
        state.complete()
    assert not directory.exists()


@pytest.mark.parametrize("window", ["hardlink", "rename", "copy", "report"])
def test_interrupted_publication_only_finishes_matching_output(tmp_path, monkeypatch, window):
    import dataclasses
    import shutil
    plan, output, config = fake_job(tmp_path, monkeypatch)
    report = {"source": plan.info.path, "output": str(output), "settings": dataclasses.asdict(plan.settings),
              "target_bytes": plan.target_bytes, "bytes": 8, "checks": {"size": True}, "validation_mode": "full",
              "frames_verified": 40, "packets_verified": None, "notes": [], "attempts": [{10: 10, 2: 2}],
              "timings": {"job_to_publication_seconds": 3.0}}
    state = Checkpoint.for_job(plan, output, config).__enter__()
    try:
        candidate = state.workdir / "verified.mkv"
        candidate.write_bytes(b"verified")
        state.stage_publication(candidate, report)
        if window == "copy":
            shutil.copyfile(candidate, output)
        elif window == "rename":
            candidate.rename(output)
        else:
            os.link(candidate, output)
        if window == "report":
            report.update(publication="hardlink")
            state.publish_report(report)
    finally:
        # Simulate the OS releasing the process handle without __exit__ logic.
        state._guard.__exit__(None, None, None)
    assert has_pending_publication(output)
    plan.settings.quality += 1
    assert recover_publication(plan, output) is None
    plan.settings.quality -= 1
    result = recover_publication(plan, output)
    assert result["path"] == str(output) and result["size"] == 8
    final_report = json.loads(Path(result["report_path"]).read_bytes())
    assert final_report["publication"] == ("hardlink" if window == "report" else window)
    assert output.read_bytes() == b"verified" and has_pending_publication(output)
    assert not (state.directory.parent / "publication.json").exists()
    assert recover_publication(plan, output) == result


def test_interrupted_publication_preserves_conflicting_files(tmp_path, monkeypatch):
    import dataclasses
    plan, output, config = fake_job(tmp_path, monkeypatch)
    report = {"source": plan.info.path, "output": str(output), "settings": dataclasses.asdict(plan.settings),
              "target_bytes": plan.target_bytes, "bytes": 8}
    state = Checkpoint.for_job(plan, output, config).__enter__()
    try:
        candidate = state.workdir / "verified.mkv"
        candidate.write_bytes(b"verified")
        state.stage_publication(candidate, report)
        output.write_bytes(b"external")
    finally:
        state._guard.__exit__(None, None, None)
    assert recover_publication(plan, output) is None
    assert output.read_bytes() == b"external"
    output.unlink()
    os.link(candidate, output)
    path = output.with_name(output.name + ".report.json")
    path.write_bytes(b"unrelated report")
    with pytest.raises(FileExistsError, match="现有报告"):
        recover_publication(plan, output)
    assert path.read_bytes() == b"unrelated report" and output.read_bytes() == b"verified"


def test_completed_before_gui_ack_receipt_matches_only_original_delivery(tmp_path, monkeypatch):
    import dataclasses
    plan, output, config = fake_job(tmp_path, monkeypatch)
    report = {"source": plan.info.path, "output": str(output), "settings": dataclasses.asdict(plan.settings),
              "target_bytes": plan.target_bytes, "bytes": 8, "checks": {"size": True}, "validation_mode": "full",
              "frames_verified": 40, "packets_verified": None}
    with Checkpoint.for_job(plan, output, config) as state:
        candidate = state.workdir / "candidate.mkv"
        candidate.write_bytes(b"verified")
        state.stage_publication(candidate, report)
        os.link(candidate, output)
        report["publication"] = "hardlink"
        state.publish_report(report)
        state.complete()
    assert not state.directory.exists()
    assert not (state.directory.parent / "publication.json").exists()
    assert (state.directory.parent / "completed.json").stat().st_size < 1024
    assert recover_publication(plan, output)["path"] == str(output)
    path = output.with_name(output.name + ".report.json")
    original = path.read_bytes()
    path.write_bytes(original + b" ")
    assert recover_publication(plan, output) is None
    path.write_bytes(original)
    source = Path(plan.info.path)
    old_source = source.read_bytes()
    source.write_bytes(b"!" * len(old_source))
    assert recover_publication(plan, output) is None
    source.write_bytes(old_source)
    assert recover_publication(plan, output)["path"] == str(output)
    other = output.with_name("other.mkv")
    other.write_bytes(b"external")
    os.replace(other, output)
    assert recover_publication(plan, output) is None
    assert output.read_bytes() == b"external" and path.read_bytes() == original


@pytest.mark.integration
def test_real_cpu_crc_resume_cancel_repair_and_mux(tmp_path, monkeypatch):
    source = tmp_path / "input clip's 视频.mkv"
    output = tmp_path / "complete.mkv"
    subprocess.run([engine._tool("ffmpeg"), "-v", "error", "-f", "lavfi", "-i",
                    "testsrc2=size=160x96:rate=24:duration=4", "-f", "lavfi", "-i", "sine=duration=4",
                    "-c:v", "libx264", "-g", "24", "-keyint_min", "24", "-sc_threshold", "0",
                    "-c:a", "flac", str(source)], check=True)
    plan = build_plan(probe(source), Settings(mode="quality", quality=20, encoder="cpu",
                          preset="fast", parallel_chunk_seconds=1.))
    config = prepare_single(plan, ("libx264", "yuv420p", {"kind": "cpu", "index": 0}), lambda *args: None)
    assert len(config["segments"]) == 4
    # Trigger cancellation *after* the second receipt is committed.
    cancel = threading.Event()
    def stop(fraction, message):
        if "已保存断点 · 分段 2/" in message:
            cancel.set()
    with Checkpoint.for_job(plan, output, config, cancel) as state:
        config["checkpoint"] = state
        with pytest.raises(engine.Cancelled):
            encode_attempt(plan, output, plan.video_bitrate, state.workdir, config, cancel, stop, 0)
        bucket = state.rate_directory(plan.video_bitrate)
        assert len(list(bucket.glob("*.json"))) == 2
        saved = (bucket / "segment-1.mkv").stat().st_mtime_ns
        (bucket / "segment-0.mkv").write_bytes(b"corrupt")
    cancel.clear()
    with Checkpoint.for_job(plan, output, config, cancel) as state:
        config["checkpoint"] = state
        metrics = []
        trace = encode_attempt(plan, output, plan.video_bitrate, state.workdir, config, cancel, lambda *a: None, 0,
                               metrics.append)
        assert trace["reused_segments"] == [1] and len(trace["commands"]) == 3
        assert (bucket / "segment-1.mkv").stat().st_mtime_ns == saved
        assert metrics[0]["frame"] == 24 and metrics[-1]["frame"] == 96
        assert probe(output).packet_counts == plan.info.packet_counts
        assert engine._verify_frames(plan, probe(output), cancel, lambda *args: None) == 96
        assert engine._packet_hashes(plan.info, [1], cancel, 100) == engine._packet_hashes(probe(output), [1], cancel, 100)
        state.complete()
    assert output.is_file() and not bucket.exists()


def test_relocated_binaries_keep_segments_but_changed_library_does_not(tmp_path, monkeypatch):
    plan, output, config = fake_job(tmp_path, monkeypatch)
    for n in range(3):
        folder = tmp_path / str(n)
        folder.mkdir()
        executable = folder / "ffmpeg.exe"
        executable.write_bytes(b"same")
        (folder / "avcodec-63.dll").write_bytes(b"updated" if n == 2 else b"codec")
        monkeypatch.setattr(engine, "_tool", lambda name: str(executable))
        with Checkpoint.for_job(plan, output, config) as state:
            if n == 0:
                original = state.directory
            else:
                assert (original == state.directory) == (n == 1)
