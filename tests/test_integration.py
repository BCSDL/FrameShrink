"""Small real FFmpeg fixtures verify behavior rather than command strings."""
import copy
import json
from pathlib import Path
import shutil
import subprocess
import threading

import pytest

from compressor.engine import run_job
from compressor.hardware import device_options
from compressor.media import probe
from compressor.planner import Settings, build_plan
from compressor.control import TaskControl

pytestmark = pytest.mark.integration
FLAGS = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def ffmpeg(args):
    result = subprocess.run(["ffmpeg", "-hide_banner", "-v", "error", "-y", *args],
                            capture_output=True, encoding="utf-8", errors="replace", creationflags=FLAGS)
    assert result.returncode == 0, result.stderr


@pytest.fixture(scope="module")
def fixture_dir(tmp_path_factory):
    return tmp_path_factory.mktemp("real-media")


@pytest.fixture(scope="module")
def basic(fixture_dir):
    output = fixture_dir / "source.mkv"
    ffmpeg(["-f", "lavfi", "-i", "testsrc2=size=160x90:rate=24:duration=1",
            "-f", "lavfi", "-i", "sine=frequency=400:sample_rate=48000:duration=1",
            "-c:v", "libx264", "-preset", "fast", "-crf", "12",
            "-c:a", "aac", "-b:a", "64k", "-color_range", "tv", "-colorspace", "bt709",
            "-color_primaries", "bt709", "-color_trc", "bt709", str(output)])
    return probe(output)


@pytest.mark.parametrize("encoder", ["libx264", "h264_nvenc"])
def test_actual_size_cap_and_audio_packets(basic, fixture_dir, encoder, require_encoder):
    if encoder.endswith("_nvenc"):
        require_encoder(encoder)
    plan = build_plan(basic, Settings(encoder=encoder, below_limit="encode", target_bytes=50000, preset="fast", audio_policy="copy"))
    result = run_job(plan, str(fixture_dir / f"size-{encoder}.mkv"))
    assert result["size"] < 50000
    report = json.loads(Path(result["report_path"]).read_text(encoding="utf-8"))
    assert report["frames_verified"] == 24
    timing = report["timings"]
    stages = timing["stage_wall_seconds"]
    assert sum(stages.values()) == pytest.approx(timing["job_to_publication_seconds"])
    assert timing["source_probe_seconds"] > 0
    assert stages["encode_and_mux"] > 0 and stages["frame_timestamps"] > 0
    assert report["checks"]["copied_audio_packets"]
    assert report["checks"]["properties"]
    assert basic.path == plan.info.path
    if encoder.endswith("_nvenc"):
        assert report["decode_pipeline"] == "cuda"


def test_actual_lossless_pixels(basic, fixture_dir):
    plan = build_plan(basic, Settings(encoder="libx264", mode="quality", preset="fast"))
    result = run_job(plan, str(fixture_dir / "lossless.mkv"))
    report = json.loads(Path(result["report_path"]).read_text(encoding="utf-8"))
    assert report["checks"]["lossless_pixels"] is True


def test_gpu_lossless_decode_encode_preserves_pixels(basic, fixture_dir, require_encoder):
    require_encoder("h264_nvenc")
    result = run_job(build_plan(basic, Settings(encoder="h264_nvenc", mode="quality", preset="best")),
                     str(fixture_dir / "gpu-pipeline-lossless.mkv"))
    report = json.loads(Path(result["report_path"]).read_text(encoding="utf-8"))
    assert report["decode_pipeline"] == "cuda"
    assert report["checks"]["lossless_pixels"] is True


def test_hardware_decode_failure_retains_gpu_encoder(basic, fixture_dir, monkeypatch, require_encoder):
    require_encoder("h264_nvenc")
    from compressor import engine
    original = engine._run_encode
    def fail_decoder(command, *args, **kwargs):
        if "-hwaccel" in command:
            raise RuntimeError("测试：当前 GPU 解码不支持源规格")
        return original(command, *args, **kwargs)
    monkeypatch.setattr(engine, "_run_encode", fail_decoder)
    result = run_job(build_plan(basic, Settings(encoder="h264_nvenc", mode="quality", quality=20, preset="fast")),
                     str(fixture_dir / "decode-fallback.mkv"))
    report = json.loads(Path(result["report_path"]).read_text(encoding="utf-8"))
    assert report["encoder"] == "h264_nvenc"
    assert report["decode_pipeline"] == "cpu"
    assert any("回退 CPU 解码" in n for n in report["notes"])


