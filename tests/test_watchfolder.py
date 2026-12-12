from concurrent.futures import ThreadPoolExecutor
import os

import pytest

from compressor.watchfolder import WatchFolder


@pytest.fixture
def folder(tmp_path, monkeypatch):
    source = tmp_path / "录制"
    source.mkdir()
    watch = WatchFolder(tmp_path / "state.db", source, source / "成品", settle_seconds=15)
    clock = [100.0]
    monkeypatch.setattr("compressor.watchfolder.time.time", lambda: clock[0])
    return watch, clock


def test_only_new_finished_files_once_even_after_restart(folder):
    watcher, clock = folder
    (watcher.source / "已有.mp4").write_bytes(b"old")
    assert watcher.poll() == []
    new = watcher.source / "刚录完.MKV"
    new.write_bytes(b"a")
    assert watcher.poll() == []
    clock[0] += 12
    with new.open("ab") as stream:
        stream.write(b"more frames")
        stream.flush()
        assert watcher.poll() == []
        clock[0] += 16
        assert watcher.poll() == []  # A paused writer still owns the file.
    item, = watcher.poll()
    assert item.path == new and watcher.is_ready(item)
    watcher.output.mkdir()
    target = watcher.output / "成品.mkv"
    assert watcher.reserve_output(item, target) == target
    restarted = WatchFolder(watcher.database, watcher.source, watcher.output, settle_seconds=15)
    after, = restarted.poll()
    assert after.key == item.key and after.destination == target
    assert restarted.reserve_output(after, watcher.output / "成品_2.mkv") == target
    target.write_bytes(b"done")
    restarted.acknowledge(after)
    assert watcher.poll() == [] and not watcher.is_ready(item)
    touched = new.stat().st_mtime_ns + 1000000000
    os.utime(new, ns=(touched, touched))
    assert watcher.poll() == []
    clock[0] += 30
    assert watcher.poll() == []


def test_no_partial_names_subdirectories_or_links(folder):
    watcher, clock = folder
    watcher.poll()
    for name in ("video.mp4.part", "video.tmp.mkv", ".hidden.mp4", "~saving.mov", "notes.txt"):
        (watcher.source / name).write_bytes(b"sample")
    (watcher.source / "empty.mp4").touch()
    watcher.output.mkdir()
    (watcher.output / "already-transcoded.mp4").write_bytes(b"out")
    try:
        (watcher.source / "alias.mp4").symlink_to(watcher.output / "already-transcoded.mp4")
    except OSError:
        pass  # Creating links can require extra privileges on Windows.
    assert watcher.poll() == []
    (watcher.source / "video.tmp.mkv").rename(watcher.source / "final.mkv")
    assert watcher.poll() == []
    clock[0] += 16
    found, = watcher.poll()
    assert found.path.name == "final.mkv"


def test_revision_changes_with_existing_queue_and_lease_excludes_other_instance(folder):
    watch, clock = folder
    watch.poll()
    path = watch.source / "movie.mkv"
    path.write_bytes(b"first")
    watch.poll()
    clock[0] += 16
    item, = watch.poll()
    other = WatchFolder(watch.database, watch.source, watch.output, settle_seconds=15)
    with watch.lease(item) as acquired:
        assert acquired
        with other.lease(item) as second:
            assert not second
    with other.lease(item) as available_again:
        assert available_again
    path.write_bytes(b"a longer re-recording")
    assert not watch.is_ready(item)
    assert watch.poll() == []
    watch.acknowledge(item)
    with pytest.raises(ValueError, match="改变"):
        watch.reserve_output(item, watch.output / "first.mkv")
    clock[0] += 20
    replacement, = watch.poll()
    assert replacement.key != item.key
    assert replacement.destination is None


def test_disconnected_directory_does_not_forget_baseline_or_pending(folder, tmp_path):
    watch, clock = folder
    (watch.source / "old.mp4").write_bytes(b"old")
    watch.poll()
    (watch.source / "new.mp4").write_bytes(b"new")
    watch.poll()
    detached = tmp_path / "disconnected"
    watch.source.rename(detached)
    with pytest.raises(OSError):
        watch.poll()
    clock[0] += 30
    detached.rename(watch.source)
    item, = watch.poll()
    assert item.path.name == "new.mp4"
    (watch.source / "while-off.mp4").write_bytes(b"skip")
    watch.reset_baseline()
    assert watch.poll() == []
    clock[0] += 30
    assert watch.poll() == []


