import sys

import pytest

from compressor.engine import build_command, choose_encoder
from compressor.hardware import _linux_intel_devices, device_options
from compressor.pipeline import select_pipeline
from compressor.planner import Settings, build_plan
from test_planner import media


def test_linux_enumerates_only_intel_render_nodes(tmp_path):
    for name, vendor in (("renderD128", "0x1002"), ("renderD130", "0x8086")):
        device = tmp_path / name / "device"
        device.mkdir(parents=True)
        (device / "vendor").write_text(vendor)
    item, = _linux_intel_devices(tmp_path)
    assert item["index"] == 130
    assert item["render_node"] == "/dev/dri/renderD130"
    if sys.platform.startswith("linux"):
        args = device_options(item)["input_args"]
        assert args == ["-init_hw_device", "qsv=compressor_qsv:hw,child_device=/dev/dri/renderD130,child_device_type=vaapi"]


def test_apple_hardware_preflight_uses_hardware_only(tmp_path, monkeypatch):
    plan = build_plan(media(), Settings(encoder="videotoolbox"))
    device = {"kind": "videotoolbox", "index": -1, "encoders": ["h264_videotoolbox"]}
    monkeypatch.setattr("compressor.engine._pixel_for", lambda *_: "nv12")
    encoder, pixel, selected = choose_encoder(plan, device)
    selected = select_pipeline(plan, encoder, selected)
    command = build_command(plan, tmp_path / "out.mkv", encoder, pixel, selected, 500000)
    assert command[command.index("-hwaccel_output_format") + 1] == "videotoolbox_vld"
    assert command[command.index("-allow_sw") + 1] == "0"
    assert command[command.index("-pix_fmt:0") + 1] == "videotoolbox_vld"
    plan.settings.mode = "quality"
    with pytest.raises(RuntimeError, match="无损"):
        choose_encoder(plan, device)
