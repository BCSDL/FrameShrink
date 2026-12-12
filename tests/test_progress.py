from compressor.progress import ProgressEstimator, format_eta
from compressor.engine import _run_encode


def test_warmup_wall_time_throttling_and_phase_reset():
    now = [0.]
    estimate = ProgressEstimator(100, clock=lambda: now[0])
    now[0] = 2
    assert estimate.update({"frame": 24, "out_time_us": 1000000}, "第一轮")["eta_seconds"] is None
    now[0] = 10
    values = {"frame": 480, "out_time_us": 20000000}
    result = estimate.update(values, "第一轮")
    assert result["eta_seconds"] == 40
    now[0] = 20
    assert estimate.update(values, "第一轮")["eta_seconds"] == 80
    next_pass = ProgressEstimator(100, clock=lambda: now[0])
    now[0] = 25
    fresh = next_pass.update({"frame": 12, "out_time_us": 50000000}, "第二轮")
    assert fresh["frame"] == 12
    assert fresh["eta_seconds"] == 5
    assert fresh["phase"] == "第二轮"


def test_malformed_stats_never_emit_negative_or_nonfinite_values():
    now = [0.]
    estimate = ProgressEstimator(10, clock=lambda: now[0])
    now[0] = 5
    data = estimate.update({"frame": "N/A", "fps": "nan", "out_time_us": "-100"}, "编码")
    assert data["frame"] == data["fps"] == data["fraction"] == 0
    assert data["eta_seconds"] is None
    data = estimate.update({"frame": 50, "out_time_us": 20000000, "progress": "end"}, "编码")
    assert data["eta_seconds"] == 0
    assert data["fraction"] == 1
    assert format_eta(None) == "估算中"
    assert format_eta(3661) == "01:01:01"


def test_frame_based_eta_survives_copyts_zero_media_progress():
    now = [0.]
    estimate = ProgressEstimator(4, clock=lambda: now[0], frame_total=96)
    now[0] = 3
    data = estimate.update({"frame": 72, "out_time_us": 0}, "保留源时间轴")
    assert data["fraction"] == .75
    assert data["eta_seconds"] == 1


def test_ffmpeg_progress_blocks_deliver_real_frame_counters(monkeypatch):
    monkeypatch.setattr("compressor.engine._lines", lambda *args: iter([
        "frame=    12", "fps=24.5", "out_time_us=500000", "progress=continue",
        "frame=24", "fps=24", "out_time_us=1000000", "progress=end",
    ]))
    events = []
    _run_encode([], 1, lambda *args: None, None, 100, None, "第 2 次拟合", events.append)
    assert [event["frame"] for event in events] == [12, 24]
    assert events[0]["fps"] == 24.5
    assert events[-1]["finished"] is True
    assert events[-1]["phase"] == "第 2 次拟合"
