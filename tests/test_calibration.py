import shutil
import subprocess
import threading

import pytest

from compressor import calibration, engine
from compressor.media import MediaInfo, probe
from compressor.planner import Settings, build_plan


def long_plan():
    duration = 12207.
    target = 16 * 1024**3
    streams = [
        {"index": 0, "codec_type": "video", "codec_name": "hevc", "pix_fmt": "yuv420p10le", "width": 2560,
         "height": 1600, "field_order": "progressive"},
        {"index": 1, "codec_type": "audio", "codec_name": "pcm_f32le", "channels": 2, "sample_rate": "48000"},
    ]
    info = MediaInfo("recording.mkv", {"format": {"start_time": "100"}}, duration, 600 * 1024**3, streams, "matroska",
                     {0: 500 * 1024**3, 1: 64 * 1024**3}, {0: round(60 * duration), 1: round(50 * duration)}, True,
                     {"keyframes": [(60 * n, 100. + n) for n in range(0, int(duration), 4)],
                      "first_time": 100., "end_time": 100. + duration})
    return build_plan(info, Settings(target_bytes=target, audio_policy="auto"))


def samples(plan, ratios, audio_ratio=1):
    return [{"rates": {0: plan.video_bitrate * r, 1: plan.audio_actions[0]["bitrate"] * audio_ratio},
             "mux_bytes_per_second": 900} for r in ratios]


def test_stable_overshoot_compensates_video_and_audio_with_little_slack():
    plan = long_plan()
    correction = calibration.predict(plan, samples(plan, [1.016, 1.016, 1.017], 1.04))
    video_bytes = correction["bitrate"] * 1.016 * plan.info.duration / 8
    audio_bytes = plan.audio_actions[0]["bitrate"] * 1.04 * plan.info.duration / 8
    assert .990 < (video_bytes + audio_bytes + 900 * plan.info.duration) / plan.target_bytes < .997
    assert .96 < correction["bitrate"] / plan.video_bitrate < 1.


def test_nvenc_allows_a_burst_buffer_within_the_total_video_budget():
    plan = long_plan()
    result = calibration.predict(plan, samples(plan, [1.0, 1.5, 2.0]), nvenc_buffer=True)
    assert result["maxrate"] == result["bitrate"]
    assert 3 <= result["buffer_seconds"] <= 8
    full_bucket_and_video = result["maxrate"] * (plan.info.duration + result["buffer_seconds"]) / 8
    assert .995 < ((result["encoded_audio_bytes"] + result["mux_bytes"] + result["copied_bytes"]
                    + full_bucket_and_video) / plan.target_bytes) < .997
    device = {"kind": "nvenc", "index": 0, "decode_pipeline": "cuda", "bounded_vbr": True}
    cmd = engine.build_command(plan, "out.mkv", "hevc_nvenc", "p010le", device, result["bitrate"])
    assert cmd[cmd.index("-maxrate:0") + 1] == str(result["maxrate"])
    assert int(cmd[cmd.index("-bufsize:0") + 1]) == round(result["buffer_seconds"] * result["bitrate"])
    plan.settings.mode = "quality"
    assert "-maxrate:0" not in engine.build_command(plan, "out.mkv", "hevc_nvenc", "p010le", device, 0)


def test_consistently_low_nvenc_samples_retain_unbounded_vbr_for_simple_content():
    plan = long_plan()
    observations = samples(plan, [.80, .81, .79])
    result = calibration.predict(plan, observations, nvenc_buffer=True)
    assert result["bounded_vbr"] is False
    assert result["bitrate"] == calibration.predict(plan, observations)["bitrate"]


def test_mux_budget_excludes_all_copied_audio_packets(tmp_path, monkeypatch):
    # Sparse/copied audio can have no measurable interior rate. Its payload
    # must still be excluded from the mux overhead in the size equation.
    clip = tmp_path / "sample.mp4"
    clip.write_bytes(bytes(16 * 100 + 6000 + 120))
    packets = [f"stream_index=0|pts_time={i * .375}|size=100" for i in range(16)]
    packets.append("stream_index=1|pts_time=N/A|size=6000")
    monkeypatch.setattr(engine, "_lines", lambda *args, **kwargs: iter(packets))
    result = calibration._measure(clip, [7, 9], 7, 6, None, 100)
    assert result["mux_bytes_per_second"] == 20


@pytest.mark.parametrize("ratios,lo,hi", [
    ([.15, .98, 1.9], .98, 1.),
    ([.4, .4, .4], 1., 1.025),
    ([2.5, 2.5, 2.5], .935, .955),
])
def test_mixed_or_extreme_scenes_cannot_drive_extreme_rates(ratios, lo, hi):
    plan = long_plan()
    rate = calibration.predict(plan, samples(plan, ratios))["bitrate"]
    assert lo < rate / plan.video_bitrate < hi


