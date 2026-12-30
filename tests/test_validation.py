import copy
import json
from pathlib import Path
import subprocess
import threading

import pytest

from compressor.engine import run_job
from compressor.media import probe
from compressor.planner import Settings, build_plan
from compressor.validation import validation_mode, verify_packets
from test_planner import media


def test_auto_uses_fast_only_for_long_ordinary_compression():
    info = media(())
    info.duration = 12600
    plan = build_plan(info, Settings())
    assert validation_mode(plan) == "fast"
    plan.settings.mode = "quality"
    assert validation_mode(plan) == "full"
    plan.settings.quality = 20
    assert validation_mode(plan) == "fast"
    plan.settings.frame_rate = "30"
    assert validation_mode(plan) == "full"
    plan.info.duration = 10
    plan.settings.frame_rate = ""
    assert validation_mode(plan) == "full"


def test_packet_check_rejects_changed_timestamps_or_audio(monkeypatch):
    from compressor import engine
    info = media()
    info.path = "source.mkv"
    out = copy.deepcopy(info)
    out.path = "output.mkv"
    plan = build_plan(info, Settings(validation_mode="fast"))
    def packets(command, *args):
        changed = command[-1] == out.path
        yield "stream_index=0|pts_time=0.000|data_hash=SHA256:video"
        yield "stream_index=1|pts_time=0.000|data_hash=SHA256:audio"
        yield f"stream_index=0|pts_time={'0.140' if changed else '0.100'}|data_hash=SHA256:video"
    monkeypatch.setattr(engine, "_lines", packets)
    with pytest.raises(RuntimeError, match="时间戳改变"):
        verify_packets(plan, out, [1], {1: 1}, None, lambda *a: None)
    def audio(command, *args):
        yield "stream_index=0|pts_time=0.000|data_hash=SHA256:video"
        yield "stream_index=1|pts_time=0.000|data_hash=SHA256:" + command[-1]
    monkeypatch.setattr(engine, "_lines", audio)
    with pytest.raises(RuntimeError, match="数据发生变化"):
        verify_packets(plan, out, [1], {1: 1}, None, lambda *a: None)


def test_cached_timeline_never_hashes_primary_video(monkeypatch):
    from array import array
    from compressor import engine
    info = media()
    info.path = 'source.mkv'
    info.packet_counts[0] = 2
    info.packet_index = {'timestamps': array('d', [0., .1])}
    out = copy.deepcopy(info)
    out.path = 'output.mkv'
    calls = []
    def lines(command, *args):
        calls.append(command)
        if '-show_packets' in command:
            assert command[-1] == out.path
            assert '-show_data_hash' not in command
            yield 'stream_index=0|pts_time=0.000'
            yield 'stream_index=0|pts_time=0.100'
        else:
            assert command[command.index('-map') + 1] == '0:1'
            assert '0:0' not in command
            yield '0, 0, 0, 1024, 4096, ' + 'a' * 64 + ', S=1, 8, ' + 'b' * 64
    monkeypatch.setattr(engine, '_lines', lines)
    plan = build_plan(info, Settings(validation_mode='fast'))
    assert verify_packets(plan, out, [1], {1: 1}, None, lambda *a: None) == 2
    assert len(calls) == 3


def test_cached_timeline_still_rejects_dynamic_output_packet_metadata(monkeypatch):
    from compressor import engine
    info = media(())
    info.packet_counts[0] = 2
    info.packet_index = {"timestamps": [0., .1]}
    out = copy.deepcopy(info)
    def packets(*args):
        yield "stream_index=0|pts_time=0.000"
        yield "stream_index=0|pts_time=0.100|side_data_type=HDR Dynamic Metadata SMPTE2094-40 (HDR10+)"
    monkeypatch.setattr(engine, "_lines", packets)
    plan = build_plan(info, Settings(validation_mode="fast"))
    with pytest.raises(RuntimeError, match="动态 HDR"):
        verify_packets(plan, out, [], {}, None, lambda *args: None)


