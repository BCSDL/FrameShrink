"""Real demux/decode verification, with intentionally different scenes and lengths."""
import json
import subprocess
import threading

import pytest

from compressor.merge import compare_files, merge_files

pytestmark = pytest.mark.integration


def ff(*args):
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-xerror", *map(str, args)], check=True)


def packets(path):
    info = json.loads(subprocess.check_output(
        ["ffprobe", "-v", "error", "-show_streams", "-show_packets", "-show_data_hash", "sha256",
         "-of", "json", str(path)]))
    tracks = [[] for _ in info["streams"]]
    for packet in info["packets"]:
        tracks[packet["stream_index"]].append(packet["data_hash"])
    return tracks


def movie(path, i=0, *, rate=60, hz=48000, channels=2, tracks=1, audio=True):
    duration = [1, 1.5, .75][i]
    args = ["-f", "lavfi", "-i", f"testsrc2=size=160x96:rate={rate}:duration={duration}"]
    if audio:
        args += ["-f", "lavfi", "-i", f"sine=frequency={330+110*i}:sample_rate={hz}:duration={duration}"]
    args += ["-map", "0:v", "-vf", f"hue=h={i*50}"]
    if audio:
        args += ["-map", "1:a"] * tracks + ["-ac", str(channels)]
    if path.suffix == ".mkv":
        args += ["-c:v", "libx265", "-preset", "ultrafast", "-pix_fmt", "yuv420p10le",
                 "-x265-params", "log-level=error:pools=2:hdr10=1:colorprim=bt2020:transfer=smpte2084:"
                 "colormatrix=bt2020nc:master-display=G(13250,34500)B(7500,3000)R(34000,16000)"
                 "WP(15635,16450)L(10000000,1):max-cll=1000,400", "-c:a", "pcm_f32le"]
    else:
        args += ["-c:v", "libx264", "-preset", "veryfast", "-c:a", "aac"]
    ff(*args, path)
    return path


def quiet(*_):
    pass


@pytest.mark.parametrize("suffix,tracks", [(".mov", 1), (".mkv", 6), (".mp4", 1)])
def test_order_duration_and_all_streams(tmp_path, suffix, tracks):
    paths = [movie(tmp_path / f"第 {i} 段'test{suffix}", i, tracks=tracks) for i in [2, 0, 1]]
    before = [packets(p) for p in paths]
    assert "一致" in compare_files(paths, quiet, threading.Event())
    dest = tmp_path / "out" / ("合并" + suffix)
    progress = []
    merge_files(paths, dest, lambda p, m: progress.append(p), threading.Event())
    assert packets(dest) == [sum(track, []) for track in zip(*before)]
    assert len(before[0]) == tracks + 1
    data = json.loads(subprocess.check_output(["ffprobe", "-v", "error", "-show_format", "-show_streams",
                                              "-count_frames", "-of", "json", str(dest)]))
    assert abs(float(data["format"]["duration"]) - 3.25) < .003
    assert int(data["streams"][0]["nb_read_frames"]) == 195
    if tracks == 6:
        assert data["streams"][0]["color_transfer"] == "smpte2084"
        assert all(a["codec_name"] == "pcm_f32le" for a in data["streams"][1:])
    assert progress == sorted(progress)
    assert not list(dest.parent.glob(".frameshrink-merge-*"))


def test_mismatch_and_cancel_are_atomic(tmp_path):
    a = movie(tmp_path / "a.mov")
    b = movie(tmp_path / "b.mov", 1)
    c = movie(tmp_path / "c.mov", 2, hz=44100, rate=30)
    d = tmp_path / "d.mov"
    ff("-display_rotation", "90", "-i", a, "-map", "0", "-c", "copy", d)
    dest = tmp_path / "new.mov"
    with pytest.raises(ValueError) as exc:
        merge_files([a, b, c, d], dest, quiet, threading.Event())
    message = str(exc.value)
    assert all(label in message for label in ["第 3 段", "第 4 段", "采样率", "帧率", "旋转角度"])
    cancel = threading.Event()
    with pytest.raises(RuntimeError, match="取消"):
        merge_files([a, b], dest, lambda p, m: cancel.set() if p >= .65 else None, cancel)
    assert not dest.exists() and not list(tmp_path.glob(".frameshrink-merge-*"))
    assert a.exists() and b.exists() and c.exists()


def test_chapters_and_subtitles(tmp_path):
    sources = []
    for i in [0, 1]:
        silent = movie(tmp_path / f"silent{i}.mkv", i, audio=False)
        sub = tmp_path / f"{i}.srt"
        sub.write_text(f"1\n00:00:00,050 --> 00:00:00,400\npart {i}\n", encoding="utf8")
        meta = tmp_path / f"{i}.ffmeta"
        meta.write_text(f";FFMETADATA1\n[CHAPTER]\nTIMEBASE=1/1000\nSTART=0\nEND=500\ntitle=chapter {i}\n")
        path = tmp_path / f"{i}.mkv"
        ff("-i", silent, "-i", sub, "-f", "ffmetadata", "-i", meta, "-map", "0:v", "-map", "1",
           "-map_chapters", "2", "-c", "copy", path)
        sources.append(path)
    out = tmp_path / "chapters.mkv"
    merge_files(sources, out, quiet, threading.Event())
    info = json.loads(subprocess.check_output(["ffprobe", "-v", "error", "-show_chapters", "-of", "json", str(out)]))
    assert [c["tags"]["title"] for c in info["chapters"]] == ["chapter 0", "chapter 1"]
    assert float(info["chapters"][1]["start_time"]) == pytest.approx(1.)
    assert packets(out)[1] == sum((packets(s)[1] for s in sources), [])


def test_oriented_phone_tags_and_chain(tmp_path):
    from compressor.control import TaskControl
    from compressor.planner import Settings
    paths = []
    for i in range(2):
        path = tmp_path / f"phone{i}.mov"
        src = movie(tmp_path / f"raw{i}.mov", i)
        ff("-display_rotation", "90", "-i", src, "-map", "0", "-c", "copy",
           "-metadata", "com.apple.quicktime.make=Apple", "-movflags", "+use_metadata_tags", path)
        paths.append(path)
    out = tmp_path / "portrait.mov"
    merge_files(paths, out, quiet, threading.Event())
    metadata = json.loads(subprocess.check_output(["ffprobe", "-v", "error", "-show_format", "-show_streams",
                                                  "-of", "json", str(out)]))
    assert metadata["format"]["tags"]["com.apple.quicktime.make"] == "Apple"
    assert metadata["streams"][0]["side_data_list"][0]["rotation"] == 90
    speed = tmp_path / "speed.mov"
    settings = Settings(mode="speed", speed_factor="2", encoder="cpu", acceleration="cpu")
    merge_files([tmp_path / "raw0.mov", tmp_path / "raw1.mov"], speed, quiet, TaskControl(), settings=settings)
    data = json.loads(subprocess.check_output(["ffprobe", "-v", "error", "-show_format", "-show_streams",
                                              "-of", "json", str(speed)]))
    assert float(data["format"]["duration"]) == pytest.approx(1.25, abs=.05)
    assert int(data["streams"][0]["nb_frames"]) == 150
    assert not list(tmp_path.glob(".frameshrink-merge-*"))
