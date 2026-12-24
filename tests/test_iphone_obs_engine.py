import asyncio
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from tools import iphone_obs_trial as obs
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


def measured(*sizes, cpu=True):
    rows = events() if cpu else events(hardware=True, encoder="HEVC", request=False)
    passes = [dict(videoBudget=20 - i * 2, bytes=size, seconds=1.2) for i, size in enumerate(sizes)]
    rows[-1].update(attempts=len(passes), passes=passes)
    return rows


@pytest.mark.parametrize("cpu", [True, False])
@pytest.mark.parametrize("sizes", [(79,), (80, 79), (83, 80, 79)])
def test_obs_checks_whole_mkv_passes(cpu, sizes):
    rows = measured(*sizes, cpu=cpu)
    stats = evidence(rows, PLAN, native_cpu=cpu, build=213)
    assert stats["engine_verified"] and stats["passes_verified"]
    assert stats["first_attempt"] is (len(sizes) == 1)
    assert [p["bytes"] for p in stats["export"]["passes"]] == list(sizes)


def test_prior_build_does_not_prove_first_pass():
    rows = events()
    rows[-1]["attempts"] = 1
    legacy = evidence(rows, PLAN, native_cpu=True, build=212)
    assert legacy["engine_verified"] and not legacy["passes_verified"]
    assert legacy["first_attempt"] is None
    for build in (213, 214):
        with pytest.raises(ValueError, match="逐轮"):
            evidence(rows, PLAN, native_cpu=True, build=build)


def test_modern_hardware_report_must_identify_both_request_and_encoder():
    rows = measured(79, cpu=False)
    del rows[1]["nativeCPU"]
    assert not evidence(rows, PLAN, build=213)["engine_verified"]
    rows[1]["nativeCPU"] = False
    del rows[-1]["encoder"]
    assert not evidence(rows, PLAN, build=213)["engine_verified"]


@pytest.mark.parametrize("updates", [
    {"attempts": 1}, {"attempts": 2.0}, {"attempts": True}, {"passes": []},
    {"passes": None}, {"passes": ["a", "b"]}, {"bytes": 78},
    {"elapsed": 2}, {"elapsed": True}, {"elapsed": float("inf")}, {"elapsed": float("nan")},
])
def test_invalid_summary_cannot_certify_export(updates):
    rows = measured(81, 79)
    rows[-1].update(updates)
    with pytest.raises(ValueError):
        evidence(rows, PLAN, native_cpu=True, build=213)


@pytest.mark.parametrize("key,value", [
    ("bytes", 79), ("bytes", 81.0), ("bytes", True), ("bytes", None),
    ("videoBudget", 0), ("videoBudget", True), ("videoBudget", 18), ("videoBudget", 80),
    ("seconds", 0), ("seconds", -1), ("seconds", True), ("seconds", "1"),
    ("seconds", float("nan")), ("seconds", float("inf")),
])
def test_invalid_first_pass_or_unnecessary_retry(key, value):
    rows = measured(81, 79)
    rows[-1]["passes"][0][key] = value
    with pytest.raises(ValueError):
        evidence(rows, PLAN, native_cpu=True, build=213)


def test_report_rejects_hidden_or_excess_retries():
    rows = measured(79)
    rows[3]["attempt"] = 2
    with pytest.raises(ValueError, match="进度"):
        evidence(rows, PLAN, native_cpu=True, build=213)
    with pytest.raises(ValueError, match="轮数"):
        evidence(measured(88, 84, 81, 79), PLAN, native_cpu=True, build=213)


def test_wait_timeout_leaves_job_resumable():
    assert obs.WAIT_SECONDS > 3 * 30 * 60
    files = SimpleNamespace(exists=AsyncMock(return_value=False))
    with pytest.raises(TimeoutError, match="--resume"):
        asyncio.run(obs._await_result(files, timeout=0))
    files.exists.return_value = True
    data = b'{"event":"completed"}\n{"event":"fin'
    files.get_file_contents = AsyncMock(return_value=data)
    assert asyncio.run(obs._await_result(files)) == (data, [{"event": "completed"}])


def test_resume_on_new_build_rejects_legacy_log_before_transfer_or_cleanup(monkeypatch, tmp_path):
    plan = dict(PLAN, nativeCPU=True)
    data = b"".join(json.dumps(row).encode() + b"\n" for row in events())
    files = SimpleNamespace(
        exists=AsyncMock(return_value=True), listdir=AsyncMock(return_value=["plan.json", "events.jsonl"]),
        get_file_contents=AsyncMock(side_effect=[json.dumps(plan).encode(), data]),
        pull=AsyncMock(), rm_single=AsyncMock())

    @asynccontextmanager
    async def fake_connect(build, *, wifi):
        assert build == 213 and wifi
        yield files

    monkeypatch.setattr(obs.trial, "connect", fake_connect)
    args = SimpleNamespace(build=213, wifi=True, sample=None, video=None, native_cpu=True, resume=True)
    with pytest.raises(ValueError, match="逐轮"):
        asyncio.run(obs.run(tmp_path, args))
    files.pull.assert_not_called()
    files.rm_single.assert_not_called()