def test_gpu_only_parallel_excludes_cpu_and_hardware_decodes(basic, fixture_dir, available_devices):
    kinds = {"nvenc": "cuda", "qsv": "qsv", "videotoolbox": "videotoolbox_vld"}
    pair = [d for d in available_devices if d["kind"] in kinds and f"h264_{d['kind']}" in d["encoders"]][:2]
    if len(pair) < 2:
        pytest.skip("Two H.264 GPUs with supported hardware decode pipelines required")
    plan = build_plan(basic, Settings(mode="quality", quality=20, acceleration="parallel", workers=2, preset="fast"))
    plan.settings.selected_devices = [f"{d['kind']}:{d['index']}" for d in pair]
    result = run_job(plan, str(fixture_dir / "gpu-only-parallel.mkv"))
    report = json.loads(Path(result["report_path"]).read_text(encoding="utf-8"))
    assert {(d["kind"], d["index"], d["decode_pipeline"]) for d in report["parallel_devices"]} == {
        (d["kind"], d["index"], kinds[d["kind"]]) for d in pair}
    assert report["frames_verified"] == 24
    assert len(report["parallel_speed_estimates"]) == 2


def test_gpu_only_parallel_keeps_variable_frame_timestamps(fixture_dir, parallel_devices):
    devices = parallel_devices("h264", gpu_only=True)
    source = fixture_dir / "vfr-gpu-source.mkv"
    ffmpeg(["-f", "lavfi", "-i", "testsrc2=size=160x90:rate=30:duration=1",
            "-vf", "select='not(mod(n,2))+not(mod(n,5))'", "-fps_mode", "vfr", "-c:v", "libx264",
            "-crf", "12", "-preset", "fast", str(source)])
    info = probe(source)
    result = run_job(build_plan(info, Settings(mode="quality", quality=20, acceleration="parallel", workers=2,
                                               selected_devices=devices, preset="fast")),
                     str(fixture_dir / "vfr-gpu-output.mkv"))
    report = json.loads(Path(result["report_path"]).read_text(encoding="utf-8"))
    assert report["frames_verified"] == info.packet_counts[info.video["index"]]
    assert report["checks"]["timestamps"] is True
    assert {f"{d['kind']}:{d['index']}" for d in report["parallel_devices"]} == set(devices)


def test_gpu_only_parallel_with_one_gpu_runs_one_complete_job(basic, fixture_dir, available_devices, monkeypatch):
    gpu = next((d for d in available_devices if d["kind"] != "cpu" and f"h264_{d['kind']}" in d["encoders"]), None)
    if gpu is None:
        pytest.skip("One usable H.264 hardware encoder required")
    inventory = [d for d in available_devices if d["kind"] == "cpu"] + [gpu]
    monkeypatch.setattr("compressor.engine.capabilities", lambda: {"devices": inventory})
    plan = build_plan(basic, Settings(mode="quality", quality=20, acceleration="parallel", workers=2, preset="fast"))
    result = run_job(plan, str(fixture_dir / "single-gpu-parallel.mkv"))
    report = json.loads(Path(result["report_path"]).read_text(encoding="utf-8"))
    assert report["encoder"] == f"h264_{gpu['kind']}"
    assert [(d["kind"], d["index"]) for d in report["parallel_devices"]] == [(gpu["kind"], gpu["index"])]
    assert isinstance(report["attempts"][0]["command"], list)
    assert report["checks"]["timestamps"] and report["frames_verified"] == 24