@pytest.mark.parametrize("fault", ["none", "payload", "timing", "limited"])
def test_large_track_hashes_overlap_but_still_verify_every_packet(monkeypatch, fault):
    from compressor import engine
    src = media((70 * 1024**2,), size=200 * 1024**2)
    src.packet_counts[0] = 2
    src.packet_index = {"timestamps": [0., .1]}
    out = copy.deepcopy(src)
    src.path, out.path = "original.mkv", "output.mkv"
    plan = build_plan(src, Settings(validation_mode="fast"))
    barrier = threading.Barrier(2)
    seen = []
    def mock_lines(cmd, *args):
        if "-show_packets" in cmd:
            yield "stream_index=0|pts_time=0.0"
            yield "stream_index=0|pts_time=0.1"
            return
        if fault != "limited":
            barrier.wait(timeout=4)
        else:
            assert threading.current_thread() is threading.main_thread()
        dest = out.path in cmd
        seen.append(dest)
        yield "#tb 0: 1/1000"
        for i in range(3):
            pts = 10 * i + (5 if dest and i == 1 and fault == "timing" else 0)
            digest = "b" if dest and i == 1 and fault == "payload" else "a"
            yield f"0, 0, {pts}, 10, 32, " + digest * 64
    monkeypatch.setattr(engine, "_lines", mock_lines)
    monkeypatch.setattr(engine, "_tool", lambda name: name)
    cancel = threading.Event()
    cancel.percent = 50 if fault == "limited" else 100
    if fault in ("none", "limited"):
        assert verify_packets(plan, out, [1], {1: 1}, cancel, lambda *args: None) == 2
    else:
        with pytest.raises(RuntimeError, match="数据发生变化|相对时间"):
            verify_packets(plan, out, [1], {1: 1}, cancel, lambda *args: None)
    assert sorted(seen) == [False, True]


@pytest.mark.parametrize("frames", [[.9, 1., 1.1], [.9, 1.1], [.9, 1., 1.], [1., 1.1], []])
def test_encoder_join_detects_lost_or_disordered_frames(monkeypatch, frames):
    from compressor import engine, validation
    def lines(cmd, *args):
        for t in [.9, 1.1, 1.]:
            yield f"packet|pts_time={t}"
        for t in frames:
            yield f"frame|pts_time={t}|other=0"
    monkeypatch.setattr(engine, "_lines", lines)
    monkeypatch.setattr(engine, "_tool", lambda name: name)
    if frames == [.9, 1., 1.1]:
        assert validation.verify_encoder_join(media(()), 1., None, 100)["frames_decoded"] == 3
    else:
        with pytest.raises(RuntimeError, match="交界处"):
            validation.verify_encoder_join(media(()), 1., None, 100)


def test_threaded_full_frame_scan_retains_vfr_pts_and_side_data_checks(monkeypatch):
    from compressor import engine
    def frames(cmd, *args):
        assert cmd[cmd.index("-threads") + 1] == "auto"
        assert "-show_frames" in cmd and "-read_intervals" not in cmd
        yield "best_effort_timestamp_time=-0.001|side_data_type=Mastering display metadata"
        yield "best_effort_timestamp_time=0.102"
        yield "best_effort_timestamp_time=0.200|side_data_type=DOVI RPU Data"
    monkeypatch.setattr(engine, "_lines", frames)
    timestamps = engine._timestamps("input.mkv", 0, None, 100)
    assert [next(timestamps), next(timestamps)] == [-.001, .102]
    with pytest.raises(RuntimeError, match="动态 HDR"):
        next(timestamps)


@pytest.mark.parametrize(("indices", "selection"), [
    ([2], "2"), ([1, 2], "a"), ([3, 4], "s"), ([1, 3], None), ([0, 2], None)
])
def test_full_packet_hash_selection_keeps_requested_stream_ids(monkeypatch, indices, selection):
    import hashlib
    from compressor import engine
    info = media(())
    info.streams += [{"index": i, "codec_type": kind} for i, kind in
                     ((1, "audio"), (2, "audio"), (3, "subtitle"), (4, "subtitle"))]
    def packets(cmd, *args):
        if selection is None:
            assert "-select_streams" not in cmd
        else:
            assert cmd[cmd.index("-select_streams") + 1] == selection
        for stream in info.streams:
            i = stream["index"]
            yield f"stream_index={i}|data_hash=SHA256:{i:064x}"
    monkeypatch.setattr(engine, "_lines", packets)
    actual = engine._packet_hashes(info, indices, None, 100)
    assert actual == {i: hashlib.sha256(f"SHA256:{i:064x}".encode()).hexdigest() for i in indices}


def test_empty_decode_window_is_a_failure(monkeypatch):
    from compressor import engine, validation
    def empty(command, duration, progress, cancel, percent, cwd, phase, telemetry):
        telemetry({'frame': 0, 'finished': True})
    monkeypatch.setattr(engine, '_run_encode', empty)
    monkeypatch.setattr(engine, '_tool', lambda name: name)
    info = media(())
    plan = build_plan(info, Settings(validation_mode='fast'))
    with pytest.raises(RuntimeError, match='没有解码到'):
        validation.verify_samples(plan, info, {'kind': 'cpu'}, None, lambda *a: None)


