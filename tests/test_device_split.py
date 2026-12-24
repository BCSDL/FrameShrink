import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from tools import iphone_obs_trial as obs


def test_wait_for_both_jobs(monkeypatch):
    prefix = b'{"event":"completed"}\n'
    records = prefix + b'{"event":"splitCompleted"}\n{"event":"finished"}\n'
    monkeypatch.setattr(obs.asyncio, "sleep", AsyncMock())
    device = SimpleNamespace(exists=AsyncMock(return_value=True),
                             get_file_contents=AsyncMock(side_effect=[prefix, records]))
    data, rows = asyncio.run(obs._await_result(device, split=True))
    assert data == records and rows[-1]["event"] == "finished"


@pytest.mark.parametrize("length", [10, 11])
def test_segment_must_be_strictly_below_limit(tmp_path, length):
    plan = dict(splitBytes=10, splitMicros=100)
    rows = [dict(event="splitStarted", cap=10, micros=100),
            dict(event="splitCompleted", count=1, elapsed=1)]
    device = SimpleNamespace(listdir=AsyncMock(return_value=["part-00001.mkv"]),
                             stat=AsyncMock(return_value=dict(st_ifmt="S_IFREG", st_size=length)),
                             pull=AsyncMock())
    with pytest.raises(ValueError, match="大小"):
        asyncio.run(obs.collect_parts(device, tmp_path, plan, rows))
    device.pull.assert_not_called()


def test_cleanup_refuses_extra_part_without_deleting_anything():
    plan = {"bytes": 123}
    names = ["input.mkv", "plan.json", "events.jsonl", "lock.mkv", "parts"]
    device = SimpleNamespace(
        listdir=AsyncMock(side_effect=[names, ["part-00001.mkv", "unknown"]]),
        get_file_contents=AsyncMock(side_effect=[json.dumps(plan).encode(), b"ok"]),
        stat=AsyncMock(side_effect=[dict(st_ifmt="S_IFREG", st_size=n) for n in (123, 12, 2, 92)]),
        rm_single=AsyncMock())
    with pytest.raises(ValueError, match="目录"):
        asyncio.run(obs.reclaim(device, plan, b"ok", 92, {"part-00001.mkv": 10}))
    device.rm_single.assert_not_called()


def test_android_lock_evidence_requires_progress_until_completion(monkeypatch):
    root = Path(__file__).resolve().parents[1]
    monkeypatch.syspath_prepend(str(root / "mobile-local/android-native/benchmark"))
    from verify_long import lock_stats
    rows = [dict(mono_ms=i*1000, screen_on=False, locked=True, event="sample",
                 bench_wake=False, progress=f"{i} / 10 帧") for i in range(5)]
    rows.append(dict(mono_ms=5000, screen_on=False, locked=True, event="end", elapsed_ms=5000,
                     bench_wake=False))
    assert lock_stats(rows)["continuous_from_first_lock"]
    rows[1]["screen_on"] = True
    assert not lock_stats(rows)["continuous_from_first_lock"]
    assert lock_stats(rows)["screen_off_to_end"]
    rows[-1]["locked"] = False
    assert not lock_stats(rows)["screen_off_to_end"]
    rows[0]["bench_wake"] = True
    with pytest.raises(ValueError, match="wake lock"):
        lock_stats(rows)
