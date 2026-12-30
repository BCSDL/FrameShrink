import copy
from pathlib import Path
import threading
from unittest.mock import patch

import pytest

from compressor.engine import Cancelled, _hdr_params, build_command, choose_encoder, run_job, verify_properties
from compressor.planner import Settings, build_plan
from test_planner import media


@pytest.mark.parametrize("frames,expected", [(0, 32), (1, 0), (24, 23), (32, 31), (33, 32), (18000, 32)])
def test_short_hevc_hdr_lookahead_only_limits_known_short_mp4(frames, expected):
    from compressor.engine import _video_options
    info = media(())
    info.video["codec_name"] = "hevc"
    info.packet_counts[0] = frames
    info.raw["video_frame_side_data"] = [
        {"side_data_type": "Content light level metadata", "max_content": 1000, "max_average": 400}]
    plan = build_plan(info, Settings(output_container="mp4"))
    def lookahead():
        args = _video_options(plan, "hevc_nvenc", "p010le", 100000, 0)
        assert args[args.index("-preset:0") + 1] == "p7"
        return int(args[args.index("-rc-lookahead:0") + 1])
    assert lookahead() == expected
    plan.output_suffix = ".mkv"
    assert lookahead() == 32
    plan.output_suffix = ".mp4"
    info.raw["video_frame_side_data"] = []
    assert lookahead() == 32


def test_existing_output_is_never_overwritten(tmp_path):
    source = tmp_path / "source.mkv"
    source.write_bytes(b"source data")
    info = media()
    info.path = str(source)
    output = tmp_path / "existing.mkv"
    output.write_bytes(b"user file")
    with pytest.raises(ValueError):
        run_job(build_plan(info, Settings()), str(output))
    assert output.read_bytes() == b"user file"


def test_source_never_replaced(tmp_path):
    source = tmp_path / "source.mkv"
    source.write_bytes(b"user source")
    info = media()
    info.path = str(source)
    with pytest.raises(ValueError):
        run_job(build_plan(info, Settings()), str(source))
    assert source.read_bytes() == b"user source"


def test_cancel_before_start_does_not_create_output(tmp_path):
    info = media()
    event = threading.Event()
    event.set()
    with pytest.raises(Cancelled):
        run_job(build_plan(info, Settings()), str(tmp_path / "new.mkv"), cancel=event)
    assert not list(tmp_path.iterdir())


def test_explicit_encoder_cannot_use_wrong_device():
    plan = build_plan(media(), Settings(encoder="libx264"))
    with pytest.raises(RuntimeError, match="不匹配"):
        choose_encoder(plan, {"kind": "qsv", "index": 0})


def test_explicit_qsv_uses_detected_adapter_after_dxgi_reordering(monkeypatch):
    device = {'kind': 'qsv', 'index': 1, 'usable': True, 'encoders': ['h264_qsv']}
    monkeypatch.setattr('compressor.engine.capabilities', lambda: {'devices': [device]})
    monkeypatch.setattr('compressor.engine._pixel_for', lambda *args: 'nv12')
    encoder, pixel, chosen = choose_encoder(build_plan(media(), Settings(encoder='h264_qsv')))
    assert encoder == 'h264_qsv' and chosen['index'] == 1


def test_no_implicit_resize_or_frame_rate_conversion():
    plan = build_plan(media(), Settings(encoder="libx264"))
    with patch("compressor.engine._tool", return_value="ffmpeg"):
        cmd = build_command(plan, "new.mkv", "libx264", "yuv420p", {"kind": "cpu"}, 1000000)
    assert "-r" not in cmd
    assert "-s" not in cmd
    assert not any("scale=" in value for value in cmd)
    assert cmd[cmd.index("-fps_mode:0") + 1] == "passthrough"
    assert cmd[cmd.index("-pix_fmt:0") + 1] == "yuv420p"
    assert "-noautorotate" in cmd
    assert "-map_chapters" in cmd


def test_mapped_audio_drop_preserves_other_stream_indexes():
    info = media((6000000, 6000000))
    info.streams.append({"index": 9, "codec_type": "subtitle", "codec_name": "subrip"})
    info.packet_sizes[9] = 10
    plan = build_plan(info, Settings(target_bytes=5000000, audio_policy="emergency"))
    with patch("compressor.engine._tool", return_value="ffmpeg"):
        cmd = build_command(plan, "new.mkv", "libx264", "yuv420p", {"kind": "cpu"}, plan.video_bitrate)
    maps = [cmd[i + 1] for i, value in enumerate(cmd) if value == "-map"]
    assert maps == ["0:0", "0:1", "0:9"]
    assert "-c:1" in cmd


def test_validation_rejects_colour_depth_channel_and_size_changes():
    info = media()
    info.video.update(color_primaries="bt2020", color_transfer="smpte2084")
    output = copy.deepcopy(info)
    output.video.update(width=1280, pix_fmt="yuv420p10le", color_primaries="bt709")
    output.audios[0]["channels"] = 1
    failures = verify_properties(build_plan(info, Settings()), output)
    assert any("分辨率" in f for f in failures)
    assert any("位深" in f for f in failures)
    assert any("color_primaries" in f for f in failures)
    assert any("channels" in f for f in failures)