def test_full_range_gpu_lossless_pipeline_preserves_decoded_pixels(fixture_dir, require_encoder):
    require_encoder("hevc_nvenc")
    source = fixture_dir / "full-range-source.mkv"
    ffmpeg(["-f", "lavfi", "-i", "testsrc2=size=256x160:rate=24:duration=1", "-c:v", "libx265", "-preset", "ultrafast",
            "-pix_fmt", "yuv420p10le", "-color_range", "pc", "-x265-params", "range=full:log-level=error", str(source)])
    info = probe(source)
    result = run_job(build_plan(info, Settings(mode="quality", encoder="hevc_nvenc", preset="best")),
                     str(fixture_dir / "full-range-gpu.mkv"))
    report = json.loads(Path(result["report_path"]).read_text(encoding="utf-8"))
    assert report["decode_pipeline"] == "cuda"
    assert report["checks"]["lossless_pixels"] is True


def test_gpu_parallel_seeks_keyframes_without_losing_frames(fixture_dir, parallel_devices):
    devices = parallel_devices("h264")
    source = fixture_dir / "parallel-keyframes-source.mkv"
    ffmpeg(["-f", "lavfi", "-i", "testsrc2=size=256x160:rate=24:duration=2",
            "-c:v", "libx264", "-g", "6", "-keyint_min", "6", "-sc_threshold", "0", str(source)])
    result = run_job(build_plan(probe(source), Settings(mode="quality", quality=20,
                     acceleration="parallel", workers=2, selected_devices=devices, preset="fast")),
                     str(fixture_dir / "parallel-keyframes-output.mkv"))
    report = json.loads(Path(result["report_path"]).read_text(encoding="utf-8"))
    assert report["frames_verified"] == 48
    assert report["checks"]["timestamps"] is True
    commands = report["attempts"][0]["command"]["commands"]
    assert any("-ss" in c for c in commands)


