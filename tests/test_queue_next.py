from types import SimpleNamespace

import pytest

from compressor import activity
from compressor.parallel import scene_weights, yield_tail
from compressor.shared_watch import shared_lease


def test_priority_after_start(monkeypatch):
    monkeypatch.setattr(activity.psutil, "process_iter", lambda *_: [SimpleNamespace(info={"name": "Game.exe"})])
    name = activity.priority_process("obs64.exe， game.exe")
    assert name == "Game.exe"
    assert activity.priority_process("mygame.exe") is None
    for policy, action in [("minimum", "minimum"), ("wait", "wait"), ("always", "preset")]:
        assert activity.evaluate_activity(activity.ActivitySample(cpu_percent=1), policy=policy,
                                          priority_app=name).action == action


def test_mixed_speed_and_scene_weights():
    assert yield_tail(300, 20, [(200, 100)])
    assert not yield_tail(300, 100, [(200, 20)])
    assert not yield_tail(300, 100, [])
    src = [dict(time=0, duration=2.5), dict(time=2.5, duration=1.5)]
    weights = scene_weights(src, {0: 10, 1: 10, 2: 30, 3: 2000})
    assert .72 <= weights[0] < 1 < weights[1] <= 1.35
    assert sum(w * s["duration"] for w,s in zip(weights,src)) == pytest.approx(4)


@pytest.mark.parametrize("split", [True, False])
def test_shared_delivery(tmp_path, split):
    src = tmp_path / "视频.mkv"
    src.write_bytes(b"1")
    out = tmp_path / "out"
    product = out / ("parts" if split else "movie.mkv")
    with shared_lease(src, out, True) as (ok, receipt):
        assert ok and not receipt.completed()
        with shared_lease(src, out, True) as (ok2, other):
            assert not ok2 and other is None
        if split:
            product.mkdir()
        part = product / "one.mkv" if split else product
        part.write_bytes(b"finished")
        receipt.publish(product)
    with shared_lease(src, out, True) as (ok, receipt):
        assert ok and receipt.completed() == product
        part.write_bytes(b"tampered")
        assert receipt.completed() is None
        receipt.record.write_text('{"name":"..","bytes":1}')
        assert receipt.completed() is None
    src.write_bytes(b"new version")
    with shared_lease(src, out, True) as (ok, receipt):
        assert ok and not receipt.record.exists()


def test_two_independent_workers_share_one_export(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from dataclasses import asdict
    import subprocess
    from compressor.planner import Settings
    from compressor.watch_runner import WatchRunner, WatchControl, Running
    from compressor.watchfolder import WatchFolder

    source, output = tmp_path / "source", tmp_path / "out"
    source.mkdir()
    settings = Settings(acceleration="cpu", target_bytes=1000000)
    rule = dict(source=str(source), output_mode="custom", custom_output=str(output),
                preset=asdict(settings), shared_queue=True, output_name="{name}_finished")
    jobs = []
    for name in ("computer1", "computer2"):
        db = tmp_path / (name + ".db")
        scanner = WatchFolder(db, source, output, settle_seconds=0)
        assert not scanner.poll()
        jobs.append((scanner, WatchRunner(rule, tmp_path, database=db)))
    clip = source / "clip.mkv"
    subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-f", "lavfi", "-i",
                    "testsrc2=s=128x96:r=24:d=1", "-c:v", "libx264", str(clip)], check=True)
    def run(pair):
        scanner, runner = pair
        scanner.poll()
        item = scanner.poll()[0]
        job = Running(item, WatchControl(100, scanner, item), 100, False)
        return runner._process(scanner, job, rule)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(run, jobs))
    for k, status in enumerate(results):
        if status == "peer_busy":
            results[k] = run(jobs[k])
    assert sum(s.startswith("已校验") for s in results) == 1, results
    assert sum(s.startswith("其他电脑已完成") for s in results) == 1, results
    assert len(list(output.glob("*.mkv"))) == 1
    assert (output / "clip_finished.mkv").read_bytes() == clip.read_bytes()


def test_scene_change_uses_nearby_keyframe():
    from compressor.parallel import partition
    info = dict(first_time=0, end_time=30, frames=300, keyframes=[(s*10, s) for s in range(30)],
                video_bytes_per_second={s: (50 if s < 9 else 1200) for s in range(30)})
    assert partition(info, 1, 10)[0]["duration"] == 10
    assert partition(info, 1, 10, True)[0]["duration"] == 9