def test_exact_copied_audio_and_attachment_budget_with_missing_encoded_audio_samples():
    plan = long_plan()
    plan.info.streams.extend([{"index": 2, "codec_type": "attachment"},
                              {"index": 3, "codec_type": "audio"}])
    plan.info.packet_sizes.update({2: 3_000_000, 3: 2_000_000})
    plan.copy_indexes = [2]
    plan.audio_actions.append({"index": 3, "codec": "copy"})
    obs = samples(plan, [1., 1., 1.])
    del obs[0]["rates"][1]
    result = calibration.predict(plan, obs)
    assert result["copied_bytes"] == 5_000_000
    assert result["encoded_audio_bytes"] == round(plan.audio_actions[0]["bitrate"] * plan.info.duration / 8)


def test_measured_retry_tracks_actual_payload_and_keeps_room_for_nearly_full_copied_audio():
    cap = 16 * 1024**3
    measured = 17_360_622_039
    for other in (1_000_000_000, int(cap * .997)):
        video = measured - other
        old_rate = 10_000_000
        new_rate = calibration.measured_retry_bitrate(old_rate, cap, other, video)
        assert 1000 < new_rate < old_rate
        assert .992 < (other + video * new_rate / old_rate) / cap < 1.


def test_sample_windows_handle_nonzero_origin_sparse_indices_and_short_input():
    info = long_plan().info
    windows = calibration.sample_windows(info)
    assert len(windows) == 3
    assert all(abs(t - f * info.duration) <= 2 and sec == 12 for (t, sec), f in zip(windows, (.173, .507, .829)))
    info.packet_index["keyframes"] = [(0, 100.)]
    assert not calibration.sample_windows(info)
    info.packet_index["end_time"] = 105.
    assert not calibration.sample_windows(info)


def test_low_fps_windows_have_enough_frames_or_fall_back_within_one_percent_per_window():
    info = long_plan().info
    info.packet_counts[0] = int(info.duration * 4)
    assert all(sec == 24. for _, sec in calibration.sample_windows(info))
    info.packet_index["end_time"] = 700.
    info.packet_counts[0] = 600 * 4
    assert not calibration.sample_windows(info)
    info.packet_index["end_time"] = info.packet_index["first_time"] + info.duration
    info.packet_counts[0] = int(info.duration * 2)
    assert not calibration.sample_windows(info)


def test_skips_cpu_parallel_short_and_preserves_cancellation_and_fallback(monkeypatch, tmp_path):
    plan = long_plan()
    cancel = threading.Event()
    def run(encoder="hevc_nvenc", parallel=False):
        return calibration.calibrate(plan, encoder, "cuda", {}, parallel, tmp_path, cancel, lambda *args: None)
    assert run("libx265")["status"] == run(parallel=True)["status"] == "skipped"
    def fail(*args):
        raise TimeoutError("timeout")
    monkeypatch.setattr(calibration, "_sample", fail)
    result = run()
    assert result["bitrate"] == plan.video_bitrate and result["status"] == "fallback"
    cancel.set()
    with pytest.raises(engine.Cancelled):
        run()
    plan.info.duration = 300
    assert run()["status"] == "skipped"


@pytest.mark.integration
def test_real_sample_seeks_and_measures_audio_and_video_in_offset_mkv(tmp_path):
    if not shutil.which("ffmpeg"):
        pytest.skip("FFmpeg required")
    src = tmp_path / "offset.mkv"
    subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-f", "lavfi", "-i",
                    "testsrc2=size=96x64:rate=12:duration=16", "-f", "lavfi", "-i",
                    "sine=frequency=440:sample_rate=48000:duration=16", "-map", "0:v", "-map", "1:a",
                    "-threads:v", "1", "-c:v", "libx264", "-g", "12", "-c:a", "pcm_s16le",
                    "-output_ts_offset", "3", str(src)], check=True,
                   creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    plan = build_plan(probe(src), Settings(target_bytes=350_000, preset="fast", audio_policy="auto"))
    assert plan.audio_actions[0]["codec"] == "aac"
    calls = []
    def progress(*args):
        pass
    progress.command = lambda phase, command: calls.append(command)
    result = calibration._sample(plan, "libx264", "yuv420p", {"kind": "cpu"}, 7., 6., tmp_path,
                                 threading.Event(), progress)
    assert result["rates"].keys() == {0, 1}
    assert result["mux_bytes_per_second"] > 0
    assert all(result["rates"][idx] > 1000 for idx in (0, 1))
    assert calls[0].index("-ss") < calls[0].index("-i")
    assert list(tmp_path.iterdir()) == [src]