@pytest.mark.parametrize("encoder", ["hevc_nvenc", "hevc_qsv", "libx265"])
def test_hdr_container_and_bitstream_remain_distinct_with_audio_and_seeking(fixture_dir, encoder, require_encoder, monkeypatch):
    if encoder != "libx265":
        require_encoder(encoder)
    from compressor import engine
    from compressor.engine import _hdr_params
    from compressor.matroska import preserve_container_hdr
    params = "log-level=error:colorprim=bt2020:transfer=smpte2084:colormatrix=bt2020nc:master-display=G(13250,34500)B(7500,3000)R(34000,16000)WP(15635,16450)L(5000000,0):max-cll=500,500:keyint=12:min-keyint=12:scenecut=0"
    common = ["-f", "lavfi", "-i", "testsrc2=size=256x160:rate=24:duration=2", "-c:v", "libx265",
              "-preset", "ultrafast", "-pix_fmt", "yuv420p10le", "-color_range", "pc",
              "-colorspace", "bt2020nc", "-color_primaries", "bt2020", "-color_trc", "smpte2084"]
    original = fixture_dir / f"hdr-distinct-{encoder}.mkv"
    alternative = fixture_dir / f"hdr-other-{encoder}.mkv"
    ffmpeg(common + ["-x265-params", params, "-bsf:v", "hevc_metadata=chroma_sample_loc_type=2", str(original)])
    different = params.replace("R(34000,16000)", "R(30000,15000)").replace("max-cll=500,500", "max-cll=750,600")
    ffmpeg(common + ["-x265-params", different, str(alternative)])
    # A decoded frame supplies the muxer with static HDR side data, while
    # x265 explicitly writes the same values into its own bitstream.
    for path in (original, alternative):
        remuxed = path.with_name(path.stem + "-remux.mkv")
        values = params if path == original else different
        ffmpeg(["-i", str(path), "-map", "0", "-c:v", "libx265", "-preset", "ultrafast",
                "-x265-params", values, "-bsf:v", "hevc_metadata=chroma_sample_loc_type=2", str(remuxed)])
        remuxed.replace(path)
    assert preserve_container_hdr(alternative, original)
    attachment = fixture_dir / "hdr-note.txt"
    attachment.write_bytes(b"HDR attached data\x00\xff")
    source = fixture_dir / f"hdr-tracks-{encoder}.mkv"
    ffmpeg(["-i", str(original), "-f", "lavfi", "-i", "sine=frequency=400:sample_rate=48000:duration=2",
            "-map", "0:v", "-map", "1:a", "-c:v", "copy", "-c:a", "aac", "-attach", str(attachment),
            "-metadata:s:t:0", "mimetype=text/plain", "-metadata:s:t:0", "filename=hdr-note.txt", str(source)])
    # Remuxers can normalize the container; deliberately restore that separate scope.
    preserve_container_hdr(alternative, source)
    info = probe(source)
    assert len([v for v in _hdr_params(info) if v.startswith("master-display")]) == 2
    # Input GOPs do not survive re-encoding. Give this short output a real
    # nonzero random-access point so a seek to its Cues cannot start at zero.
    build = engine.build_command

    def build_seek_fixture(*args, **kwargs):
        cmd = build(*args, **kwargs)
        keyframe = ["-force_key_frames:v:0", "1"]
        if encoder == "hevc_nvenc":
            keyframe += ["-forced-idr:v:0", "1"]
        elif encoder == "hevc_qsv":
            keyframe += ["-forced_idr:v:0", "1"]
        cmd[-1:-1] = keyframe
        return cmd

    monkeypatch.setattr(engine, "build_command", build_seek_fixture)
    result = run_job(build_plan(info, Settings(mode="quality", quality=20, encoder=encoder, preset="fast")),
                     str(fixture_dir / f"hdr-distinct-output-{encoder}.mkv"))
    actual = probe(result["path"])
    assert set(_hdr_params(actual)) == set(_hdr_params(info))
    assert actual.video["chroma_location"] == "topleft"
    report = json.loads(Path(result["report_path"]).read_text(encoding="utf-8"))
    assert report["checks"]["copied_audio_packets"] is True
    assert report["decode_pipeline"] == {"hevc_nvenc": "cuda", "hevc_qsv": "qsv", "libx265": "cpu"}[encoder]
    # Exercise rewritten Cues/SeekHead, not just sequential playback.
    seek = subprocess.run(["ffprobe", "-v", "error", "-read_intervals", "1.1%+0.3", "-select_streams", "v:0",
                           "-show_frames", "-show_entries", "frame=pts_time,key_frame:frame_side_data",
                           "-of", "json", result["path"]],
                          capture_output=True, text=True, creationflags=FLAGS)
    assert seek.returncode == 0, seek.stderr
    frames = json.loads(seek.stdout)["frames"]
    assert frames and frames[0]["key_frame"] == 1
    assert float(frames[0]["pts_time"]) == pytest.approx(1, abs=1 / 24)
    hdr = {item["side_data_type"]: item for item in frames[0].get("side_data_list", [])}
    assert hdr["Content light level metadata"]["max_content"] == 500
    assert hdr["Content light level metadata"]["max_average"] == 500
    assert hdr["Mastering display metadata"]["red_x"] == "34000/50000"


def test_first_below_does_not_reencode_to_fill_space(basic, fixture_dir, monkeypatch):
    from compressor import engine
    real_probe = engine.probe
    def final_header_probe(*args, **kwargs):
        assert kwargs['exact'] is False, "An accepted candidate does not need another size-fitting scan"
        return real_probe(*args, **kwargs)
    monkeypatch.setattr(engine, 'probe', final_header_probe)
    plan = build_plan(basic, Settings(encoder="libx264", below_limit="encode", target_bytes=50000, preset="fast", audio_policy="copy"))
    plan.video_bitrate = 15000
    result = run_job(plan, str(fixture_dir / "first-below.mkv"), cancel=TaskControl())
    report = json.loads(Path(result["report_path"]).read_text(encoding="utf-8"))
    assert len(report["attempts"]) == 1
    assert report["fill_ratio"] < .9
    assert all(report["checks"][key] for key in ("decode", "properties", "timestamps", "copied_audio_packets"))


