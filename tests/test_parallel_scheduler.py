from array import array
import threading
import time

import pytest

from compressor import engine
from compressor.parallel import encode_attempt, partition
from compressor.planner import Settings, build_plan
from compressor.timeline import PacketIndex
from test_planner import media


@pytest.mark.parametrize("outcome", ["ok", "unavailable", "cancel"])
def test_parallel_probes_overlap_and_keep_device_order(monkeypatch, outcome):
    from compressor.parallel import prepare

    info = media(())
    info.packet_index.update(first_time=0., end_time=100., frames=3000,
                             keyframes=[(30 * t, float(t)) for t in range(0, 100, 5)])
    plan = build_plan(info, Settings(acceleration="parallel", workers=2))
    devices = [dict(kind=k, index=i, usable=True, encoders=["h264_" + k])
               for i, k in enumerate(("nvenc", "qsv"))]
    monkeypatch.setattr(engine, "capabilities", lambda: {"devices": devices})
    barrier = threading.Barrier(2)

    def probe(plan, encoder, pixel, device, cancel, progress, sample_frames):
        barrier.wait(timeout=4)
        if device["kind"] == "nvenc":
            if outcome == "unavailable":
                raise RuntimeError("unavailable")
            if outcome == "cancel":
                raise engine.Cancelled("cancel")
            time.sleep(.01)
        return [dict(frame=sample_frames, elapsed_seconds=device["index"] + 1)]

    monkeypatch.setattr(engine, "preflight_pipeline", probe)
    if outcome == "cancel":
        with pytest.raises(engine.Cancelled):
            prepare(plan, threading.Event(), lambda *a: None)
        return
    config = prepare(plan, threading.Event(), lambda *a: None)
    if outcome == "unavailable":
        assert not config["segments"] and config["devices"][0][0] == "h264_qsv"
    else:
        assert [d[0] for d in config["devices"]] == ["h264_nvenc", "h264_qsv"]
        assert config["speed_estimates"] == [128., 64.]
    assert all("decode_pipeline" not in d for d in devices)


def test_nvenc_prefix_never_mixes_checkpoint_or_unverified_pipelines():
    from compressor.parallel import _nvenc_prefix
    info = media(())
    info.video["codec_name"] = "hevc"
    plan = build_plan(info, Settings(acceleration="parallel", workers=2))
    nv = ("hevc_nvenc", "cuda", {"decode_pipeline": "cuda"})
    intel = ("hevc_qsv", "qsv", {"decode_pipeline": "qsv"})
    config = dict(devices=[intel, nv], segments=[dict(start=i, seek_frame=i) for i in (0, 60)])
    assert _nvenc_prefix(plan, config)
    for change in (dict(checkpoint=object()), dict(repair={"rates": {1: 2}}),
                   dict(devices=[nv, nv]), dict(devices=[nv, intel, intel]),
                   dict(devices=[nv, ("hevc_qsv", "qsv", {"decode_pipeline": "cpu"})]),
                   dict(segments=[dict(start=60, seek_frame=10)])):
        assert not _nvenc_prefix(plan, {**config, **change})
    for obj, attr, value in ((plan, "dynamic_hdr", True), (plan, "output_suffix", ".mp4"),
                             (plan.settings, "resume_segments", True), (plan.settings, "strict", False),
                             (plan.settings, "mode", "quality")):
        original = getattr(obj, attr)
        setattr(obj, attr, value)
        assert not _nvenc_prefix(plan, config)
        setattr(obj, attr, original)


def test_packet_index_orders_b_frames_and_bounds_timestamp_memory():
    index = PacketIndex(max_timestamps=3)
    for stamp, flags in [(0, 'K_'), (.12, '__'), (.04, '__'), (.08, '__')]:
        index.add({'pts_time': str(stamp), 'duration_time': '.04', 'flags': flags})
    result = index.finish()
    assert result['frames'] == 4
    assert result['timestamps'] is None
    assert result['keyframes'] == [(0, 0.)]
    assert result['end_time'] == .16
    assert result['error'] is None


def test_packet_index_rejects_missing_pts():
    index = PacketIndex()
    index.add({'pts_time': 'N/A'})
    assert index.finish()['error']


def test_qsv_vfr_avoids_dts_reorder_and_decoder_fallback_keeps_nvenc_split(monkeypatch):
    info = media(())
    info.video['codec_name'] = 'hevc'
    info.packet_index['is_vfr'] = True
    plan = build_plan(info, Settings())
    monkeypatch.setattr(engine, '_tool', lambda tool: tool)
    command = engine.build_command(plan, 'output.mkv', 'hevc_qsv', 'qsv',
                                   {'kind': 'qsv', 'index': 0, 'decode_pipeline': 'qsv'}, 100000)
    assert command[command.index('-bf:0') + 1] == '0'
    device = {'kind': 'nvenc', 'index': 0, 'decode_pipeline': 'cuda'}
    calls = []
    def preflight(command, duration, progress, cancel, percent, cwd, label, telemetry):
        calls.append(command)
        if '-hwaccel' in command:
            raise RuntimeError('NVDEC decoder failed')
        telemetry({'frame': 8, 'elapsed_seconds': .1})
    monkeypatch.setattr(engine, '_run_encode', preflight)
    engine.preflight_pipeline(plan, 'hevc_nvenc', 'yuv420p', device, threading.Event(), lambda *a: None)
    assert device['decode_pipeline'] == 'cpu'
    assert device.get('nvenc_split', plan.settings.nvenc_split) == 'forced'
    assert calls[-1][calls[-1].index('-split_encode_mode:0') + 1] == 'forced'
    assert 'split_reason' not in device