@pytest.mark.parametrize("duration, windows", [(4., 1), (8., 1), (18., 1), (19., 6), (12600., 6)])
def test_decode_windows_cover_endpoints_without_repeating_short_clips(monkeypatch, duration, windows):
    from compressor import engine, validation
    info = media(())
    info.duration = duration
    plan = build_plan(info, Settings(validation_mode='fast'))
    commands = []
    def fake_decode(cmd, seconds, progress, cancel, percent, cwd, phase, telemetry):
        commands.append(cmd)
        telemetry({'frame': 1})
    monkeypatch.setattr(engine, '_run_encode', fake_decode)
    result = validation.verify_samples(plan, info, {'kind': 'cpu'}, None, lambda *args: None)
    assert len(result) == len(commands) == windows
    assert result[0]['start_seconds'] == 0
    assert result[-1]['start_seconds'] + result[-1]['duration_seconds'] == duration
    for window, cmd in zip(result, commands):
        assert float(cmd[cmd.index('-t') + 1]) == window['duration_seconds']


@pytest.mark.parametrize("fail_window", [None, 1, 4])
def test_cuda_pairs_count_each_window_and_retry_from_failed_pair(monkeypatch, fail_window):
    from compressor import engine, validation
    from compressor.control import TaskControl

    info = media(())
    info.duration = 18. + 15.  # Six windows at 0, 6, ..., 30.
    plan = build_plan(info, Settings(validation_mode="fast"))
    device = {"kind": "nvenc", "index": 3, "decode_pipeline": "cuda"}
    control = TaskControl()
    pairs, singles = [], []
    def run(cmd, duration, progress, cancel, percent, cwd, phase, telemetry):
        assert cancel is control
        starts = [int(float(cmd[i + 1])) // 6 for i, arg in enumerate(cmd) if arg == "-ss"]
        counters = [Path(cmd[i + 1]) for i, arg in enumerate(cmd) if arg == "-stats_enc_post:v:0"]
        if counters:
            assert cmd[cmd.index("-init_hw_device") + 1] == "cuda=frameshrink_sample:3"
            assert cmd.count("frameshrink_sample") == 2 and cmd.count("-err_detect") == 2
            pairs.append(starts)
            for slot, path in zip(starts, counters):
                path.write_bytes(b"" if slot == fail_window else b"0\n1\n2\n")
        else:
            gpu = "-hwaccel" in cmd
            singles.append((starts[0], gpu))
            if starts[0] == fail_window and gpu:
                raise RuntimeError("hardware decode failed")
            telemetry({"frame": 3})
    monkeypatch.setattr(engine, "_run_encode", run)
    output = validation.verify_samples(plan, info, device, control, lambda *a: None)
    assert [w['frames_decoded'] for w in output] == [3] * 6
    assert [w['decoder'] for w in output] == ["cpu" if i == fail_window else "cuda" for i in range(6)]
    assert pairs == [[n, n + 1] for n in range(0, 6 if fail_window is None else fail_window + 1, 2)]
    assert [n for n, gpu in singles if gpu] == ([] if fail_window is None else list(range((fail_window // 2) * 2, 6)))


def test_cuda_pair_propagates_cancel_and_individual_decode_failure(monkeypatch):
    from compressor import engine, validation
    info = media(())
    info.duration = 90.
    plan = build_plan(info, Settings(validation_mode="fast"))
    device = {"kind": "nvenc", "index": 0, "decode_pipeline": "cuda"}
    calls = []
    def cancel(*args):
        calls.append(args)
        raise engine.Cancelled("cancelled")
    monkeypatch.setattr(engine, "_run_encode", cancel)
    with pytest.raises(engine.Cancelled):
        validation.verify_samples(plan, info, device, None, lambda *args: None)
    assert len(calls) == 1
    def failed(*args):
        raise RuntimeError("decode failed")
    monkeypatch.setattr(engine, "_run_encode", failed)
    with pytest.raises(RuntimeError, match="decode failed"):
        validation.verify_samples(plan, info, device, None, lambda *args: None)


def test_cuda_pair_respects_reduced_live_budget_after_first_pair(monkeypatch):
    from compressor import engine, validation
    from compressor.control import TaskControl

    info = media(())
    info.duration = 60.
    plan = build_plan(info, Settings(validation_mode="fast"))
    device = {"kind": "nvenc", "index": 0, "decode_pipeline": "cuda"}
    control = TaskControl()
    batches = []
    def run(cmd, duration, progress, cancel, percent, cwd, phase, telemetry):
        batches.append(cmd.count("-ss"))
        assert cancel is control
        for i, arg in enumerate(cmd):
            if arg == "-stats_enc_post:v:0":
                Path(cmd[i + 1]).write_bytes(b"0\n")
        control.set_percent(40)
        if telemetry:
            telemetry({"frame": 1})
    monkeypatch.setattr(engine, "_run_encode", run)
    output = validation.verify_samples(plan, info, device, control, lambda *args: None)
    assert len(output) == 6
    assert batches == [2, 1, 1, 1, 1]


@pytest.mark.integration
@pytest.mark.parametrize("encoder", ["libx264", "h264_nvenc"])
def test_real_fast_validation_keeps_vfr_audio_and_declares_sample_scope(tmp_path, encoder, require_encoder):
    if encoder.endswith("_nvenc"):
        require_encoder(encoder)
    source = tmp_path / "source.mkv"
    command = ["ffmpeg", "-hide_banner", "-v", "error", "-y", "-f", "lavfi", "-i",
               "testsrc2=size=320x180:rate=30:duration=4", "-f", "lavfi", "-i",
               "sine=frequency=400:sample_rate=48000:duration=4", "-vf", "select='not(mod(n,2))+not(mod(n,5))'",
               "-fps_mode", "vfr", "-c:v", "libx264", "-c:a", "aac", str(source)]
    generated = subprocess.run(command, capture_output=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    assert generated.returncode == 0, generated.stderr
    info = probe(source)
    metrics = []
    result = run_job(build_plan(info, Settings(mode="quality", quality=20, encoder=encoder,
                     preset="fast", validation_mode="fast")), str(tmp_path / "output.mkv"), telemetry=metrics.append)
    report = json.loads(Path(result["report_path"]).read_text(encoding="utf-8"))
    assert report["validation_mode"] == "fast"
    assert report["checks"]["decode"] is True
    assert report["checks"]["full_decode"] is False
    assert report["checks"]["lossless_pixels"] is None
    assert report["checks"]["copied_audio_packets"] is True
    assert report["frames_verified"] is None
    assert report["packets_verified"] == info.packet_counts[info.video["index"]]
    assert report["decode_samples"]
    assert any(m.get("unit") == "包" for m in metrics)
    assert metrics[-1]["phase"].startswith("校验")


@pytest.mark.integration
def test_sample_decode_failure_never_publishes_product(tmp_path, monkeypatch):
    from compressor import validation
    source = tmp_path / "source.mkv"
    created = subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
                              "testsrc2=size=160x90:rate=24:duration=1", "-c:v", "libx264", str(source)],
                             capture_output=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    assert created.returncode == 0
    def fail(*args):
        raise RuntimeError("解码抽检损坏")
    monkeypatch.setattr(validation, "verify_samples", fail)
    out = tmp_path / "failed.mkv"
    with pytest.raises(RuntimeError, match="解码抽检损坏"):
        run_job(build_plan(probe(source), Settings(mode="quality", quality=20, encoder="libx264",
                         preset="fast", validation_mode="fast")), str(out))
    assert not out.exists()
    assert not out.with_name(out.name + ".report.json").exists()


@pytest.mark.integration
@pytest.mark.parametrize("encoder", ["libx264", "h264_nvenc"])
def test_fast_packet_hash_keeps_subtitles_and_attachment(tmp_path, encoder, require_encoder):
    if encoder == "h264_nvenc":
        require_encoder(encoder)
    subtitle = tmp_path / 'captions.srt'
    subtitle.write_text('1\n00:00:00,000 --> 00:00:01,000\ncaption\n', encoding='utf-8')
    attachment = tmp_path / 'attached.bin'
    attachment.write_bytes(b'unchanged attachment\x00\xff')
    source = tmp_path / 'with-extras.mkv'
    created = subprocess.run(['ffmpeg', '-nostdin', '-v', 'error', '-y', '-f', 'lavfi', '-i',
                              'testsrc2=size=160x90:rate=24:duration=2', '-i', str(subtitle), '-map', '0:v', '-map', '1:s',
                              '-c:v', 'libx264', '-c:s', 'copy', '-attach', str(attachment),
                              '-metadata:s:t', 'mimetype=application/octet-stream', str(source)],
                             capture_output=True, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    assert created.returncode == 0, created.stderr
    result = run_job(build_plan(probe(source), Settings(mode='quality', quality=20, encoder=encoder,
                         preset='fast', validation_mode='fast')), str(tmp_path / 'extras-out.mkv'))
    assert result['checks']['copied_audio_packets'] and result['checks']['properties']