def test_early_finish_interrupts_next_pass_and_validates_prior_candidate(basic, fixture_dir):
    plan = build_plan(basic, Settings(encoder="libx264", below_limit="encode", target_bytes=50000, preset="fast", audio_policy="copy", fit_strategy="close"))
    plan.video_bitrate = 15000
    control = TaskControl()
    phases = []
    def metrics(data):
        phases.append(data["phase"])
        if "第 2 次" in data["phase"]:
            assert control.candidate
            control.finish.set()
    result = run_job(plan, str(fixture_dir / "finish-candidate.mkv"), cancel=control, telemetry=metrics)
    report = json.loads(Path(result["report_path"]).read_text(encoding="utf-8"))
    assert any("第 2 次" in p for p in phases)
    assert len(report["attempts"]) == 1
    assert result["size"] < 50000
    assert report["frames_verified"] == 24
    assert report["checks"]["decode"]
    assert not list(fixture_dir.glob(".frameshrink-*"))


def test_low_disk_space_is_reported_before_full_encode(basic, fixture_dir, monkeypatch):
    import shutil
    real_usage = shutil.disk_usage(fixture_dir)
    monkeypatch.setattr("compressor.engine.shutil.disk_usage", lambda p: real_usage._replace(free=1024))
    output = fixture_dir / "low-space.mkv"
    with pytest.raises(RuntimeError, match="空间不足"):
        run_job(build_plan(basic, Settings(encoder="libx264", below_limit="encode", target_bytes=50000, preset="fast")), str(output))
    assert not output.exists()


def test_10bit_hevc_nvenc(fixture_dir, require_encoder):
    require_encoder("hevc_nvenc")
    source = fixture_dir / "source-10bit.mkv"
    ffmpeg(["-f", "lavfi", "-i", "testsrc2=size=160x96:rate=24:duration=1",
            "-c:v", "libx265", "-preset", "ultrafast", "-pix_fmt", "yuv420p10le",
            "-x265-params", "log-level=error:colorprim=bt2020:transfer=smpte2084:colormatrix=bt2020nc", "-color_range", "tv", "-colorspace", "bt2020nc",
            "-color_primaries", "bt2020", "-color_trc", "smpte2084", str(source)])
    info = probe(source)
    assert info.video.get("color_transfer") == "smpte2084", "HDR fixture must contain the intended source tag"
    result = run_job(build_plan(info, Settings(encoder="hevc_nvenc", below_limit="encode", target_bytes=50000, preset="fast")),
                     str(fixture_dir / "10bit-nvenc.mkv"))
    actual = probe(result["path"], exact=False)
    assert actual.video["pix_fmt"] == "yuv420p10le"
    assert actual.video["color_transfer"] == "smpte2084"


