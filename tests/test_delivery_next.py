"""Real mux/encode checks, kept inside the suite's scratch lease."""
import json
from pathlib import Path
import subprocess
import threading

import pytest

from compressor import engine
from compressor.media import probe
from compressor.planner import Settings, build_plan
from compressor.validation import verify_packets


def ff(*args):
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-n", *args], check=True)


def export(src, dest, **opts):
    plan = build_plan(probe(src), Settings(acceleration="cpu", preset="fast", **opts))
    assert not plan.errors, plan.errors
    result = engine.run_job(plan, str(dest))
    return json.loads(Path(result["report_path"]).read_text(encoding="utf8"))


def test_below_cap_and_force(tmp_path):
    src = tmp_path / "orig.mkv"
    ff("-f", "lavfi", "-i", "testsrc2=s=320x180:r=24:d=2", "-c:v", "libx264", src)
    dst = tmp_path / "copy.mkv"
    rep = export(src, dst, target_bytes=1048576)
    assert rep["attempts"] == [] and src.read_bytes() == dst.read_bytes() and not src.samefile(dst)
    assert not build_plan(probe(src), Settings(target_bytes=src.stat().st_size)).passthrough
    assert not build_plan(probe(src), Settings(target_bytes=1048576, width=200)).passthrough
    assert not build_plan(probe(src), Settings(target_bytes=1048576, below_limit="encode")).passthrough


def test_audio_share_repairs_do_not_repeat_video(tmp_path):
    src = tmp_path / "orig.mkv"
    ff("-f", "lavfi", "-i", "testsrc2=size=480x270:rate=1:duration=1,loop=loop=95:size=1:start=0,setpts=N/(24*TB),fps=24,trim=duration=4",
       "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=4",
       "-c:v", "libx264", "-preset", "ultrafast", "-crf", "10", "-g", "1", "-c:a", "pcm_s16le",
       "-colorspace", "bt709", "-color_range", "tv", "-color_trc", "bt709", "-color_primaries", "bt709", src)
    dst = tmp_path / "fit.mkv"
    rep = export(src, dst, target_bytes=244057, audio_policy="proportional", max_attempts=1)
    assert len(rep["attempts"]) == 1 and rep["bytes"] < 244057
    for adjustment in rep["attempts"][0]["audio_adjustments"]:
        cmd = adjustment["command"]
        assert "-c:0" not in cmd and cmd[cmd.index("-c")+1] == "copy"
    assert probe(dst).packet_sizes[1] * src.stat().st_size <= probe(src).packet_sizes[1] * dst.stat().st_size


def test_float_and_integer_pcm(tmp_path):
    src = tmp_path / "pcm.mkv"
    ff("-f","lavfi","-i","testsrc2=size=256x144:rate=24:duration=2",
       "-f","lavfi","-i","sine=frequency=700:sample_rate=48000:duration=2",
       "-map","0:v","-map","1:a","-map","1:a","-c:v","libx264",
       "-c:a:0","pcm_f32le","-c:a:1","pcm_s24le",src)
    dest = tmp_path / "lossless.mkv"
    r = export(src, dest, target_bytes=700000, audio_policy="lossless")
    assert [s["codec_name"] for s in probe(dest).audios] == ["wavpack","flac"]
    assert r["checks"]["lossless_audio_tracks"] == [1,2]
    assert dest.stat().st_size < 700000


def test_middle_subtitle_shift(tmp_path):
    def make(name, t):
        file = tmp_path / (name + ".mkv")
        sub = file.with_suffix(".srt")
        sub.write_text(f"1\n00:00:00,100 --> 00:00:00,400\nfirst\n\n2\n00:00:01,{t}00 --> 00:00:01,{t+2}00\nmid\n\n3\n00:00:03,100 --> 00:00:03,500\nlast\n", encoding="utf8")
        ff("-f","lavfi","-i","testsrc2=size=256x144:rate=24:duration=4","-i",sub,"-c:v","libx264","-c:s","copy",file)
        return probe(file)
    src = make("orig",1)
    dest = make("changed",6)
    plan = build_plan(src, Settings(target_bytes=50000))
    for reuse in (True,False):
        if not reuse:
            plan.info.packet_index.clear()
        with pytest.raises(RuntimeError, match="时间"):
            verify_packets(plan,dest,[1],{1:1},threading.Event(),lambda *args: None)
    with pytest.raises(RuntimeError, match="时间"):
        engine.verify_copied(plan,dest,[1],{1:1},None)


@pytest.mark.parametrize("hdr", [False, True])
def test_preview(tmp_path, hdr):
    from compressor.quality_preview import sample, frame_pair
    src = tmp_path / "preview.mkv"
    ff("-f", "lavfi", "-i", "testsrc2=s=320x180:r=24:d=4", "-c:v", "libx265" if hdr else "libx264",
       *(["-x265-params", "log-level=error:colorprim=bt2020:transfer=smpte2084:colormatrix=bt2020nc",
          "-colorspace", "bt2020nc", "-color_primaries", "bt2020", "-color_trc", "smpte2084", "-pix_fmt", "yuv420p10le"] if hdr else []), src)
    plan = build_plan(probe(src), Settings(acceleration="cpu", preset="fast", target_bytes=80000, below_limit="encode"))
    cancel = threading.Event()
    if hdr:
        assert plan.info.video["color_transfer"] == "smpte2084"
    r = sample(plan, None, .5, tmp_path, cancel, lambda *_: None)
    assert r["hdr"] == hdr and r["frames"] == 72
    assert "SSIM" in r["scores"] and "PSNR" in r["scores"]
    if hdr:
        assert "VMAF" not in r["scores"]
    for frame in [0, 45, 71]:
        images, extra = frame_pair(plan, r, frame, tmp_path, cancel)
        assert all(image[1:4] == b"PNG" for image in images)


