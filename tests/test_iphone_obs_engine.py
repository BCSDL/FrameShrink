import pytest

from tools.iphone_obs_trial import evidence, NATIVE_ENCODER


PLAN = dict(bytes=100, cap=80, sha256="example")


def events(*, hardware=False, encoder=NATIVE_ENCODER, request=True):
    state = dict(phase="lock", protectedUnavailable=True, background=True)
    start = dict(phase="lock", event="start")
    if request is not None:
        start["nativeCPU"] = request
    return [
        dict(phase="prepare", event="verified", **PLAN),
        start,
        dict(**state, event="progress", seconds=1, frames=2, progress=0.2),
        dict(**state, event="progress", seconds=2, frames=4, progress=0.4),
        dict(**state, event="completed", bytes=79, elapsed=5, hardware=hardware, encoder=encoder),
    ]


@pytest.mark.parametrize("request_flag", [None, False])
def test_system_engine_accepts_stock_and_enhanced_hardware(request_flag):
    rows = events(hardware=True, encoder="HEVC", request=request_flag)
    assert evidence(rows, PLAN)["engine_verified"]
    assert not evidence(rows, PLAN, native_cpu=True)["engine_verified"]


def test_native_requires_explicit_request_and_actual_encoder():
    rows = events()
    assert not evidence(rows, PLAN)["engine_verified"]
    assert evidence(rows, PLAN, native_cpu=True)["engine_verified"]
    for invalid in (events(request=None), events(request=False), events(hardware=True),
                    events(encoder="HEVC"), events(hardware=None), rows[:1] + rows[2:]):
        assert not evidence(invalid, PLAN, native_cpu=True)["engine_verified"]


def test_native_still_requires_locked_encoding_and_strict_cap():
    rows = events()
    assert evidence(rows, PLAN, native_cpu=True)["locked_to_finish"]
    rows[3]["frames"] = 2
    assert not evidence(rows, PLAN, native_cpu=True)["locked_to_finish"]
    rows[3]["frames"] = 4
    rows[4]["protectedUnavailable"] = False
    assert not evidence(rows, PLAN, native_cpu=True)["locked_to_finish"]
    rows[4]["bytes"] = PLAN["cap"]
    with pytest.raises(ValueError, match="大小"):
        evidence(rows, PLAN, native_cpu=True)
