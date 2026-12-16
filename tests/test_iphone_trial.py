import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from tools import iphone_trial as trial


@pytest.fixture(autouse=True)
def isolate_ui_preferences():
    pass


def sample():
    return [
        dict(event="verified", sha256=trial.SHA, bytes=trial.SIZE, cap=trial.LIMIT, phase="prepare"),
        dict(event="encoded", phase="videotoolbox", hardware=True, frames=600, bytes=987, elapsed=1.2),
        dict(event="completed", phase="foreground", bytes=trial.LIMIT - 1, elapsed=16,
             background=False, protectedUnavailable=False),
        dict(event="progress", phase="lock", progress=0.1, seconds=1, background=True, protectedUnavailable=False),
        dict(event="progress", phase="lock", progress=0.3, seconds=3, background=True, protectedUnavailable=True),
        dict(event="progress", phase="lock", progress=0.7, seconds=7, background=True, protectedUnavailable=True),
        dict(event="failed", phase="lock", elapsed=30, error="expired", background=True, protectedUnavailable=True)
    ]


def test_do_not_confuse_background_and_lock_or_independent_encoder():
    events = sample()
    events[-2]["protectedUnavailable"] = False
    report = trial.summary(events)
    assert report["independent_vt"]["hardware"]
    assert "hardware" not in report["foreground"]
    assert report["lock"]["evidence"]["background"]["progress_increased"]
    assert not report["lock"]["evidence"]["protectedUnavailable"]["progress_increased"]
    assert report["lock"]["error"] == "expired" and "bytes" not in report["lock"]
    assert trial.summary(sample())["lock"]["evidence"]["protectedUnavailable"]["progress_increased"]


@pytest.mark.parametrize("index,key,value", [(0, "sha256", "invalid"), (0, "cap", 2), (2, "bytes", 0),
                                             (2, "bytes", trial.LIMIT), (2, "elapsed", 0)])
def test_bad_measurement_is_not_success(index, key, value):
    rows = sample()
    rows[index][key] = value
    with pytest.raises(ValueError):
        trial.summary(rows)


def test_keep_unrecognized_phone_files():
    files = SimpleNamespace(listdir=AsyncMock(return_value=["input.mp4", "foreground.mp4", "events.jsonl", "other"]),
                            rm_single=AsyncMock())
    with pytest.raises(ValueError):
        asyncio.run(trial.reclaim(files, trial.summary(sample()), b"events"))
    files.rm_single.assert_not_called()


def test_cleanup_stays_in_owned_folder():
    sizes = {"input.mp4": trial.SIZE, "foreground.mp4": trial.LIMIT - 1, "events.jsonl": 6}
    files = SimpleNamespace(listdir=AsyncMock(side_effect=[list(sizes), []]),
                            get_file_contents=AsyncMock(return_value=b"events"), rm_single=AsyncMock(),
                            stat=AsyncMock(side_effect=lambda p: {"st_ifmt": "S_IFREG", "st_size": sizes[p.split("/")[-1]]}))
    asyncio.run(trial.reclaim(files, trial.summary(sample()), b"events"))
    assert {call.args[0] for call in files.rm_single.await_args_list} == {
        trial.ROOT, *(trial.ROOT + "/" + name for name in sizes)
    }
