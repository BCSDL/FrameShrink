"""End-to-end native Matroska checks. All artifacts live in pytest's scratch."""
from fractions import Fraction
import json
import os
from pathlib import Path
import shutil
import subprocess

import pytest


SOURCE = Path(__file__).resolve().parents[1] / "mobile-local/ios/Sources"


@pytest.fixture(autouse=True)
def isolate_ui_preferences():
    # This native bridge suite also runs on hosts without Qt.
    pass


@pytest.fixture(scope="module")
def bridge(tmp_path_factory):
    compiler = shutil.which("cc") or shutil.which("gcc") or shutil.which("clang")
    if not compiler or not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("Native C compiler and FFmpeg required")
    folder = tmp_path_factory.mktemp("bridge")
    for name in ("FSBridge.h", "FSBridge.c"):
        shutil.copyfile(SOURCE / name, folder / name)
    (folder / "main.c").write_text(r'''
#include <stdio.h>
#include <string.h>
#include "FSBridge.h"
int main(int argc, char **argv) {
    if (argc < 2) return 2;
    char error[512] = {0};
    int status = !strcmp(argv[1], "extract") ? fs_extract("input.mkv", ".", error, sizeof(error))
               : !strcmp(argv[1], "pcm") ? fs_pcm("input.mkv", ".", 0, error, sizeof(error))
               : fs_remux("input.mkv", ".", "encoded.mp4", argv[1], error, sizeof(error));
    if (status) fprintf(stderr, "%s\n", error);
    return status ? 1 : 0;
}
''', encoding="ascii")
    exe = "bridge.exe" if os.name == "nt" else "bridge"
    flags = ["-save-temps=obj"] if os.name == "nt" else []
    subprocess.run([compiler, *flags, "-std=c11", "-Wall", "-Wextra", "-Werror", "-O2",
                    "main.c", "FSBridge.c", "-o", exe, "-lm"], cwd=folder, check=True,
                   env=dict(os.environ, TEMP=str(folder), TMP=str(folder), TMPDIR=str(folder)))

    def invoke(command, *, reject=False):
        result = subprocess.run([folder / exe, command], capture_output=True)
        if reject:
            assert result.returncode == 1 and result.stderr
        else:
            assert result.returncode == 0, result.stderr.decode(errors="replace")
    return invoke


def ff(*args):
    subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-xerror", "-y", *args], check=True)


def probe(path, *args):
    return json.loads(subprocess.check_output(["ffprobe", "-v", "error", *args, "-of", "json", path]))


def samples(path, lane):
    data = probe(path, "-select_streams", lane, "-show_packets", "-show_data_hash", "sha256")
    return [(p["stream_index"], Fraction(p["pts_time"]), p.get("duration_time"), p["size"], p["data_hash"])
            for p in data["packets"]]


def hdr(path):
    frame = probe(path, "-read_intervals", "%+#8", "-select_streams", "v:0", "-show_frames")["frames"][0]
    fields = ("pix_fmt", "color_transfer", "color_primaries", "color_space", "color_range")
    static = [s for s in frame.get("side_data_list", []) if "max_luminance" in s or "max_content" in s]
    assert len(static) == 2
    return {k: frame[k] for k in fields}, static


