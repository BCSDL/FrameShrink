import zlib

import pytest

from compressor.hdr import _element, _patch_blocks
from compressor.matroska import _elements


def block(track, nal_type, length):
    nal = bytes((nal_type << 1, 1)) + bytes(length - 2)
    return bytes((0x80 | track, 0, 0, 0)) + length.to_bytes(4, "big") + nal


def with_crc(children):
    return _element(0xBF, zlib.crc32(children).to_bytes(4, "little")) + children


def test_restore_static_hdr_replaces_only_conflicting_sei_in_an_irap():
    # Mixed prefix SEI includes an extended payload type and an escaped
    # 00 00 03 sequence. Its unrelated payload must survive byte for byte.
    def nal(kind, data):
        body = bytes((kind << 1, 1)) + data
        return len(body).to_bytes(4, "big") + body

    unrelated = bytes.fromhex("ff 01 05 41 00 00 03 03 42")
    stale = bytes.fromhex("90 04 00 00 03 00 00")
    fresh = nal(39, bytes.fromhex("90 04 01 f4 01 f4 80"))
    parameter_set = nal(33, b"parameter set")
    slice_data = nal(19, b"first slice") + nal(19, b"second slice")
    input_packet = parameter_set + nal(39, unrelated + stale + b"\x80") + slice_data + nal(40, stale + b"\x80")
    output_packet = parameter_set + nal(39, unrelated + b"\x80") + fresh + slice_data
    block_header = bytes.fromhex("81 00 00 80")
    cluster = _element(0xA3, block_header + input_packet)
    actual, _ = _patch_blocks(cluster, 1, 4, fresh, replace_types={144})
    assert actual == _element(0xA3, block_header + output_packet)


def test_hdr_cluster_tracks_sparse_offsets_nested_crcs_and_growing_sizes():
    # Grow the SimpleBlock and the BlockGroup across the one-byte size limit.
    key = block(1, 19, 115)
    predicted = block(1, 1, 12)
    audio = _element(0xA3, block(2, 19, 7))
    ref = _element(0xFB, b"\xff")
    prefix = b"\x00\x00\x00\x04\x4e\x01\x80\x00"
    def cluster(simple, grouped):
        return with_crc(_element(0xA3, simple) + audio + _element(0xA3, predicted)
                        + _element(0xA0, with_crc(_element(0xA1, grouped) + ref)) + audio)
    smaller_key = block(1, 21, 102)
    original = cluster(key, smaller_key)
    expected = cluster(key[:4] + prefix + key[4:], smaller_key[:4] + prefix + smaller_key[4:])
    actual, changes = _patch_blocks(original, 1, 4, prefix)
    assert actual == expected
    assert len(changes) == 2
    before = list(_elements(original, 0, len(original)))
    after = list(_elements(actual, 0, len(actual)))
    assert [(end, delta) for end, delta in changes] == [
        (before[i][3], after[i][3] - before[i][3]) for i in (1, 4)]


def test_unmodified_cluster_keeps_original_buffer_and_invalid_nal_still_fails():
    stable = with_crc(_element(0xA3, block(1, 1, 8)))
    data, changes = _patch_blocks(stable, 1, 4, b"prefix")
    assert data is stable
    assert changes == []
    with pytest.raises(ValueError, match="NAL"):
        _patch_blocks(_element(0xA3, block(1, 19, 8)[:-1]), 1, 4, b"prefix")


def test_hdr_rewrite_rolls_back_cancellation_during_cluster_copy(tmp_path):
    from types import SimpleNamespace
    from compressor.hdr import restore_bitstream_hdr

    path = tmp_path / "attempt.mkv"
    info = SimpleNamespace(raw={"video_frame_side_data": [
        {"side_data_type": "Content light level metadata", "max_content": 500, "max_average": 300}]})
    track = _element(0xAE, _element(0x83, b"\x01") + _element(0x86, b"V_MPEGH/ISO/HEVC")
                     + _element(0xD7, b"\x01") + _element(0x63A2, bytes(21) + b"\x03"))
    cluster = _element(0x1F43B675, _element(0xA3, block(1, 19, 40)))
    original = _element(0x18538067, _element(0x1654AE6B, track) + cluster * 2)
    path.write_bytes(original)
    checks = iter((False, False, True))
    def canceled():
        if next(checks):
            raise InterruptedError("cancel")
    with pytest.raises(InterruptedError):
        restore_bitstream_hdr(info, path, canceled)
    assert path.read_bytes() == original
    assert list(tmp_path.iterdir()) == [path]
