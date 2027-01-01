"""Check FSV1 as an untrusted, cancelable stream against the FFprobe ledger."""
from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
from threading import Event
from xml.etree.ElementTree import Element

import pytest

from compressor import engine, merge, merge_check, native_scan
from compressor.media import MediaInfo


VIDEO = "T|0|1|1|V|160|96|yuv420p10le|1:1|0|0|tv|bt2020nc|bt2020|smpte2084|left|0|0|0|0"
AUDIO = "T|1|1|1|A|flt|2||48000"
LIGHT = "S|0|Content light level metadata|1000|400"
P0 = "P|0|0|0.04|1|" + "ab" * 32
P1 = "P|1|0|0.04|1|" + "cd" * 32
ROWS = ("FSV1", P0, P1, "F|0|0", VIDEO, LIGHT, AUDIO, "END")


def info():
    streams = [
        dict(index=0, codec_type="video", codec_name="hevc", width=160, height=96),
        dict(index=1, codec_type="audio", codec_name="pcm_f32le", channels=2, sample_rate="48000"),
    ]
    return MediaInfo("source.mkv", {"format": {}, "merge_chapter_streams": set()},
                     .04, 4096, streams, "matroska")


def quiet(*_):
    pass


def mock_reader(monkeypatch, rows, failure=None):
    def output(command, cancel, percent, *, fail_on_stderr):
        assert command == ["helper", "--verify-merge", "source.mkv"]
        assert fail_on_stderr
        yield from rows
        if failure:
            raise failure
    monkeypatch.setattr(native_scan, "command", lambda path: ["helper", path])
    monkeypatch.setattr(engine, "_lines", output)


@pytest.mark.parametrize("invalid", [
    ("FSV2",), ("FSV1",), ("FSV1", "END"), ROWS[:-1], ROWS + ("END",),
    ROWS[:-2] + ("END",), ROWS[:3] + ROWS[4:], ROWS[:5] + (VIDEO,) + ROWS[5:],
    ROWS[:5] + (LIGHT,) + ROWS[5:], ROWS[:4] + (LIGHT,) + ROWS[4:],
    ROWS[:4] + (VIDEO.replace("|1|1|V", "|2|1|V"),) + ROWS[5:],
    ROWS[:4] + (VIDEO.replace("|1|1|V", "|1|2|V"),) + ROWS[5:],
    ROWS[:4] + (VIDEO.replace("yuv420p10le", ""),) + ROWS[5:],
    ROWS[:5] + (LIGHT.replace("1000", ""),) + ROWS[6:],
    ROWS[:-2] + (AUDIO.replace("flt", ""), "END"),
    ROWS[:-2] + ("T|1|1|0|A|flt|2||48000", "END"),
    ROWS[:-2] + ("T|1|1|1|A|flt|2||44100", "END"),
    ROWS[:-2] + ("T|1|1|1|A|flt|6||48000", "END"),
    ("FSV1", "P|0"), ("FSV1", "F|0"), ("FSV1", "P|0|nan|0.04|1|" + "ab" * 32),
    ("FSV1", "F|1|0"), ("FSV1", "F|0|nan"), ("FSV1", "F|-1|0"),
    ("FSV1", P0[:-1]), ("FSV1", P0[:-2] + "zz"),
    ("FSV1", P0.replace("|1|", "|0|")), ("FSV1", P0.replace("|1|", "|3|")),
    ROWS[:-1] + (P1, "END"), ("FSV1", "UNSUPPORTED", "END"),
])
def test_incomplete_or_inconsistent_native_stream_fails_closed(monkeypatch, invalid):
    mock_reader(monkeypatch, invalid)
    source = info()
    monkeypatch.setattr(merge_check, "_records", lambda *_: pytest.fail("invalid prefix must abort"))
    with pytest.raises(ValueError):
        merge_check.scan(source, quiet, Event())
    assert not source.packet_counts and "merge_frames" not in source.raw


def test_nonzero_exit_after_end_is_not_a_pass(monkeypatch):
    mock_reader(monkeypatch, ROWS, RuntimeError("decoder failed on flush"))
    source = info()
    with pytest.raises(RuntimeError, match="failed on flush"):
        merge_check.scan(source, quiet, Event())
    assert not source.packet_counts and "merge_frames" not in source.raw


def test_cancellation_before_the_header_is_not_a_legacy_fallback(monkeypatch):
    cancel = Event()
    def early_stop():
        cancel.set()
        raise engine.Cancelled("cancelled")
        yield
    mock_reader(monkeypatch, early_stop())
    monkeypatch.setattr(merge_check, "_records", lambda *_: pytest.fail("cancel was ignored"))
    with pytest.raises(engine.Cancelled):
        merge_check.scan(info(), quiet, cancel)