@pytest.mark.parametrize("mode", ["size", "quality"])
def test_vp9_webm(tmp_path, mode):
    src = tmp_path / "sample.webm"
    ff("-f","lavfi","-i","testsrc2=size=256x144:rate=24:duration=2",
       "-f","lavfi","-i","sine=frequency=700:sample_rate=48000:duration=2",
       "-c:v","libvpx-vp9","-cpu-used","5","-c:a","libopus",src)
    target = tmp_path / "output.webm"
    result = export(src, target, mode=mode, target_bytes=75000, below_limit="encode")
    assert probe(target).video["codec_name"] == "vp9"
    assert result["checks"]["copied_audio_packets"]
    if mode == "quality":
        assert result["checks"]["lossless_pixels"]
    else:
        assert target.stat().st_size < 75000


def test_six_float_tracks_with_segments(tmp_path):
    src = tmp_path / "six.mkv"
    ff("-f","lavfi","-i","testsrc2=size=320x180:rate=24:duration=4",
       "-f","lavfi","-i","aevalsrc=0.5*sin(2*PI*440*t):s=48000:d=4",
       "-map","0:v",*(["-map","1:a"] * 6),"-ac","8","-c:a","pcm_f32le","-c:v","libx264","-g","24",src)
    destination = tmp_path / "six-lossless.mkv"
    report = export(src, destination, target_bytes=6000000, audio_policy="lossless",
                    resume_segments=True, parallel_chunk_seconds=1., scene_budget=True)
    assert report["checks"]["lossless_audio_tracks"] == [1,2,3,4,5,6]
    assert all(a["channels"] == 8 and a["codec_name"] == "wavpack" for a in probe(destination).audios)
    assert len(report["attempts"][0]["command"]["segments"]) >= 3


def test_interactive_wipe(tmp_path):
    from PySide6.QtWidgets import QApplication, QLabel, QPushButton, QSlider, QWidget
    from PySide6.QtCore import QTimer
    from compressor.quality_preview import show

    app = QApplication.instance() or QApplication([])
    parent = QWidget()
    clip = tmp_path / "short.mkv"
    ff("-f","lavfi","-i","testsrc2=size=256x144:rate=24:duration=2","-c:v","libx264",clip)
    plan = build_plan(probe(clip), Settings(mode="quality", quality=20, acceleration="cpu", preset="fast"))
    seen = []
    def step():
        dialog = app.activeModalWidget()
        if not dialog:
            return
        buttons = dialog.findChildren(QPushButton)
        if not seen:
            seen.append("start")
            next(b for b in buttons if "试编" in b.text()).click()
        text = " ".join(label.text() for label in dialog.findChildren(QLabel))
        if "片段第 " in text and "SSIM" in text:
            slider = next(s for s in dialog.findChildren(QSlider) if s.minimum() == 0)
            if len(seen) == 1 and slider.isEnabled():
                seen.append("choose")
                slider.setValue(0)
            elif len(seen) == 2 and "片段第 1 / " in text:
                seen.append("ok")
                dialog.reject()
    timer = QTimer()
    timer.timeout.connect(step)
    timer.start(100)
    guard = QTimer()
    guard.setSingleShot(True)
    guard.timeout.connect(lambda: app.activeModalWidget() and app.activeModalWidget().reject())
    guard.start(45000)
    try:
        show(parent, plan, None)
    finally:
        timer.stop()
        guard.stop()
        parent.close()
    assert seen == ["start", "choose", "ok"]


def test_retime_under_cap_keeps_video_and_report(tmp_path):
    src = tmp_path / "start.mkv"
    ff("-f","lavfi","-i","testsrc2=size=320x180:rate=120:duration=2",
       "-f","lavfi","-i","sine=frequency=440:sample_rate=48000:duration=2",
       "-c:a","aac","-c:v","libx264","-bf","0",src)
    destination = tmp_path / "fast.mkv"
    report = export(src, destination, target_bytes=5000000, speed_enabled=True, speed_factor="2")
    assert report["attempts"] == [] and report["retime"]["video_copy"]
    assert report["checks"]["retimed_copy_identical"]
    assert "compression_input_probe_seconds" in report["timings"]
    assert destination.is_file() and destination.stat().st_size < 5000000


def test_streamhash_formats():
    from compressor.audio_fit import _sample_hashes
    digest = "da" * 32
    header = ["#format: stream checksums", "#version: 2", "#hash: SHA256", "#stream#, size, hash"]
    table = [f"0,       98304, {digest}", f"1,       98304, {digest}, S=1,       32, {digest}"]
    classic = [f"{i},a,SHA256={digest}" for i in range(2)]
    assert _sample_hashes(classic, 2) == _sample_hashes(header + table, 2) == {0: digest, 1: digest}
    for bad in (table, header + table[:1], header + [table[0]] * 2, header + ["#hash: MD5"] + table,
                header + [table[0], table[1].replace("98304", "0")], classic + table):
        with pytest.raises(RuntimeError):
            _sample_hashes(bad, 2)