def test_long_video_partition_uses_keyframes_and_covers_every_packet():
    keys = [(n * 60, float(n)) for n in range(0, 12600, 2)]
    index = {'first_time': 0., 'end_time': 12600., 'frames': 756000, 'keyframes': keys, 'timestamps': None}
    segments = partition(index, 3, 60)
    assert len(segments) == 210
    assert segments[0]['start'] == 0 and segments[-1]['end'] == 756000
    assert all(a['end'] == b['start'] for a, b in zip(segments, segments[1:]))
    assert all(s['start'] == s['seek_frame'] and s['duration'] == 60 for s in segments)


@pytest.mark.parametrize('size_mode', [False, True])
def test_work_queue_starts_at_both_ends_and_fast_device_claims_more(tmp_path, monkeypatch, size_mode):
    info = media(())
    plan = build_plan(info, Settings(mode='size' if size_mode else 'quality', quality=20, acceleration='parallel', workers=2))
    segments = [{'start': i * 10, 'end': (i + 1) * 10, 'time': i * 1., 'duration': 1.,
                 'seek_frame': i * 10, 'seek_time': i * 1.} for i in range(12)]
    devices = [('h264_nvenc', 'cuda', {'kind': 'nvenc', 'index': 0, 'decode_pipeline': 'cuda'}),
               ('h264_qsv', 'qsv', {'kind': 'qsv', 'index': 0, 'decode_pipeline': 'qsv'})]
    config = {'devices': devices, 'speed_estimates': [100, 20], 'segments': segments,
              'frames': 120, 'first_time': 0.}
    starts = {}
    barrier = threading.Barrier(2)
    def encode(command, duration, progress, cancel, percent, cwd, label, metrics=None, frame_total=None):
        if frame_total:
            codec = command[command.index('-c:0') + 1]
            path = command[-1]
            if codec not in starts:
                starts[codec] = path
                barrier.wait(timeout=5)
            time.sleep(.004 if codec == 'h264_nvenc' else .08)
            engine._check_cancel(cancel)
            progress(1, '')
            metrics({'frame': frame_total, 'fps': 100 if codec == 'h264_nvenc' else 20,
                     'elapsed_seconds': .1, 'finished': True})
        from pathlib import Path
        Path(command[-1]).write_bytes(b'x' * (20_000 if size_mode else 20))
    monkeypatch.setattr(engine, '_run_encode', encode)
    monkeypatch.setattr(engine, '_tool', lambda tool: tool)
    metrics = []
    result = encode_attempt(plan, tmp_path / 'output.mkv', 100000, str(tmp_path), config,
                            threading.Event(), lambda *a: None, 0, metrics.append)
    assert starts['h264_nvenc'].endswith('segment-0-0.mkv')
    assert starts['h264_qsv'].endswith('segment-0-11.mkv')
    assert list(result['assignments'].values()).count('nvenc:0') > list(result['assignments'].values()).count('qsv:0')
    assert metrics[-1]['frame'] == 120 and metrics[-1]['finished']
    assert all(a['frame'] <= b['frame'] for a, b in zip(metrics, metrics[1:]))
    assert len(result['commands']) == 12 and result['index_reused']
    if size_mode:
        assert min(result['segment_bitrates'].values()) < 100000
    assert not list(tmp_path.glob('segment-*.mkv'))


def test_publish_is_exclusive_and_does_not_copy(tmp_path, monkeypatch):
    candidate, output = tmp_path / 'candidate.mkv', tmp_path / 'output.mkv'
    candidate.write_bytes(b'validated file')
    mode = engine.publish_verified(candidate, output)
    assert mode == 'hardlink' and output.read_bytes() == candidate.read_bytes()
    with pytest.raises(FileExistsError):
        engine.publish_verified(candidate, output)
    assert output.read_bytes() == b'validated file'


def test_local_rate_repair_only_changes_heaviest_segments():
    from compressor.parallel import small_overshoot_repair

    command = {"segment_bytes": {0: 15000, 1: 18000, 2: 19500, 3: 10500, 4: 16300, 5: 19000},
               "segment_bitrates": dict.fromkeys(range(6), 100000), "segments": [{"duration": 1}] * 6}
    change = small_overshoot_repair(command, 101000, 100000, 100000)
    assert change["previous_bitrate"] == 100000
    assert set(change["rates"]) == {2}
    assert 88000 <= change["rates"][2] < 100000
    assert small_overshoot_repair(command, 105000, 100000, 100000) is None


def test_publish_cancel_before_start_keeps_candidate_and_no_output(tmp_path):
    candidate, output = tmp_path / 'candidate.mkv', tmp_path / 'output.mkv'
    candidate.write_bytes(b'validated file')
    cancel = threading.Event()
    cancel.set()
    with pytest.raises(engine.Cancelled):
        engine.publish_verified(candidate, output, cancel)
    assert candidate.exists() and not output.exists()
