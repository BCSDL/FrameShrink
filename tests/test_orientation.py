"""Compare decoded presentation against an independent pixel coordinate transform."""
from array import array
from fractions import Fraction
from hashlib import sha256
import json
from pathlib import Path

import pytest

from compressor.engine import run_job
from compressor.media import probe
from compressor.planner import Settings, build_plan
from test_retime import inspect, packet_hashes, subtitle_cues, tool, video_frames


pytestmark = pytest.mark.integration


def recording(folder, suffix, *, silent=False):
    """Moving asymmetric YUV test pattern with B frames, offset sound and captions."""
    src = folder / ("camera" + suffix)
    args = ["-f", "lavfi", "-i", "testsrc2=s=96x64:r=120:d=0.6"]
    if not silent:
        subtitle = folder / "labels.srt"
        subtitle.write_text("1\n00:00:00,125 --> 00:00:00,375\nleft hand\n", encoding="utf8")
        chapters = folder / "chapters.ffmeta"
        chapters.write_text(";FFMETADATA1\n[CHAPTER]\nTIMEBASE=1/1000\n"
                            "START=0\nEND=250\ntitle=Start\n[CHAPTER]\nTIMEBASE=1/1000\n"
                            "START=250\nEND=600\ntitle=Turn\n", encoding="utf8")
        args += ["-itsoffset", "0.125", "-f", "lavfi", "-i", "sine=f=440:r=48000:d=0.45",
                 "-i", subtitle, "-f", "ffmetadata", "-i", chapters, "-map", "0:v",
                 "-map", "1:a", "-map", "2:s", "-map_chapters", "3", "-metadata:s:a:0", "language=eng",
                 "-c:a", "aac", "-c:s", "mov_text" if suffix == ".mp4" else "srt"]
    tool("ffmpeg", [*args, "-c:v", "libx264", "-crf", "12", "-preset", "veryfast", "-bf", "3",
                    "-x264-params", "b-adapt=0", "-pix_fmt", "yuv420p", src])
    return src


@pytest.fixture(scope="module")
def recordings(tmp_path_factory):
    folder = tmp_path_factory.mktemp("orientation-fixtures")
    mp4 = recording(folder, ".mp4")
    mkv = recording(folder, ".mkv")
    silent = recording(tmp_path_factory.mktemp("orientation-silent"), ".mkv", silent=True)
    tagged = folder / "phone.mp4"
    # A non-identity transform combining a quarter turn and a reflection.
    tool("ffmpeg", ["-display_rotation:v:0", "90", "-display_hflip:v:0", "-i", mp4, "-map", "0:v:0",
                    "-map", "0:a", "-map", "0:s", "-map_chapters", "0", "-c", "copy", tagged])
    return {name: probe(path) for name, path in (("mp4", mp4), ("mkv", mkv),
                                                  ("phone", tagged), ("silent", silent))}


def transformed_plane(source, width, height, angle, mirror):
    rows = [source[offset:offset + width] for offset in range(0, len(source), width)]
    assert len(rows) == height
    if angle == 90:
        rows = [bytes(col) for col in zip(*reversed(rows))]
    elif angle == 180:
        rows = [row[::-1] for row in reversed(rows)]
    elif angle == 270:
        rows = [bytes(col) for col in reversed(list(zip(*rows)))]
    if mirror == "horizontal":
        rows = [row[::-1] for row in rows]
    if mirror == "vertical":
        rows.reverse()
    return b"".join(rows)


def rendered_yuv(path, autorotate=True):
    inputs = [] if autorotate else ["-noautorotate"]
    return tool("ffmpeg", [*inputs, "-i", path, "-map", "0:v:0", "-fps_mode", "passthrough",
                           "-pix_fmt", "yuv420p", "-threads", "1", "-f", "rawvideo", "-"])