@pytest.mark.parametrize("encoder,mode,quality,container,acceleration", [
    ("libx265", "quality", 0, "source", "auto"),
    ("hevc_nvenc", "size", 0, "source", "auto"),
    ("hevc_nvenc", "quality", 0, "source", "auto"),
    ("hevc_nvenc", "quality", 20, "mp4", "auto"),
    ("hevc_qsv", "quality", 20, "source", "auto"),
    ("hevc_qsv", "quality", 20, "mp4", "auto"),
    ("auto", "quality", 20, "source", "auto"),
    ("auto", "quality", 0, "source", "parallel"),
    ("auto", "quality", 20, "source", "parallel"),
])
def test_static_hdr10_transfer(fixture_dir, encoder, mode, quality, container, acceleration, require_encoder, parallel_devices, available_devices):
    devices = []
    if encoder.endswith(("_nvenc", "_qsv")):
        require_encoder(encoder)
    if acceleration == "parallel":
        if quality == 0:
            nv = require_encoder("hevc_nvenc")
            devices = ["cpu:0", f"nvenc:{nv['index']}"]
        else:
            devices = parallel_devices("hevc", gpu_only=True)
    source = fixture_dir / "hdr10.mkv"
    params = "log-level=error:colorprim=bt2020:transfer=smpte2084:colormatrix=bt2020nc:master-display=G(13250,34500)B(7500,3000)R(34000,16000)WP(15635,16450)L(10000000,50):max-cll=1000,400"
    ffmpeg(["-f", "lavfi", "-i", "testsrc2=size=160x96:rate=24:duration=1", "-c:v", "libx265",
            "-preset", "ultrafast", "-pix_fmt", "yuv420p10le", "-x265-params", params,
            "-color_range", "tv", "-colorspace", "bt2020nc", "-color_primaries", "bt2020",
            "-color_trc", "smpte2084", str(source)])
    if container == "mp4":
        # Start with MP4's native primary-video disposition; a conversion from
        # MKV's non-default primary track is a separate strict-policy case.
        mp4_source = fixture_dir / "hdr10-source.mp4"
        ffmpeg(["-i", str(source), "-map", "0", "-c", "copy", str(mp4_source)])
        source = mp4_source
    info = probe(source)
    assert any("Mastering" in s.get("side_data_type", "") for s in info.side_data)
    plan = build_plan(info, Settings(encoder=encoder, mode=mode, quality=quality,
                                  output_container=container, below_limit="encode", target_bytes=50000, preset="fast",
                                  acceleration=acceleration, workers=2, selected_devices=devices))
    assert not plan.errors, plan.errors
    result = run_job(plan, str(fixture_dir / f"hdr10-out-{encoder}-{mode}-{quality}-{acceleration}{plan.output_suffix}"))
    actual = probe(result["path"], exact=False)
    from compressor.engine import _hdr_params
    assert set(_hdr_params(actual)) == set(_hdr_params(info))
    assert actual.video["pix_fmt"] == info.video["pix_fmt"]
    assert actual.video["color_transfer"] == "smpte2084"
    report = json.loads(Path(result["report_path"]).read_text(encoding="utf-8"))
    assert report["checks"]["properties"] is True
    if acceleration == "parallel":
        assert set(report["attempts"][0]["command"]["assignments"].values()) == set(devices)
    elif encoder == "auto":
        # This small HEVC source fits the tested NVIDIA hardware; auto should
        # use the first compatible hardware backend when present.
        candidates = [d for d in available_devices if d["kind"] != "cpu" and f"hevc_{d['kind']}" in d["encoders"]]
        if candidates and candidates[0]["kind"] == "nvenc":
            assert report["encoder"] == "hevc_nvenc"
        else:
            assert report["encoder"] == ("libx265" if report["device"]["kind"] == "cpu" else "hevc_" + report["device"]["kind"])
    else:
        assert report["encoder"] == encoder
    if mode == "size":
        assert result["size"] < 50000
    if quality == 0 and mode == "quality":
        assert report["checks"]["lossless_pixels"] is True


def test_six_audio_tracks_auto_emergency(fixture_dir):
    source = fixture_dir / "six-audio.mkv"
    args = ["-f", "lavfi", "-i", "testsrc2=size=160x90:rate=24:duration=1",
            "-f", "lavfi", "-i", "sine=frequency=400:sample_rate=48000:duration=1", "-map", "0:v"]
    for _ in range(6):
        args += ["-map", "1:a"]
    ffmpeg(args + ["-c:v", "libx264", "-preset", "fast", "-c:a", "pcm_f32le", str(source)])
    info = probe(source)
    plan = build_plan(info, Settings(encoder="libx264", target_bytes=100000, preset="fast", audio_policy="auto"))
    assert not plan.errors, plan.errors
    assert sum(a["codec"] == "drop" for a in plan.audio_actions) == 5
    result = run_job(plan, str(fixture_dir / "six-out.mkv"))
    assert result["size"] < 100000
    assert len(probe(result["path"], exact=False).audios) == 1


def test_actual_proportional_audio_share(fixture_dir):
    source = fixture_dir / "proportional.mkv"
    ffmpeg(["-f", "lavfi", "-i", "testsrc2=size=160x90:rate=24:duration=1", "-f", "lavfi", "-i",
            "sine=frequency=440:sample_rate=48000:duration=1", "-c:v", "libx264", "-crf", "12",
            "-c:a", "pcm_f32le", str(source)])
    info = probe(source)
    plan = build_plan(info, Settings(encoder="libx264", target_bytes=90000, audio_policy="proportional", preset="fast"))
    assert not plan.errors, plan.errors
    result = run_job(plan, str(fixture_dir / "proportional-out.mkv"))
    actual = probe(result["path"])
    before = sum(info.packet_sizes[s["index"]] for s in info.audios) / info.size
    after = sum(actual.packet_sizes[s["index"]] for s in actual.audios) / actual.size
    assert after <= before