def test_checks_output_directory_aliases_and_traversal(folder):
    watch, clock = folder
    with pytest.raises(ValueError, match="相同"):
        WatchFolder(watch.database, watch.source, watch.source / ".." / watch.source.name)
    watch.poll()
    (watch.source / "ready.mp4").write_bytes(b"content")
    watch.poll()
    clock[0] += 30
    item, = watch.poll()
    for unsafe in (watch.source / "write.mp4", watch.output / ".." / "write.mp4", watch.output / ".."):
        with pytest.raises(ValueError):
            watch.reserve_output(item, unsafe)


def test_safely_recovers_if_clock_moves_back(folder):
    watch, clock = folder
    watch.poll()
    (watch.source / "capture.ts").write_bytes(b"sample")
    watch.poll()
    clock[0] -= 50
    assert watch.poll() == []
    clock[0] += 16
    assert [item.path.name for item in watch.poll()] == ["capture.ts"]


def test_parallel_jobs_reserve_distinct_outputs_and_keep_prior_reports(folder):
    watch, clock = folder
    watch.poll()
    for name in ("new1.mp4", "new2.mp4"):
        (watch.source / name).write_bytes(b"ready")
    watch.poll()
    clock[0] += 30
    a, b = watch.poll()
    watch.output.mkdir()
    (watch.output / "same.mp4").write_bytes(b"prior output")
    (watch.output / "same_2.mp4.report.json").write_text("{}")
    (watch.output / "same_3_parts").mkdir()
    with watch.lease(a) as first, watch.lease(b) as second:
        assert first and second
        with ThreadPoolExecutor(2) as pool:
            dest = list(pool.map(lambda item: watch.reserve_output(item, watch.output / "same.mp4"), (a, b)))
    assert {p.name for p in dest} == {"same_4.mp4", "same_5.mp4"}


def test_split_outputs_with_matching_stems_and_different_suffixes_cannot_collide(folder):
    watch, clock = folder
    watch.poll()
    for name in ("encode.mp4", "split.mkv"):
        (watch.source / name).write_bytes(b"ready")
    watch.poll()
    clock[0] += 30
    a, b = watch.poll()
    assert watch.reserve_output(a, watch.output / "export.mp4").name == "export.mp4"
    assert watch.reserve_output(b, watch.output / "EXPORT.mkv").name == "EXPORT_2.mkv"


def test_in_place_edit_of_baseline_ignored_but_new_file_at_same_name_is_picked_up(folder):
    watch, clock = folder
    path = watch.source / "existing.mkv"
    path.write_bytes(b"baseline")
    watch.poll()
    path.write_bytes(b"edited yesterday's recording")
    watch.poll()
    clock[0] += 30
    assert watch.poll() == []
    replacement = watch.source / "draft.tmp"
    replacement.write_bytes(b"new recording")
    replacement.replace(path)
    watch.poll()
    clock[0] += 30
    item, = watch.poll()
    assert item.path == path


def test_failure_is_persistent_until_explicit_retry_or_new_revision(folder):
    watch, clock = folder
    watch.poll()
    video = watch.source / "CORRUPT.mp4"
    video.write_bytes(b"bad")
    watch.poll()
    clock[0] += 30
    item, = watch.poll()
    watch.fail(item, "无法读取视频尾部")
    reopened = WatchFolder(watch.database, watch.source, watch.output, settle_seconds=15)
    assert reopened.poll() == []
    assert reopened.failed_items() == [(video, "无法读取视频尾部")]
    reopened.retry_failed()
    assert reopened.failed_items() == [] and reopened.poll() == [item]
    reopened.fail(item, "不可解码")
    video.write_bytes(b"replaced longer")
    assert reopened.poll() == [] and reopened.failed_items() == []
    reopened.fail(item, "stale report")
    clock[0] += 30
    assert reopened.poll()[0].key != item.key


def test_empty_reservation_migrates_when_changing_output(folder, tmp_path):
    watch, clock = folder
    watch.poll()
    (watch.source / "ready.mp4").write_bytes(b"content")
    watch.poll()
    clock[0] += 30
    item, = watch.poll()
    watch.reserve_output(item, watch.output / "one.mp4")
    changed = WatchFolder(watch.database, watch.source, tmp_path / "new-target", settle_seconds=15)
    assert changed.reserve_output(item, changed.output / "two.mp4") == changed.output / "two.mp4"
    changed.output.mkdir()
    (changed.output / "two.mp4").touch()
    with pytest.raises(ValueError, match="原输出位置"):
        watch.reserve_output(item, watch.output / "unexpected.mp4")
