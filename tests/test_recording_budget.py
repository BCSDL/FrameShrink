"""Regression checks for multi-track screen recordings and colour range."""
import copy
import threading

import pytest

from compressor import calibration, engine
from compressor.planner import Settings, build_plan
from test_planner import media


def recording(duration=360, n=6, audio_policy='copy'):
    info = media((138_240_000,) * n, size=1_450_000_000,
                 duration=duration, audio_codec="pcm_f32le")
    info.video.update(codec_name="hevc", color_range="pc", pix_fmt="yuv420p10le")
    return build_plan(info, Settings(encoder="hevc_nvenc", audio_policy=audio_policy,
                                     target_bytes=1100 * 1024**2))


def test_burst_buffer_must_fit_inside_existing_reserve():
    plan = recording()
    assert not plan.errors and calibration.use_vbv(plan)
    assert not calibration.use_vbv(recording(60))
    assert not calibration.use_vbv(recording(n=1))
    assert calibration.use_vbv(recording(1200, n=1))
    plan.reserve_bytes //= 2
    assert not calibration.use_vbv(plan)
    plan = recording()
    plan.info.exact_sizes = False
    assert not calibration.use_vbv(plan)
    plan = recording()
    plan.audio_actions[0]["codec"] = "aac"
    assert not calibration.use_vbv(plan)


def test_conflicting_range_is_rejected_before_encoding_or_delivery():
    plan = recording()
    conflict = copy.deepcopy(plan.info)
    conflict.raw["color_range_conflict"] = {"stream": "pc", "frame": "tv"}
    assert any("色彩范围" in error for error in build_plan(conflict, plan.settings).errors)
    assert any("色彩范围" in error for error in engine.verify_properties(plan, conflict))
    # An exact byte copy cannot apply a range conversion.
    assert build_plan(conflict, Settings(target_bytes=conflict.size + 1)).passthrough


def test_midstream_range_switch_is_detected(monkeypatch):
    def frames(cmd, *args):
        assert "color_range" in cmd[cmd.index("-show_entries") + 1]
        yield "best_effort_timestamp_time=0.000|color_range=pc"
        yield "best_effort_timestamp_time=0.017|color_range=tv|side_data_type=Mastering display metadata"
    monkeypatch.setattr(engine, "_lines", frames)
    timestamps = engine._timestamps("source.mkv", 0, None, 100, expected_range="pc")
    assert next(timestamps) == 0
    with pytest.raises(RuntimeError, match="色彩范围"):
        next(timestamps)


@pytest.mark.parametrize("change", ["hash", "pts", "error", "none"])
def test_concurrent_pcm_verification_uses_both_complete_spools(monkeypatch, change):
    plan = recording()
    out = copy.deepcopy(plan.info)
    ids = list(range(1, 7))
    gate = threading.Barrier(2, timeout=8)
    monkeypatch.setattr(engine.os, "cpu_count", lambda: 8)
    def read(info, indices, cancel, percent, clocks, out):
        gate.wait()
        if not out and change == "error":
            raise RuntimeError("读取失败")
        values = {}
        for i in indices:
            for j in range(2):
                stamp = j + .012 if out and i == 6 and j == 1 and change == "pts" else j
                clocks.add(out, i, stamp, 1)
            values[i] = "changed" if out and i == 6 and change == "hash" else str(i)
        return values
    monkeypatch.setattr(engine, "_packet_hashes", read)
    args = (plan, out, ids, {i: i for i in ids}, threading.Event())
    if change == "none":
        engine.verify_copied(*args)
    else:
        with pytest.raises(RuntimeError, match={"hash": "数据发生变化", "pts": "相对时间", "error": "读取失败"}[change]):
            engine.verify_copied(*args)