def test_advanced_explicit_scale(basic, fixture_dir):
    plan = build_plan(basic, Settings(mode="quality", encoder="libx264", width=128, height=72, preset="fast"))
    result = run_job(plan, str(fixture_dir / "scaled.mkv"))
    assert (probe(result["path"], exact=False).video["width"], probe(result["path"], exact=False).video["height"]) == (128, 72)


def test_cancel_during_encoding_cleanup(basic, fixture_dir):
    event = threading.Event()
    def progress(value, message):
        if value < .9 and "libx264" in message and "准备" not in message:
            event.set()
    output = fixture_dir / "cancelled.mkv"
    with pytest.raises(RuntimeError):
        run_job(build_plan(basic, Settings(encoder="libx264", below_limit="encode", target_bytes=50000, preset="fast")), str(output), progress, event)
    assert not output.exists()
    assert not list(fixture_dir.glob(".frameshrink-*"))
    from compressor.journal import log_directory
    assert any("[取消]" in path.read_text(encoding="utf-8") for path in log_directory().glob("FrameShrink-*.log"))


def test_single_video_cpu_gpu_mixed_lossless(basic, fixture_dir, require_encoder):
    nv = require_encoder("h264_nvenc")
    events = []
    plan = build_plan(basic, Settings(mode="quality", acceleration="parallel", workers=2, preset="fast",
                                     selected_devices=["cpu:0", f"nvenc:{nv['index']}"]))
    result = run_job(plan, str(fixture_dir / "mixed-lossless.mkv"), telemetry=events.append)
    report = json.loads(Path(result["report_path"]).read_text(encoding="utf-8"))
    assert len(report["parallel_devices"]) == 2
    assert report["checks"]["lossless_pixels"] is True
    assert report["frames_verified"] == 24
    assert max(event["frame"] for event in events) == 24
    assert events[-1]["finished"] is True


def test_real_encoder_reports_frames_and_eta_after_warmup():
    from compressor.engine import _run_encode
    command = ["ffmpeg", "-hide_banner", "-nostdin", "-v", "error", "-progress", "pipe:1", "-nostats",
               "-copyts", "-start_at_zero", "-re", "-f", "lavfi", "-i", "testsrc2=size=160x90:rate=24:duration=4",
               "-c:v", "libx264", "-preset", "ultrafast", "-enc_time_base", "demux", "-f", "null", "-"]
    events = []
    _run_encode(command, 4, lambda *args: None, threading.Event(), 100, None, "第一轮编码", events.append, 96)
    assert events[-1]["frame"] == 96
    assert events[-1]["finished"] is True
    assert any(e["eta_seconds"] is not None and e["eta_seconds"] > 0 and not e["finished"] for e in events)
    assert all(e["fps"] >= 0 for e in events)


def test_default_mp4_keeps_chapters_subtitles_and_metadata(fixture_dir):
    source = fixture_dir / "rich-source.mp4"
    subtitle = fixture_dir / "subtitle.srt"
    subtitle.write_text("1\n00:00:00,100 --> 00:00:00,900\nFrameShrink test\n", encoding="utf-8")
    meta = fixture_dir / "chapters.ffmeta"
    meta.write_text(";FFMETADATA1\ntitle=Fixture title\ncomment=preserve test\n[CHAPTER]\nTIMEBASE=1/1000\nSTART=0\nEND=1000\ntitle=Chapter One\n", encoding="utf-8")
    ffmpeg(["-f", "lavfi", "-i", "testsrc2=size=160x90:rate=24:duration=1",
            "-f", "lavfi", "-i", "sine=frequency=400:sample_rate=48000:duration=1",
            "-i", str(subtitle), "-i", str(meta), "-map", "0:v", "-map", "1:a", "-map", "2:s",
            "-map_metadata", "3", "-map_chapters", "3", "-c:v", "libx264", "-preset", "fast",
            "-c:a", "aac", "-c:s", "mov_text", "-metadata:s:a:0", "language=eng", str(source)])
    info = probe(source)
    result = run_job(build_plan(info, Settings(mode="quality", encoder="libx264", preset="fast")),
                     str(fixture_dir / "rich-out.mp4"))
    actual = probe(result["path"], exact=False)
    assert actual.suffix == ".mp4"
    assert actual.raw["format"]["tags"]["title"] == "Fixture title"
    assert len(actual.raw["chapters"]) == 1
    assert any(s["codec_type"] == "subtitle" for s in actual.streams)
    assert actual.audios[0]["tags"]["language"] == "eng"


