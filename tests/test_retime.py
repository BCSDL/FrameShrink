"""End-to-end playback-clock, packet identity and audio measurements on real media."""
from array import array
from dataclasses import dataclass
from fractions import Fraction
from functools import lru_cache
import json
from pathlib import Path
import re
import subprocess

import pytest

from compressor.engine import run_job
from compressor.media import probe
from compressor.planner import Settings, build_plan


pytestmark = pytest.mark.integration
SAMPLE_RATE = 48_000


def tool(name, args):
    proc = subprocess.run([name, "-v", "error", *map(str, args)], capture_output=True, timeout=90,
                          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    assert proc.returncode == 0, proc.stderr.decode("utf-8", errors="replace")
    return proc.stdout


@lru_cache(maxsize=64)
def inspect(path, *args):
    return json.loads(tool("ffprobe", [*args, "-of", "json", path]))


@lru_cache(maxsize=32)
def packet_hashes(path, stream):
    rows = inspect(path, "-select_streams", stream, "-show_packets",
                   "-show_data_hash", "sha256", "-show_entries", "packet=data_hash")["packets"]
    return [p["data_hash"] for p in rows]


@lru_cache(maxsize=24)
def video_frames(path):
    return inspect(path, "-select_streams", "v:0", "-show_frames", "-show_entries",
                   "frame=best_effort_timestamp_time,pict_type")["frames"]


@lru_cache(maxsize=12)
def decoded_hashes(path):
    data = tool("ffmpeg", ["-i", path, "-map", "0:v:0", "-fps_mode", "passthrough",
                           "-f", "framemd5", "-"]).decode()
    return [line.rsplit(",", 1)[1].strip() for line in data.splitlines() if not line.startswith("#")]


@lru_cache(maxsize=24)
def subtitle_cues(path):
    # Decode mov_text/SRT to visible cues. MP4 also contains empty gap packets.
    text = tool("ffmpeg", ["-copyts", "-i", path, "-map", "0:s:0", "-f", "srt", "-"]).decode()
    def seconds(stamp):
        h, m, s, ms = map(int, re.split("[:,]", stamp))
        return h * 3600 + m * 60 + s + ms / 1000

    rows = re.findall(r"([\d:,]+) --> ([\d:,]+)\r?\n([^\r\n]+)", text)
    return [(label, seconds(start), seconds(end)) for start, end, label in rows]


@dataclass
class AudioMeasurement:
    hz: float
    onset: float
    offset: float
    last_sample: float


@lru_cache(maxsize=32)
def measure_audio(path, track):
    # Work in the source clock of the first decoded sample, including delayed tracks.
    first = inspect(path, "-select_streams", f"a:{track}", "-show_frames", "-show_entries",
                    "frame=best_effort_timestamp_time")["frames"][0]
    start = float(first["best_effort_timestamp_time"])
    pcm = array("h")
    pcm.frombytes(tool("ffmpeg", ["-i", path, "-map", f"0:a:{track}", "-ac", "1",
                                  "-ar", SAMPLE_RATE, "-f", "s16le", "-"]))
    loud = [i for i, sample in enumerate(pcm) if abs(sample) > 800]
    assert loud, "Timed test tone missing"
    # Count positive crossings in the steady portion, away from filter transients.
    quarter = (loud[-1] - loud[0]) // 4
    steady = pcm[loud[0] + quarter:loud[-1] - quarter]
    hz = sum(a <= 0 < b for a, b in zip(steady, steady[1:])) * SAMPLE_RATE / len(steady)
    return AudioMeasurement(hz, start + loud[0] / SAMPLE_RATE, start + loud[-1] / SAMPLE_RATE,
                            start + len(pcm) / SAMPLE_RATE)


def make_source(root, suffix):
    source = root / ("source" + suffix)
    sub = root / "captions.srt"
    sub.write_text("1\n00:00:00,750 --> 00:00:01,450\nfirst cue\n\n"
                   "2\n00:00:02,125 --> 00:00:03,700\nsecond cue\n", encoding="utf8")
    chapters = root / "chapters.ffmeta"
    chapters.write_text(";FFMETADATA1\n[CHAPTER]\nTIMEBASE=1/1000\nSTART=0\nEND=1250\n"
                        "title=Beginning\n[CHAPTER]\nTIMEBASE=1/1000\nSTART=1250\nEND=4000\n"
                        "title=Event\n", encoding="utf8")
    tool("ffmpeg", ["-y", "-f", "lavfi", "-i", "testsrc2=s=320x180:r=120:d=4",
                    "-f", "lavfi", "-i", "aevalsrc='0.32*sin(2*PI*440*t)*between(t,1,3)':s=48000:d=4",
                    "-itsoffset", "0.25", "-f", "lavfi", "-i",
                    "aevalsrc='0.3*sin(2*PI*660*t)*between(t,1,2.5)':s=48000:d=3.75",
                    "-i", sub, "-f", "ffmetadata", "-i", chapters,
                    "-map", "0:v", "-map", "1:a", "-map", "2:a", "-map", "3:s",
                    "-map_chapters", "4", "-c:v", "libx264", "-preset", "veryfast", "-crf", "10",
                    "-g", "120", "-bf", "3", "-x264-params", "b-adapt=0", "-c:a", "aac",
                    "-metadata:s:a:0", "language=eng", "-metadata:s:a:1", "language=fra",
                    "-b:a", "88k", "-c:s", "mov_text" if suffix == ".mp4" else "srt", source])
    return source


@pytest.fixture(scope="module", params=(".mkv", ".mp4"))
def high_fps(request, tmp_path_factory):
    root = tmp_path_factory.mktemp("retime-media")
    source = make_source(root, request.param)
    frames = video_frames(source)
    assert len(frames) == 480 and any(f["pict_type"] == "B" for f in frames)
    return probe(source)


def deliver(info, output, **changes):
    settings = Settings(encoder="libx264", preset="fast", audio_policy="copy", **changes)
    plan = build_plan(info, settings)
    assert not plan.errors, plan.errors
    result = run_job(plan, str(output))
    return json.loads(Path(result["report_path"]).read_text(encoding="utf8"))


def assert_aligned(source, output, speed, *, pitch_follows=False):
    original = inspect(source, "-show_streams", "-show_chapters")
    actual = inspect(output, "-show_streams", "-show_chapters")
    source_audio = [s for s in original["streams"] if s["codec_type"] == "audio"]
    out_audio = [s for s in actual["streams"] if s["codec_type"] == "audio"]
    assert len(source_audio) == len(out_audio) == 2
    for track, (src, dst) in enumerate(zip(source_audio, out_audio)):
        assert dst["sample_rate"] == src["sample_rate"] == "48000"
        assert dst["channels"] == src["channels"]
        assert dst["tags"]["language"] == src["tags"]["language"]
        a, b = measure_audio(source, track), measure_audio(output, track)
        assert b.hz == pytest.approx(a.hz * (speed if pitch_follows else 1), abs=5)
        # Allow codec priming + short-time stretch window (one or two AAC frames).
        assert b.onset == pytest.approx(a.onset / speed, abs=0.065)
        assert b.offset == pytest.approx(a.offset / speed, abs=0.065)
        assert b.last_sample == pytest.approx(a.last_sample / speed, abs=0.065)
    src_cues, out_cues = subtitle_cues(source), subtitle_cues(output)
    assert len(src_cues) == len(out_cues) == 2
    for (text, start, end), (rendered, a, b) in zip(src_cues, out_cues):
        assert rendered == text
        assert (a, b) == pytest.approx((start / speed, end / speed), abs=0.003)
    assert len(original["chapters"]) == len(actual["chapters"]) == 2
    for old, new in zip(original["chapters"], actual["chapters"]):
        assert new["tags"]["title"] == old["tags"]["title"]
        for key in ("start_time", "end_time"):
            assert float(new[key]) == pytest.approx(float(old[key]) / speed, abs=0.003)


def assert_video_clock(source, output, speed):
    before = [float(f["best_effort_timestamp_time"]) for f in video_frames(source)]
    after = [float(f["best_effort_timestamp_time"]) for f in video_frames(output)]
    assert len(before) == len(after)
    assert after[0] == pytest.approx(before[0] / speed, abs=0.002)
    assert [t - after[0] for t in after] == pytest.approx([(t - before[0]) / speed for t in before], abs=0.002)


@pytest.mark.parametrize("speed", ("2", "0.5"))
def test_speed_only_preserves_every_original_frame_and_audio_pitch(high_fps, tmp_path, speed):
    out = tmp_path / ("speed" + high_fps.suffix)
    report = deliver(high_fps, out, mode="speed", speed_factor=speed)
    assert report["validation_mode"] == "retime"
    assert packet_hashes(out, "v:0") == packet_hashes(high_fps.path, "v:0")
    assert decoded_hashes(out) == decoded_hashes(high_fps.path)
    assert_video_clock(high_fps.path, out, float(speed))
    assert_aligned(high_fps.path, out, float(speed))


@pytest.mark.parametrize("speed", ("0.5", "2"))
def test_rubberband_renumbers_neither_track_nor_video_packet(high_fps, tmp_path, speed):
    if b" rubberband " not in tool("ffmpeg", ["-filters"]):
        pytest.skip("This FFmpeg build has no Rubber Band filter")
    out = tmp_path / ("rubberband" + high_fps.suffix)
    report = deliver(high_fps, out, mode="speed", speed_factor=speed, speed_audio_engine="rubberband")
    assert report["retime"]["audio_engine"] == "rubberband"
    assert packet_hashes(out, "v:0") == packet_hashes(high_fps.path, "v:0")
    assert_video_clock(high_fps.path, out, float(speed))
    assert_aligned(high_fps.path, out, float(speed))


@pytest.mark.parametrize("speed", ("1", "0.5", "2"))
def test_size_cap_with_independent_speed_control(high_fps, tmp_path, speed):
    out = tmp_path / ("compressed" + high_fps.suffix)
    cap = 190 * 1024
    assert Path(high_fps.path).stat().st_size > cap
    report = deliver(high_fps, out, mode="size", speed_factor=speed, target_bytes=cap)
    assert out.stat().st_size < cap
    assert bool(report.get("retime")) == (speed != "1")
    assert packet_hashes(out, "v:0") != packet_hashes(high_fps.path, "v:0")
    assert_video_clock(high_fps.path, out, float(speed))
    assert_aligned(high_fps.path, out, float(speed))
    if speed == "1":
        for track in ("a:0", "a:1"):
            assert packet_hashes(out, track) == packet_hashes(high_fps.path, track)


def test_optional_rate_cap_and_pitch_shift(high_fps, tmp_path):
    out = tmp_path / ("rate-limit" + high_fps.suffix)
    deliver(high_fps, out, mode="speed", speed_factor="0.5", speed_max_fps="30", speed_change_pitch=True)
    frames = video_frames(out)
    assert len(frames) == 240
    pts = [float(f["best_effort_timestamp_time"]) for f in frames]
    assert (pts[-1] - pts[0]) == pytest.approx(239 / 30, abs=0.035)
    assert min(b - a for a, b in zip(pts, pts[1:])) >= 1 / 30 - 0.001
    assert_aligned(high_fps.path, out, 0.5, pitch_follows=True)


def test_vfr_nonbinding_cap_preserves_silent_packets_and_irregular_spacing(tmp_path):
    source = tmp_path / "irregular.mp4"
    tool("ffmpeg", ["-y", "-f", "lavfi", "-i", "testsrc2=s=160x90:r=120:d=2",
                    "-vf", "select='not(mod(n,3))+not(mod(n,5))'", "-fps_mode", "vfr",
                    "-c:v", "libx264", "-bf", "3", source])
    out = tmp_path / "irregular-retimed.mp4"
    deliver(probe(source), out, mode="speed", speed_factor="3/2", speed_max_fps="1000")
    assert packet_hashes(source, "v:0") == packet_hashes(out, "v:0")
    assert_video_clock(source, out, 1.5)
    streams = inspect(out, "-show_streams")["streams"]
    assert [s["codec_type"] for s in streams] == ["video"]


def test_identity_speed_has_independent_identical_output(high_fps, tmp_path):
    source = Path(high_fps.path)
    out = tmp_path / ("one-times" + high_fps.suffix)
    deliver(high_fps, out, mode="speed", speed_factor="1.0")
    assert out.read_bytes() == source.read_bytes()
    assert not out.samefile(source)


def test_fractional_speed_and_lossless_quality_on_mkv(tmp_path, monkeypatch):
    # Fail promptly if the combined export stops consuming this MKV mid-stream.
    from compressor import engine

    original_lines = engine._lines

    def bounded_process(*args, **kwargs):
        kwargs["timeout_seconds"] = min(kwargs.get("timeout_seconds") or 60, 60)
        return original_lines(*args, **kwargs)
    monkeypatch.setattr(engine, "_lines", bounded_process)

    source = make_source(tmp_path, ".mkv")
    out = tmp_path / "lossless-at-180fps.mkv"
    report = deliver(probe(source), out, mode="quality", quality=0, speed_factor="3/2")
    assert report["checks"]["lossless_pixels"] is True
    stream = inspect(out, "-select_streams", "v:0", "-show_streams")["streams"][0]
    assert Fraction(stream["avg_frame_rate"]) == 180
    assert len(video_frames(out)) == 480
    assert decoded_hashes(out) == decoded_hashes(source)
    assert_video_clock(source, out, 1.5)
    assert_aligned(source, out, 1.5)