def expected_yuv(source, width, height, angle, mirror):
    planes = ((width, height), (width // 2, height // 2), (width // 2, height // 2))
    pos = 0
    output = bytearray()
    while pos < len(source):
        for w, h in planes:
            end = pos + w * h
            output.extend(transformed_plane(source[pos:end], w, h, angle, mirror))
            pos = end
    return bytes(output)


@pytest.mark.parametrize("camera,method,angle,mirror", [
    ("mp4", "pixels", 90, "none"),
    ("mkv", "pixels", 270, "none"),
    ("silent", "pixels", 180, "none"),
    ("mp4", "pixels", 0, "horizontal"),
    ("mkv", "pixels", 0, "vertical"),
    ("phone", "pixels", 90, "horizontal"),
    ("mp4", "metadata", 270, "vertical"),
    ("mp4", "metadata", 0, "horizontal"),
    ("phone", "metadata", 90, "none"),
])
def test_orientation_pixels_packets_and_time(recordings, tmp_path, camera, method, angle, mirror):
    info = recordings[camera]
    source = Path(info.path)
    original_file = sha256(source.read_bytes()).digest()
    out = tmp_path / ("oriented" + source.suffix)
    settings = Settings(mode="orient", orientation_rotation=angle, orientation_mirror=mirror,
                        orientation_method=method)
    plan = build_plan(info, settings)
    assert not plan.errors, plan.errors
    result = run_job(plan, str(out))
    assert sha256(source.read_bytes()).digest() == original_file
    assert not out.samefile(source)
    assert json.loads(Path(result["report_path"]).read_text("utf-8"))["bytes"] == out.stat().st_size

    initial_width, initial_height = (64, 96) if camera == "phone" else (96, 64)
    actual = inspect(out, "-show_streams", "-show_chapters")
    stream = next(s for s in actual["streams"] if s["codec_type"] == "video")
    expected_size = (initial_height, initial_width) if angle in (90, 270) else (initial_width, initial_height)
    assert (stream["width"], stream["height"]) == ((96, 64) if method == "metadata" else expected_size)
    assert Fraction(stream["avg_frame_rate"]) == 120 and stream["pix_fmt"] == "yuv420p"
    before = rendered_yuv(source)
    expected = expected_yuv(before, initial_width, initial_height, angle, mirror)
    assert len(expected) == 72 * 96 * 64 * 3 // 2
    assert rendered_yuv(out) == expected
    if method == "metadata":
        assert packet_hashes(out, "v:0") == packet_hashes(source, "v:0")
    else:
        assert rendered_yuv(out, autorotate=False) == expected

    src_frames = video_frames(source)
    assert any(f["pict_type"] == "B" for f in src_frames)
    assert [float(f["best_effort_timestamp_time"]) for f in video_frames(out)] == pytest.approx(
        [float(f["best_effort_timestamp_time"]) for f in src_frames], abs=.0011)
    if camera == "silent":
        assert len(actual["streams"]) == 1
        return
    original = inspect(source, "-show_streams", "-show_chapters")
    assert [s["codec_type"] for s in actual["streams"]] == [s["codec_type"] for s in original["streams"]]
    assert subtitle_cues(out) == subtitle_cues(source)
    assert [(c["start_time"], c["end_time"], c["tags"]["title"]) for c in actual["chapters"]] == [
        (c["start_time"], c["end_time"], c["tags"]["title"]) for c in original["chapters"]]
    src_audio = next(s for s in original["streams"] if s["codec_type"] == "audio")
    dst_audio = next(s for s in actual["streams"] if s["codec_type"] == "audio")
    for field in ("codec_name", "sample_rate", "channels", "channel_layout"):
        assert dst_audio[field] == src_audio[field]
    assert dst_audio["tags"]["language"] == src_audio["tags"]["language"] == "eng"
    assert float(dst_audio["start_time"]) == pytest.approx(float(src_audio["start_time"]), abs=.0011)
    assert packet_hashes(out, "a:0") == packet_hashes(source, "a:0")


def test_metadata_only_rejects_incompatible_container(recordings):
    plan = build_plan(recordings["mkv"], Settings(mode="orient", orientation_rotation=90,
                                                  orientation_mirror="none", orientation_method="metadata"))
    assert plan.errors


def test_never_replaces_source_or_existing_output(recordings, tmp_path):
    info = recordings["mp4"]
    plan = build_plan(info, Settings(mode="orient", orientation_rotation=90))
    assert not plan.errors
    occupied = tmp_path / "existing.mp4"
    occupied.write_bytes(b"existing output")
    for destination in (Path(info.path), occupied):
        original = destination.read_bytes()
        with pytest.raises((ValueError, FileExistsError)):
            run_job(plan, str(destination))
        assert destination.read_bytes() == original


@pytest.mark.parametrize("suffix,rate,mux", ((".mkv", 120, ()), (".mp4", 120, ()),
                        (".mp4", 120, ("-output_ts_offset", "2.25", "-movie_timescale", "1001")),
                        (".mp4", 2000, ())))
def test_variable_rate_with_b_frames(suffix, rate, mux, tmp_path):
    source = tmp_path / ("vfr" + suffix)
    out = tmp_path / ("turned" + suffix)
    tool("ffmpeg", ["-f", "lavfi", "-i", f"testsrc2=s=96x64:r={rate}:d={72/rate}", "-vf",
                    "select='not(mod(n,3))+not(mod(n,5))'", "-fps_mode", "vfr",
                    "-c:v", "libx264", "-bf", "3", "-x264-params", "b-adapt=0", *mux, source])
    original = video_frames(source)
    stamps = [float(f["best_effort_timestamp_time"]) for f in original]
    assert any(f["pict_type"] == "B" for f in original)
    assert len({round(b - a, 6) for a, b in zip(stamps, stamps[1:])}) > 2
    plan = build_plan(probe(source), Settings(mode="orient", orientation_rotation=270))
    assert not plan.errors, plan.errors
    run_job(plan, str(out))
    assert [float(f["best_effort_timestamp_time"]) for f in video_frames(out)] == pytest.approx(stamps, abs=.0011)
    assert rendered_yuv(out, False) == expected_yuv(rendered_yuv(source), 96, 64, 270, "none")
    if suffix == ".mp4":
        # B-frame decode preroll can let the movie edit end a fraction of a
        # millisecond after the last displayed sample. Both clocks must survive.
        def endpoints(path):
            stream = inspect(path, "-select_streams", "v:0", "-show_streams")["streams"][0]
            tb = Fraction(stream["time_base"])
            frame = tool("ffmpeg", ["-copyts", "-i", path, "-map", "0:v:0", "-fps_mode", "passthrough",
                                    "-enc_time_base", "demux", "-f", "framehash", "-"]).splitlines()[-1].split(b",")
            return tb * int(stream["duration_ts"]), tb * (int(frame[2]) + int(frame[3]))

        assert endpoints(out) == endpoints(source)


def test_rotated_anamorphic_hdr10_preserves_samples_and_mastering(tmp_path):
    source = tmp_path / "hdr.mkv"
    out = tmp_path / "portrait.mkv"
    hdr = ("log-level=error:colorprim=bt2020:transfer=smpte2084:colormatrix=bt2020nc:"
           "master-display=G(13250,34500)B(7500,3000)R(34000,16000)WP(15635,16450)L(10000000,50):"
           "max-cll=1000,400")
    tool("ffmpeg", ["-f", "lavfi", "-i", "testsrc2=s=160x96:r=24:d=0.5", "-vf", "setsar=4/3",
                    "-c:v", "libx265", "-preset", "ultrafast", "-pix_fmt", "yuv420p10le", "-x265-params", hdr,
                    "-color_range", "tv", "-colorspace", "bt2020nc", "-color_primaries", "bt2020",
                    "-color_trc", "smpte2084", source])
    info = probe(source)
    plan = build_plan(info, Settings(mode="orient", orientation_rotation=90))
    assert not plan.errors, plan.errors
    run_job(plan, str(out))
    actual = probe(out)
    assert (actual.video["width"], actual.video["height"]) == (96, 160)
    assert actual.video["sample_aspect_ratio"] == "3:4"
    for k in ("pix_fmt", "color_range", "color_space", "color_transfer", "color_primaries"):
        assert actual.video[k] == info.video[k]
    kinds = {"Mastering display metadata", "Content light level metadata"}
    old_hdr = {s["side_data_type"]: s for s in info.side_data if s["side_data_type"] in kinds}
    assert set(old_hdr) == kinds
    assert old_hdr == {s["side_data_type"]: s for s in actual.side_data if s["side_data_type"] in kinds}
    # Rotate 16-bit storage words without converting the 10-bit video to 8-bit.
    for plane in ("y", "u", "v"):
        options = ["-map", "0:v:0", "-vf", "extractplanes=" + plane, "-threads", "1",
                   "-pix_fmt", "gray10le", "-f", "rawvideo", "-"]
        width, height = (160, 96) if plane == "y" else (80, 48)
        original = array("H", tool("ffmpeg", ["-i", source, *options]))
        rotated = array("H", tool("ffmpeg", ["-noautorotate", "-i", out, *options]))
        assert len(original) == len(rotated) == 12 * width * height
        for start in range(0, len(original), width * height):
            expected = [original[start + (height - 1 - x) * width + y]
                        for y in range(width) for x in range(height)]
            assert list(rotated[start:start + width * height]) == expected