def test_cancel_after_valid_prefix_does_not_restart_or_report_completion(monkeypatch):
    cancel, progress = Event(), []
    def rows():
        yield from ROWS[:-1]
        cancel.set()
        yield "END"
    mock_reader(monkeypatch, rows())
    monkeypatch.setattr(merge_check, "_records", lambda *_: pytest.fail("must not restart after cancel"))
    with pytest.raises(engine.Cancelled):
        merge_check.scan(info(), lambda value, _: progress.append(value), cancel)
    assert 1 not in progress


def fallback_records(source, cancel):
    for i, digest in enumerate(("ab", "cd")):
        yield Element("packet", stream_index=str(i), pts_time="0", duration_time="0.04",
                      flags="K__", data_hash="SHA256:" + digest * 32)
        yield Element("frame", stream_index=str(i), media_type=source.streams[i]["codec_type"], pts_time="0")


@pytest.mark.parametrize("rows", [(), ("UNSUPPORTED",), ROWS[:4] + ("UNSUPPORTED",)])
def test_no_native_support_cannot_mask_a_bad_ffprobe_result(monkeypatch, rows):
    mock_reader(monkeypatch, rows)
    def damaged(source, cancel):
        yield from fallback_records(source, cancel)
        raise RuntimeError("truncated stream")
    monkeypatch.setattr(merge_check, "_records", damaged)
    with pytest.raises(RuntimeError, match="truncated stream"):
        merge_check.scan(info(), quiet, Event())


def test_late_unsupported_rolls_back_both_directions_and_rechecks_the_whole_clip(monkeypatch):
    # Two input files exercise both an empty ledger and appending past a
    # completed clip. The output pass must rewind rather than truncate.
    mock_reader(monkeypatch, ROWS[:4] + ("UNSUPPORTED",))
    calls = []
    def records(source, cancel):
        assert not source.packet_counts
        calls.append(source)
        yield from fallback_records(source, cancel)
        if source is output:
            for row in fallback_records(source, cancel):
                row.set("pts_time", "0.04")
                yield row
    monkeypatch.setattr(merge_check, "_records", records)
    first, second, output = info(), info(), info()
    output.duration = .08
    with ExitStack() as stack:
        ledger = merge_check.PacketCheck(stack)
        for i, item in enumerate((first, second)):
            merge_check.scan(item, quiet, Event(), ledger, .04 * i)
            assert item.verification_backend == "ffprobe" and item.packet_counts == {0: 1, 1: 1}
        merge_check.scan(output, quiet, Event(), ledger, output=True)
        ledger.finish()
        assert output.verification_backend == "ffprobe" and output.packet_counts == {0: 2, 1: 2}
        assert calls == [first, second, output]


def test_changed_static_hdr_is_rejected_even_if_all_payload_digests_match(monkeypatch):
    mock_reader(monkeypatch, ROWS)
    with ExitStack() as stack:
        ledger = merge_check.PacketCheck(stack)
        source = info()
        merge_check.scan(source, quiet, Event(), ledger)
        mock_reader(monkeypatch, [row.replace("1000|400", "1000|399") for row in ROWS])
        with pytest.raises(RuntimeError, match="附加信息"):
            merge._verify([source], info(), ledger, quiet, Event())


def test_ledger_detects_missing_complete_tail(monkeypatch):
    mock_reader(monkeypatch, ROWS)
    with ExitStack() as stack:
        ledger = merge_check.PacketCheck(stack)
        for i in range(2):
            merge_check.scan(info(), quiet, Event(), ledger, offset=.04 * i)
        merge_check.scan(info(), quiet, Event(), ledger, output=True)
        with pytest.raises(RuntimeError, match="缺少源文件"):
            ledger.finish()


@pytest.mark.parametrize("change,reason", [
    ({P1: P1[:-2] + "ce"}, "数据包内容或顺序"),
    ({P0: P0.replace("0.04", "0.09")}, "时间轴变化"),
    ({"F|0|0": "F|0|0.02"}, "解码帧时间戳"),
])
def test_full_output_ledger_rejects_payload_and_clock_changes(monkeypatch, change, reason):
    mock_reader(monkeypatch, ROWS)
    with ExitStack() as stack:
        ledger = merge_check.PacketCheck(stack)
        merge_check.scan(info(), quiet, Event(), ledger)
        mock_reader(monkeypatch, [change.get(row, row) for row in ROWS])
        with pytest.raises(RuntimeError, match=reason):
            merge_check.scan(info(), quiet, Event(), ledger, output=True)