@pytest.mark.parametrize("format_start,video_start,expected", [(-.021, 0, 0), (7., 7.25, .25)])
def test_encode_validation_checks_absolute_picture_origin(format_start, video_start, expected):
    info = media(())
    info.raw["format"] = {"start_time": str(format_start)}
    info.video["start_time"] = str(video_start)
    output = copy.deepcopy(info)
    output.video["start_time"] = str(expected)
    plan = build_plan(info, Settings())
    assert not verify_properties(plan, output, check_encode_origin=True)
    output.video["start_time"] = str(expected + .014)
    assert any("播放起点" in f for f in verify_properties(plan, output, check_encode_origin=True))


def test_hdr_rational_conversion():
    info = media(())
    info.raw["video_frame_side_data"] = [
        {"side_data_type": "Mastering display metadata", "red_x": "34000/50000", "red_y": "16000/50000",
         "green_x": "13250/50000", "green_y": "34500/50000", "blue_x": "7500/50000", "blue_y": "3000/50000",
         "white_point_x": "15635/50000", "white_point_y": "16450/50000",
         "max_luminance": "10000000/10000", "min_luminance": "50/10000"},
        {"side_data_type": "Content light level metadata", "max_content": 1000, "max_average": 400},
    ]
    assert _hdr_params(info) == ["master-display=G(13250,34500)B(7500,3000)R(34000,16000)WP(15635,16450)L(10000000,50)", "max-cll=1000,400"]


def test_failed_jobs_leave_a_flushed_activity_log_without_a_product(tmp_path, monkeypatch):
    source = tmp_path / "source.mkv"
    source.write_bytes(b"fixture")
    info = media()
    info.path = str(source)

    def fail(*args):
        raise RuntimeError("模拟最终校验失败")
    monkeypatch.setattr("compressor.engine._run_job", fail)
    output = tmp_path / "output.mkv"
    with pytest.raises(RuntimeError, match="任务日志"):
        run_job(build_plan(info, Settings()), str(output))
    assert not output.exists()
    from compressor.journal import log_directory
    logs = list(log_directory().glob("FrameShrink-*.log"))
    assert len(logs) == 1
    content = logs[0].read_text(encoding="utf-8")
    assert "[开始]" in content
    assert "[失败] 模拟最终校验失败" in content
    assert "[成功]" not in content


def test_cancel_during_media_probe_is_logged_as_cancellation(tmp_path, monkeypatch):
    from compressor.control import TaskControl
    from compressor.media import CancelledError
    source = tmp_path / "source.mkv"
    source.write_bytes(b"fixture")
    info = media()
    info.path = str(source)
    control = TaskControl()
    def interrupted(*args):
        control.set()
        raise CancelledError("已取消媒体分析")
    monkeypatch.setattr("compressor.engine._run_job", interrupted)
    with pytest.raises(Cancelled):
        run_job(build_plan(info, Settings()), str(tmp_path / "new.mkv"), cancel=control)
    from compressor.journal import log_directory
    log = next(log_directory().glob("FrameShrink-*.log")).read_text(encoding="utf-8")
    assert "[取消]" in log and "[失败]" not in log


def test_hdr_stage_collision_never_removes_existing_file(tmp_path):
    from compressor.hdr import restore_bitstream_hdr
    source = tmp_path / "temporary.mkv"
    source.write_bytes(b"owned temporary video")
    stage = source.with_name(source.name + ".hdr-stage")
    stage.write_bytes(b"existing external content")
    info = media(())
    info.raw["video_frame_side_data"] = [{"side_data_type": "Content light level metadata", "max_content": 500, "max_average": 500}]
    with pytest.raises(FileExistsError):
        restore_bitstream_hdr(info, source, lambda: None)
    assert source.read_bytes() == b"owned temporary video"
    assert stage.read_bytes() == b"existing external content"


def test_attachment_hash_reuses_probe_and_rejects_missing_proof(monkeypatch):
    from compressor import engine
    info = media(())
    info.streams.append({'index': 8, 'codec_type': 'attachment', 'extradata_hash': 'SHA256:' + 'f' * 64})
    def no_command(*args):
        pytest.fail("attachment hash already present in header probe")
    monkeypatch.setattr(engine, '_lines', no_command)
    assert engine._attachment_hashes(info, None, 100)[8] == 'SHA256:' + 'f' * 64
    info.streams[-1].pop('extradata_hash')
    monkeypatch.setattr(engine, '_tool', lambda name: name)
    monkeypatch.setattr(engine, '_lines', lambda *args: iter(()))
    with pytest.raises(RuntimeError, match='附件缺少'):
        engine._attachment_hashes(info, None, 100)