@pytest.mark.parametrize("hevc", [False, True])
def test_remux_preserves_timing_and_float_tracks(tmp_path, monkeypatch, bridge, hevc):
    monkeypatch.chdir(tmp_path)
    encoder = "libx265" if hevc else "libx264"
    if encoder not in subprocess.check_output(["ffmpeg", "-hide_banner", "-encoders"]).decode(errors="replace"):
        pytest.skip(f"FFmpeg lacks {encoder}")
    channels = 8 if hevc else 2
    args = ["-f", "lavfi", "-i", "testsrc2=size=320x180:rate=60:duration=2"]
    for n in range(6):
        args += ["-f", "lavfi", "-i", f"sine=frequency={400+100*n}:sample_rate=48000:duration=2"]
    for n in range(7):
        args += ["-map", str(n)]
    codec = ["-c:v", encoder, "-preset", "fast", "-bf", "3", "-g", "24"]
    if hevc:
        codec += ["-pix_fmt", "yuv420p10le", "-color_range", "tv", "-color_trc", "smpte2084",
                  "-color_primaries", "bt2020", "-colorspace", "bt2020nc", "-x265-params",
                  "pools=2:log-level=error:colorprim=9:transfer=16:colormatrix=9:range=limited:"
                  "master-display=G(13250,34500)B(7500,3000)R(34000,16000)"
                  "WP(15635,16450)L(10000000,1):max-cll=1000,400"]
    ff(*args, *codec, "-c:a", "pcm_f32le", "-ac", str(channels), "-metadata:s:a:1", "title=Voice", "input.mkv")
    bridge("extract")
    info = Path("info.txt").read_text(encoding="ascii").splitlines()
    assert len(info) == 7 and info[0].endswith(f" {2*48000*channels*4*6} 6")
    assert info[1].endswith(f" 48000 {channels} 1 1")
    original = samples("input.mkv", "v")
    assert len(original) == 120 and original != sorted(original)
    assert [(p[1], p[4]) for p in original] == [(p[1], p[4]) for p in samples("video.mp4", "v")]
    ff("-i", "video.mp4", "-map", "0:v", "-c:v", encoder, "-preset", "ultrafast", "-bf", "0",
       "-g", "24", "-enc_time_base", "demux", "-fps_mode", "passthrough",
       *(["-tag:v", "hvc1", "-x265-params", "pools=2:log-level=error"] if hevc else []), "encoded.mp4")
    bridge("output.mkv")
    ff("-i", "output.mkv", "-map", "0", "-f", "null", "-")
    assert sorted(p[1] for p in original) == [p[1] for p in samples("output.mkv", "v")]
    assert samples("input.mkv", "a") == samples("output.mkv", "a")
    tracks = probe("output.mkv", "-select_streams", "a", "-show_streams")["streams"]
    assert len(tracks) == 6 and tracks[1]["tags"]["title"] == "Voice"
    assert all(s["codec_name"] == "pcm_f32le" and s["channels"] == channels for s in tracks)
    if hevc:
        assert hdr("input.mkv") == hdr("video.mp4") == hdr("output.mkv")
        from tools.iphone_obs_trial import audit_pair
        result = audit_pair(Path("input.mkv"), Path("output.mkv"), Path("output.mkv").stat().st_size + 1)
        assert result["strict_match"], result["checks"]
        assert result["source"]["video"]["decoded_frames"] == 120
    else:
        bridge("pcm")
        assert Path("0.pcm").stat().st_size == 2 * 48000 * 2 * 4
        ff("-f", "f32le", "-ac", "2", "-ar", "48000", "-i", "0.pcm", "-c:a", "aac", "0.m4a")
        for i in range(1, 6):
            Path(f"{i}.drop").touch()
        bridge("aac.mkv")
        ff("-i", "aac.mkv", "-map", "0", "-f", "null", "-")
        audio, = probe("aac.mkv", "-select_streams", "a", "-show_streams")["streams"]
        assert (audio["codec_name"], audio["sample_rate"], audio["channels"]) == ("aac", "48000", 2)
    bridge("output.mkv", reject=True)
    assert samples("input.mkv", "a") == samples("output.mkv", "a")
    # Decoder-order replacement must fail closed.
    shutil.copyfile("video.mp4", "encoded.mp4")
    bridge("reordered.mkv", reject=True)
    assert not Path("reordered.mkv").exists()


def test_chapters_subtitles_attachments_and_missing_frames(tmp_path, monkeypatch, bridge):
    monkeypatch.chdir(tmp_path)
    if "libx264" not in subprocess.check_output(["ffmpeg", "-hide_banner", "-encoders"]).decode(errors="replace"):
        pytest.skip("FFmpeg lacks libx264")
    Path("note.txt").write_text("FrameShrink attachment", encoding="ascii")
    Path("sub.srt").write_text("1\n00:00:00,100 --> 00:00:00,800\nsubtitle\n", encoding="ascii")
    Path("meta.txt").write_text(
        ";FFMETADATA1\ntitle=Preserve\n[CHAPTER]\nTIMEBASE=1/1000\nSTART=0\nEND=1000\ntitle=First\n",
        encoding="ascii")
    ff("-f", "lavfi", "-i", "testsrc2=size=256x144:rate=30:duration=1", "-i", "sub.srt",
       "-i", "meta.txt", "-map", "0:v", "-map", "1:s", "-map_metadata", "2", "-map_chapters", "2",
       "-c:v", "libx264", "-g", "12", "-bf", "0", "-c:s", "srt", "-attach", "note.txt",
       "-metadata:s:t:0", "mimetype=text/plain", "input.mkv")
    bridge("extract")
    ff("-i", "video.mp4", "-map", "0:v", "-c", "copy", "-frames:v", "29", "encoded.mp4")
    bridge("missing.mkv", reject=True)
    assert not Path("missing.mkv").exists()
    shutil.copyfile("video.mp4", "encoded.mp4")
    bridge("output.mkv")
    assert samples("input.mkv", "s") == samples("output.mkv", "s")
    fields = ("-show_chapters", "-show_entries", "format_tags=title:chapter")
    assert probe("input.mkv", *fields) == probe("output.mkv", *fields)
    ff("-dump_attachment:t:0", "copied.txt", "-i", "output.mkv", "-map", "0:v", "-f", "null", "-")
    assert Path("copied.txt").read_bytes() == Path("note.txt").read_bytes()


def test_reject_unsupported_and_truncated_files(tmp_path, monkeypatch, bridge):
    monkeypatch.chdir(tmp_path)
    ff("-f", "lavfi", "-i", "testsrc2=duration=0.4:size=128x80:rate=30", "-c:v", "mpeg4", "input.mkv")
    original = Path("input.mkv").read_bytes()
    for sample in (original, original[:3], original[:-10]):
        Path("input.mkv").write_bytes(sample)
        for _ in range(4 if os.name == "nt" else 1):
            bridge("extract", reject=True)
        assert Path("input.mkv").read_bytes() == sample
        assert not Path("video.mp4").exists() and not Path("info.txt").exists()
