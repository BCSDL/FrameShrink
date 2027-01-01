from copy import deepcopy
from threading import Event

import pytest

from compressor.media import MediaInfo
from compressor.merge_spec import differences


def create_base_info():
    video = {"index": 0, "codec_type": "video", "codec_name": "hevc", "bit_rate": 5000000,
             "width": 3840, "height": 2160, "profile": "Main 10", "r_frame_rate": "60/1",
             "level": 150, "pix_fmt": "yuv420p10le", "color_transfer": "smpte2084"}
    audio = {"codec_type": "audio", "codec_name": "pcm_f32le", "sample_fmt": "flt",
             "channels": 2, "sample_rate": "48000", "bits_per_sample": 32}
    raw = {"format": {"tags": {"creation_time": "2026", "encoder": "OBS"}},
           "video_frame_side_data": [{"side_data_type": "Content light level metadata", "max_content": 1000}]}
    return MediaInfo("a.mkv", raw, 100, 1000000, [video] + [dict(audio, index=i) for i in range(1, 7)], "matroska")


@pytest.mark.parametrize("index,field,value", [
    (0, "profile", "Main"), (0, "width", 1920), (0, "height", 1080), (0, "pix_fmt", "yuv420p"),
    (0, "r_frame_rate", "60000/1001"), (0, "avg_frame_rate", "24/1"),
    (0, "color_range", "pc"), (0, "color_transfer", "arib-std-b67"), (0, "color_primaries", "bt709"),
    (0, "color_space", "bt709"), (0, "side_data_list", [{"rotation": 90}]), (0, "time_base", "1/90000"),
    (0, "extradata_hash", "SHA256:different"), (0, "unknown_new_spec", 1), (0, "level", 153),
    (1, "codec_name", "aac"), (2, "channels", 6), (3, "sample_rate", "44100"), (4, "sample_fmt", "s32"),
    (5, "bits_per_sample", 24), (6, "channel_layout", "stereo"), (6, "tags", {"language": "eng"}),
    (6, "disposition", {"default": 1}), (6, "codec_type", "subtitle"),
])
def test_each_stream_field_is_strict(index, field, value):
    first = create_base_info()
    other = deepcopy(first)
    other.streams[index][field] = value
    assert any(f"#{index}" in x for x in differences(first, other))


def test_multiple_differences_are_reported():
    first = create_base_info()
    other = deepcopy(first)
    other.raw["video_frame_side_data"][0]["max_content"] = 800
    other.raw["format"]["tags"]["major_brand"] = "qt  "
    other.streams.pop()
    other.streams.reverse()
    other.path = "b.mov"
    report = "\n".join(differences(first, other))
    assert all(x in report for x in ("max_content", "封装品牌", "音轨数量", "轨道类型", ".mov"))


def test_measured_fields_are_not_specs():
    first = create_base_info()
    other = deepcopy(first)
    other.path = "b.MKV"
    other.duration, other.size = 240, 120000
    other.raw["format"]["tags"]["creation_time"] = "2027"
    other.raw["format"].update(filename="b.MKV", size="120000", bit_rate="3000000")
    other.streams[0].update(duration="240", nb_frames=14400, bit_rate=3000000, r_frame_rate="120/2")
    other.streams[-1].update(tags={"DURATION": "00:04:00.000", "BPS-eng": "130000"})
    assert differences(first, other) == []


def test_reject_output_and_cancel_before_work(tmp_path):
    from compressor.merge import merge_files
    dest = tmp_path / "original.mkv"
    dest.write_bytes(b"source")
    args = [dest, tmp_path / "b.mkv"]
    cancel = Event()
    with pytest.raises(FileExistsError):
        merge_files(args, dest, print, cancel)
    with pytest.raises(ValueError):
        merge_files(args, dest.with_suffix(".mov"), print, cancel)
    cancel.set()
    with pytest.raises(RuntimeError, match="取消"):
        merge_files(args, tmp_path / "new.mkv", print, cancel)
    assert dest.read_bytes() == b"source"


def test_dialog_order_chain_and_no_queue_mutation(tmp_path, monkeypatch):
    from PySide6.QtWidgets import QApplication
    from compressor.ui import MainWindow
    from compressor.merge_dialog import MergeDialog
    from compressor.updates import idle
    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(MainWindow, "_detect", lambda self: None)
    window = MainWindow()
    paths = ["one.mkv", "two.mkv", "three.mkv"]
    dialog = MergeDialog(window, paths, str(tmp_path))
    try:
        assert not dialog.chain.isChecked()
        dialog.table.selectRow(2)
        dialog.btn_up.click()
        dialog.btn_up.click()
        assert dialog.paths == ["three.mkv", "one.mkv", "two.mkv"]
        assert dialog.output_line.text().endswith("three_合并.mkv")
        dialog.chain.setChecked(True)
        assert dialog.output_line.text().endswith("three_合并处理.mkv")
        dialog.btn_remove.click()
        dialog.btn_remove.click()
        assert not dialog.btn_merge.isEnabled()
        assert paths == ["one.mkv", "two.mkv", "three.mkv"]
        window.merge_active = True
        assert not idle(window)
    finally:
        window.merge_active = False
        dialog.close()
        window.close()
        app.processEvents()


def test_tail_padding_requires_independent_audio_endpoint():
    from xml.etree.ElementTree import fromstring
    from compressor.merge_check import _aac_tail_span
    packet = fromstring('<packet pts_time="3.243333"><side_data_list><side_data>'
                        '<side_datum key="discard_padding" value="704"/>'
                        '</side_data></side_data_list></packet>')
    stream = {"duration": "3.250000", "sample_rate": "48000", "start_time": "0"}
    assert _aac_tail_span(packet, stream, .021333) == pytest.approx(.00666633, abs=.000001)
    assert _aac_tail_span(packet, stream, .006667) == .006667
    assert _aac_tail_span(packet, dict(stream, duration="3.22"), .021333) == .021333
    assert _aac_tail_span(fromstring("<packet/>"), stream, .021333) == .021333
