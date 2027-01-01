"""Optional desktop tools cannot bypass strict merge or silently override settings."""
import json
from copy import deepcopy
from fractions import Fraction
from threading import Event

import pytest

from compressor import engine, media_inspection as extra, merge
from compressor.planner import Settings, build_plan
from compressor.retime import _audio_options
from test_merge_spec import create_base_info
from test_planner import media


def tracks():
    return [{"@type": "General", "Format": "Matroska"},
            {"@type": "Video", "Format": "HEVC", "Width": "3840", "Height": "2160", "BitDepth": "10"},
            *[{"@type": "Audio", "Format": "PCM", "SamplingRate": "48000", "BitDepth": "32",
               "Channels": "2", "Format_Profile": "Float", "ID": str(n)} for n in range(6)]]


def test_technical_crosscheck_ignores_statistics_and_checks_last_audio_track(monkeypatch):
    info, rows = create_base_info(), tracks()
    other = deepcopy(rows)
    other[0].update(FileSize="1000", Duration="400", UniqueID="9350")
    other[-1].update(BitRate="1536000", Duration="400")
    assert extra._technical(info, rows) == extra._technical(info, other)
    other[-1]["BitDepth"] = "24"
    with pytest.raises(ValueError, match="#6.*PCM"):
        extra._technical(info, other)
    other[-1].update(BitDepth="32", Format_Profile="Signed")
    docs = iter([json.dumps({"media": {"track": r}}) for r in (rows, rows, other)])
    monkeypatch.setattr(extra, "_text", lambda *a: next(docs))
    with pytest.raises(ValueError, match="(?s)第 3 段.*Format_Profile"):
        extra.crosscheck([info] * 3, lambda *_: None, Event())


def test_extra_check_cannot_sort_out_or_replace_full_scan(monkeypatch):
    info = create_base_info()
    monkeypatch.setattr(merge, "_probe", lambda *a: deepcopy(info))
    monkeypatch.setattr(merge, "_unchanged", lambda *_: None)
    monkeypatch.setattr(extra, "crosscheck", lambda *_: "OK")

    def fail(*args):
        raise RuntimeError("corrupt")

    monkeypatch.setattr(merge, "scan", fail)
    with pytest.raises(RuntimeError, match="corrupt"):
        merge.compare_files(["a", "b"], lambda *_: None, Event(), mediainfo=True)


def test_missing_components_stop_requested_processing(monkeypatch):
    monkeypatch.setattr(extra.hardware, "_resolve_executable", lambda name: "")
    with pytest.raises(RuntimeError, match="mediainfo"):
        extra.crosscheck([media()], lambda *_: None, Event())
    monkeypatch.setattr(engine, "_tool", lambda name: name)
    monkeypatch.setattr(engine, "_lines", lambda *a, **kwargs: iter([" .. atempo   A->A   change tempo"]))
    with pytest.raises(RuntimeError, match="rubberband"):
        engine.require_media_filter("rubberband", Event())
    with pytest.raises(RuntimeError, match="libplacebo"):
        engine.require_media_filter("libplacebo", Event())


def test_dynamic_inspection_refuses_wrong_codec_and_cancellation(tmp_path, monkeypatch):
    path = tmp_path / "input.mkv"
    path.write_bytes(b"untouched")
    monkeypatch.setattr(extra, "_tool", lambda name: name)
    monkeypatch.setattr(engine, "_tool", lambda name: name)
    monkeypatch.setattr(extra, "probe", lambda *a, **kw: media())
    event = Event()
    with pytest.raises(ValueError, match="HEVC"):
        extra.inspect_dynamic(path, "dovi_tool", lambda *_: None, event)
    event.set()
    with pytest.raises(engine.Cancelled):
        extra.inspect_dynamic(path, "hdr10plus_tool", lambda *_: None, event)
    assert path.read_bytes() == b"untouched"


def test_hdr10plus_document(tmp_path):
    doc = tmp_path / "hdr.json"
    doc.write_text(json.dumps({"JSONInfo": {"HDR10plusProfile": "B"},
                               "SceneInfo": [{"SequenceFrameIndex": i, "SceneFrameIndex": i % 2}
                                             for i in range(4)]}, indent=2))
    result = extra._metadata_summary(doc, "hdr10plus_tool", Event())
    assert "4 条帧记录" in result and "2 个场景" in result
    doc.write_text("{}")
    with pytest.raises(ValueError):
        extra._metadata_summary(doc, "hdr10plus_tool", Event())


def test_audio_filter_selection_and_legacy_prefs():
    info = media()
    stream = info.audios[0]
    opts = _audio_options(info, stream, 1, Fraction(4), False, "rubberband")
    assert opts[3].count("rubberband=tempo=2:") == 2
    assert "rubberband" not in _audio_options(info, stream, 1, Fraction(2), True, "rubberband")[3]
    assert "atempo=2" in _audio_options(info, stream, 1, Fraction(2), False)[3]
    assert Settings().speed_audio_engine == "atempo"
    assert Settings().resize_engine == "lanczos"


def test_libplacebo_explicit_sdr_only(monkeypatch):
    settings = Settings(mode="quality", width=1280, resize_engine="libplacebo", encoder="libx264")
    assert build_plan(create_base_info(), settings).errors
    source = media()
    assert build_plan(source, settings).errors
    source.video.update(color_range="tv", color_space="bt709", color_transfer="bt709", color_primaries="bt709")
    plan = build_plan(source, settings)
    assert not plan.errors
    monkeypatch.setattr(engine, "_tool", lambda name: name)
    cmd = engine.build_command(plan, "out.mkv", "libx264", "yuv420p", {}, None)
    assert any("libplacebo=w=1280:h=720" in arg for arg in cmd)
    settings.acceleration = "cpu"
    assert build_plan(source, settings).errors
    settings.width = 0
    assert not build_plan(source, settings).errors


def test_advanced_audio_and_resize_controls():
    from PySide6.QtWidgets import QApplication
    from compressor.ui import AdvancedDialog
    app = QApplication.instance() or QApplication([])
    dlg = AdvancedDialog(Settings(mode="quality", speed_enabled=True, speed_factor="2"))
    try:
        dlg.speed_audio_engine.setCurrentIndex(dlg.speed_audio_engine.findData("rubberband"))
        dlg.resize_engine.setCurrentIndex(dlg.resize_engine.findData("libplacebo"))
        assert dlg.value().speed_audio_engine == "rubberband"
        assert dlg.value().resize_engine == "libplacebo"
        dlg.speed_change_pitch.setChecked(True)
        assert not dlg.speed_audio_engine.isEnabled()
    finally:
        dlg.close()
        app.processEvents()
