"""No driver or NVIDIA hardware is required by these tests."""
import ctypes as c
import json
import subprocess
from types import SimpleNamespace

import pytest

from compressor import nvenc_caps as nv


class FakeSession:
    def __init__(self, open_status=0):
        self.destroyed = []
        self.open_status = open_status

    def open(self, params, handle):
        assert params._obj.device_type == 1
        assert params._obj.version == 0x7001000D
        assert params._obj.api_version == 13
        assert params._obj.device == 71
        handle._obj.value = 82
        return self.open_status

    def count(self, session, count):
        count._obj.value = 2
        return 0

    def guids(self, session, dest, capacity, count):
        assert capacity == 2
        # The first GUID is unknown. Only query advertised codecs we recognize.
        dest[1] = nv._Guid.from_buffer_copy(next(g for g, codec in nv._CODECS.items() if codec == "HEVC"))
        count._obj.value = 2
        return 0

    def caps(self, session, guid, params, value):
        assert session.value == 82 and nv._CODECS[bytes(guid)] == "HEVC"
        assert params._obj.version == 0x7001000D
        key = params._obj.query
        if key == 33:
            return 1  # Failed query. This must not be rendered as "unsupported".
        value._obj.value = {16: 8192, 17: 4096, 31: 131072, 39: 1}[key]
        return 0

    def destroy(self, session):
        self.destroyed.append(session.value)


def test_capability_session_reads_guid_specific_fields_and_closes():
    api = FakeSession()
    entries = nv._query_session(api, 13, c.c_void_p(71))
    assert entries == [{"codec": "HEVC", "max_width": 8192, "max_height": 4096,
                        "max_macroblocks": 131072, "ten_bit": True, "yuv444": None}]
    assert api.destroyed == [82]
    text = nv.describe_encoders([{"cuda": 4, "encoders": entries}])
    assert "CUDA #4" in text and "4:4:4 未知" in text and "10 位 支持" in text
    assert "最大宽 8192" in text and "最大高 4096" in text and "每帧宏块上限 131072" in text


def test_driver_busy_and_oversized_table():
    api = FakeSession(open_status=10)
    assert nv._query_session(api, 13, 71) == [] and api.destroyed == []
    api = FakeSession()
    def invalid(session, count):
        count._obj.value = 0xFFFFFFFF
        return 0
    api.count = invalid
    assert nv._query_session(api, 13, 71) == [] and api.destroyed == [82]


def test_session_closed_when_capability_function_raises():
    api = FakeSession()
    def error(*args):
        raise OSError("driver unavailable")
    api.caps = error
    with pytest.raises(OSError):
        nv._query_session(api, 13, 71)
    assert api.destroyed == [82]


def test_unsupported_api_or_unverified_layout_never_opens_session(monkeypatch):
    assert nv._api_version("12.1") is None
    assert nv._api_version("12.2") == 0x0200000C
    assert nv._api_version("13.1") == 13
    assert nv._api_version(None) is None
    if c.sizeof(c.c_void_p) == 8:
        assert c.sizeof(nv._Functions) == 2552 and c.sizeof(nv._Open) == 1552
        assert nv._Functions.open.offset == 240 and nv._Functions.caps.offset == 64
    monkeypatch.setattr(nv, "_known_layout", lambda: False)
    monkeypatch.setattr(nv, "_driver", lambda *_: pytest.fail("must not call driver"))
    assert nv.query_encoders() == []
    assert "无法查询" in nv.isolated_report()


def test_isolation_timeout_bad_output_and_frozen_command(monkeypatch):
    monkeypatch.setattr(nv, "_known_layout", lambda: True)
    monkeypatch.setattr(nv.sys, "frozen", True, raising=False)
    def timeout(command, **kw):
        assert command == [nv.sys.executable, "--query-nvenc"]
        assert kw["timeout"] == 10 and kw["stdin"] == subprocess.DEVNULL
        raise subprocess.TimeoutExpired(command, kw["timeout"])
    monkeypatch.setattr(nv.subprocess, "run", timeout)
    assert "无法查询" in nv.isolated_report()
    for payload in [b"garbage", b"[]", b'[{"other":true}]', b"null"]:
        monkeypatch.setattr(nv.subprocess, "run", lambda *a, **kw: SimpleNamespace(stdout=payload))
        assert "无法查询" in nv.isolated_report()


def test_desktop_probe_exits_before_loading_gui(monkeypatch, capsys):
    from compressor import desktop
    monkeypatch.setattr(nv.sys, "argv", ["app", "--query-nvenc"])
    monkeypatch.setattr(nv, "query_encoders", lambda: [{"cuda": 0, "encoders": []}])
    assert desktop.main() == 0
    assert json.loads(capsys.readouterr().out) == [{"cuda": 0, "encoders": []}]