@pytest.fixture(scope="module")
def native_verifier(tmp_path_factory):
    # Packaged checks pass their exact executable. Otherwise test a fresh
    # build rather than accidentally exercising a previous packet-only binary.
    from tools.build_native_scan import build, compiler
    if os.environ.get("FRAMESHRINK_NATIVE_SCAN") and native_scan._binary():
        return native_scan._binary()
    cxx = compiler()
    if not cxx:
        pytest.skip("No native verifier or local C++ compiler")
    if os.name == "nt":
        if not (Path(cxx).parents[1] / "include/libavformat/avformat.h").is_file():
            pytest.skip("No native verifier or local FFmpeg development files")
    elif not shutil.which("pkg-config") or subprocess.run(
            ["pkg-config", "--exists", "libavformat", "libavutil >= 59", "libavcodec"]).returncode:
        pytest.skip("No native verifier or FFmpeg 7+ development files")
    return build(tmp_path_factory.mktemp("native-verifier"), cxx)[0]


@pytest.mark.integration
def test_real_hdr_six_track_packet_frame_parity_and_audio_bit_flip(tmp_path, monkeypatch, native_verifier):
    clip = tmp_path / "六音轨 HDR10.mkv"
    subprocess.run([
        "ffmpeg", "-v", "error", "-nostdin", "-n", "-f", "lavfi", "-i", "testsrc2=s=160x96:r=60:d=0.75",
        "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=0.75",
        "-map", "0:v", *(["-map", "1:a"] * 6), "-c:v", "libx265", "-preset", "ultrafast",
        "-pix_fmt", "yuv420p10le", "-x265-params",
        "log-level=error:pools=2:hdr10=1:colorprim=bt2020:transfer=smpte2084:colormatrix=bt2020nc:"
        "master-display=G(13250,34500)B(7500,3000)R(34000,16000)WP(15635,16450)L(10000000,1):max-cll=1000,400",
        "-c:a", "pcm_f32le", "-ac", "2", clip,
    ], check=True, timeout=30)
    cancel = Event()
    monkeypatch.setenv("FRAMESHRINK_NATIVE_SCAN", str(native_verifier))
    source, output = merge._probe(clip, cancel), merge._probe(clip, cancel)
    with ExitStack() as stack:
        ledger = merge_check.PacketCheck(stack)
        merge_check.scan(source, quiet, cancel, ledger)
        assert source.verification_backend == "libavcodec"
        with monkeypatch.context() as forced:
            forced.setenv("FRAMESHRINK_NATIVE_SCAN", "off")
            merge_check.scan(output, quiet, cancel, ledger, output=True)
        ledger.finish()
        assert output.verification_backend == "ffprobe"
        assert source.packet_counts == output.packet_counts
        assert len(source.packet_counts) == 7 and source.packet_counts[0] == 45
        assert source.raw["merge_frames"] == output.raw["merge_frames"]
        assert {"Content light level metadata", "Mastering display metadata"} <= set(
            source.raw["merge_frames"]["附加信息"]["0"])

        # Locate the exact encoded last PCM packet on the sixth track from
        # FFprobe's block offset and hash. Flip one low bit, keeping it decodable.
        last = json.loads(subprocess.check_output([
            "ffprobe", "-v", "error", "-select_streams", "a:5", "-show_packets",
            "-show_entries", "packet=pos,size,data_hash", "-show_data_hash", "sha256",
            "-of", "json", clip,
        ], timeout=30))["packets"][-1]
        data = bytearray(clip.read_bytes())
        pos, size = int(last["pos"]), int(last["size"])
        start, = [p for p in range(pos, pos + 32)
                  if "SHA256:" + hashlib.sha256(data[p:p + size]).hexdigest() == last["data_hash"]]
        data[start + size - 4] ^= 1
        corrupt = tmp_path / "changed.mkv"
        corrupt.write_bytes(data)
        with pytest.raises(RuntimeError, match=r"#6 .*数据包内容或顺序"):
            merge_check.scan(merge._probe(corrupt, cancel), quiet, cancel, ledger, output=True)

        # A complete MKV with a malformed HEVC NAL length in a later video
        # block must fail even in comparison mode, where there is no ledger.
        video = json.loads(subprocess.check_output([
            "ffprobe", "-v", "error", "-select_streams", "v:0", "-show_packets",
            "-show_entries", "packet=pos,size,data_hash", "-show_data_hash", "sha256",
            "-of", "json", clip,
        ], timeout=30))["packets"][30]
        data = bytearray(clip.read_bytes())
        pos, size = int(video["pos"]), int(video["size"])
        start, = [p for p in range(pos, pos + 32)
                  if "SHA256:" + hashlib.sha256(data[p:p + size]).hexdigest() == video["data_hash"]]
        data[start:start + 4] = b"\x7f\xff\xff\xff"
        corrupt.write_bytes(data)
        with pytest.raises((RuntimeError, ValueError)):
            merge_check.scan(merge._probe(corrupt, cancel), quiet, cancel)
