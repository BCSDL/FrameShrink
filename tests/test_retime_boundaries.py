"""Extreme frame clocks need accurate durations and distinct display timestamps."""
from fractions import Fraction

import pytest

from test_retime import deliver, inspect, packet_hashes, tool, video_frames
from compressor.media import probe


pytestmark = pytest.mark.integration


def test_mp4_high_rate_b_frames_preserve_frame_clock(tmp_path):
    source = tmp_path / "1500fps.mp4"
    tool("ffmpeg", ["-f", "lavfi", "-i", "testsrc2=s=96x64:r=1500", "-frames:v", "450",
                    "-c:v", "libx264", "-bf", "3", "-x264-params", "b-adapt=0",
                    "-video_track_timescale", "90000", source])
    info = probe(source)
    original = video_frames(source)
    assert len(original) == 450 and any(frame["pict_type"] == "B" for frame in original)
    assert Fraction(info.video["avg_frame_rate"]) == 1500
    # On FFmpeg 7 the demuxer leaves AVC packet durations unset for this sample.
    # Either way, the last frame must use the retimed duration in the MP4 index.
    for factor, fps in (("0.5", 750), ("2", 3000)):
        output = tmp_path / f"{fps}fps.mp4"
        result = deliver(info, output, mode="speed", speed_factor=factor)
        assert result["retime"]["video_copy"]
        assert packet_hashes(output, "v:0") == packet_hashes(source, "v:0")
        stream = inspect(output, "-select_streams", "v:0", "-show_streams")["streams"][0]
        assert Fraction(stream["avg_frame_rate"]) == fps
        assert Fraction(stream["time_base"]) * int(stream["duration_ts"]) == Fraction(450, fps)
        frames = video_frames(output)
        expected = [n / fps for n in range(450)]
        assert [float(f["best_effort_timestamp_time"]) for f in frames] == pytest.approx(expected, abs=1e-6)


def test_mkv_rejects_colliding_retimed_presentation_timestamps(tmp_path):
    source = tmp_path / "500fps.mkv"
    tool("ffmpeg", ["-f", "lavfi", "-i", "testsrc2=s=96x64:r=500", "-frames:v", "150",
                    "-c:v", "libx264", "-bf", "3", "-x264-params", "b-adapt=0", source])
    info = probe(source)
    assert Fraction(info.video["time_base"]) == Fraction(1, 1000)
    original = video_frames(source)
    assert len({frame["best_effort_timestamp_time"] for frame in original}) == 150
    output = tmp_path / "2000fps.mkv"
    with pytest.raises(RuntimeError, match="同一播放时刻|时间精度|时间基"):
        deliver(info, output, mode="speed", speed_factor="4")
    assert not output.exists()
    assert not output.with_name(output.name + ".report.json").exists()