def test_variable_frame_rate_time_axis(fixture_dir):
    source = fixture_dir / "vfr.mkv"
    ffmpeg(["-f", "lavfi", "-i", "testsrc2=size=160x90:rate=30:duration=1",
            "-vf", "select='not(mod(n,2))+not(mod(n,5))'", "-fps_mode", "vfr", "-c:v", "libx264",
            "-crf", "12", "-preset", "fast", str(source)])
    info = probe(source)
    result = run_job(build_plan(info, Settings(mode="quality", encoder="libx264", preset="fast")),
                     str(fixture_dir / "vfr-out.mkv"))
    report = json.loads(Path(result["report_path"]).read_text(encoding="utf-8"))
    assert report["frames_verified"] == info.packet_counts[info.video["index"]]
    assert report["checks"]["lossless_pixels"] is True


def test_intel_quick_sync_path(basic, fixture_dir, require_encoder):
    device = require_encoder("h264_qsv")
    result = run_job(build_plan(basic, Settings(below_limit="encode", target_bytes=50000, preset="fast", audio_policy="copy")),
                     str(fixture_dir / "qsv-out.mkv"),
                     device=device)
    assert result["size"] < 50000


def test_av1_hardware_preserves_source_codec(fixture_dir, require_encoder):
    device = require_encoder("av1_nvenc")
    source = fixture_dir / "av1-source.mkv"
    ffmpeg(["-f", "lavfi", "-i", "testsrc2=size=160x96:rate=24:duration=1", "-c:v", "av1_nvenc",
            "-b:v", "200k", "-preset", "p4", *device_options(device)["encoder_args"], str(source)])
    info = probe(source)
    result = run_job(build_plan(info, Settings(encoder="av1_nvenc", below_limit="encode", target_bytes=50000, preset="best")),
                     str(fixture_dir / "av1-out.mkv"))
    assert probe(result["path"], exact=False).video["codec_name"] == "av1"


def test_output_race_never_deletes_an_existing_user_file(basic, fixture_dir):
    output = fixture_dir / "race-output.mkv"
    marker = b"another application created this file"
    def progress(value, message):
        if value == .98:
            output.write_bytes(marker)
    with pytest.raises(FileExistsError):
        run_job(build_plan(basic, Settings(mode="quality", encoder="libx264", preset="fast")), str(output), progress)
    assert output.read_bytes() == marker


def test_default_keeps_attachment_binary(basic, fixture_dir):
    payload = fixture_dir / "note.txt"
    payload.write_bytes(b"original attachment\n\x00binary marker\xff")
    source = fixture_dir / "attached-source.mkv"
    ffmpeg(["-i", basic.path, "-map", "0", "-c", "copy", "-attach", str(payload),
            "-metadata:s:t:0", "mimetype=text/plain", "-metadata:s:t:0", "filename=note.txt", str(source)])
    info = probe(source)
    result = run_job(build_plan(info, Settings(mode="quality", encoder="libx264", preset="fast")),
                     str(fixture_dir / "attached-out.mkv"))
    actual = probe(result["path"], exact=False)
    attachment = next(s for s in actual.streams if s["codec_type"] == "attachment")
    assert attachment["extradata_size"] == payload.stat().st_size
    assert attachment["tags"]["filename"] == "note.txt"


def test_source_change_after_analysis_is_rejected(basic, fixture_dir):
    import os
    source = fixture_dir / "changed-source.mkv"
    shutil.copyfile(basic.path, source)
    info = probe(source)
    stat = source.stat()
    os.utime(source, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000_000))
    output = fixture_dir / "changed-output.mkv"
    with pytest.raises(RuntimeError, match="分析后"):
        run_job(build_plan(info, Settings(mode="quality", encoder="libx264")), str(output))
    assert not output.exists()
