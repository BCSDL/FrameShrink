"""Discover finished recordings and keep their queue across desktop restarts."""
from __future__ import annotations

from contextlib import closing, contextmanager
from dataclasses import dataclass
from functools import lru_cache
import hashlib
import os
from pathlib import Path
import sqlite3
import stat
import subprocess
import sys
import time

from .checkpoint import _lock
from .journal import log_directory


VIDEO_EXTENSIONS = frozenset({
    ".mkv", ".mp4", ".mov", ".m4v", ".webm", ".avi", ".ts", ".m2ts",
    ".mts", ".mpg", ".mpeg", ".m2v", ".vob", ".flv", ".wmv", ".asf", ".mxf",
    ".3gp", ".3g2", ".ogv", ".mjpeg", ".mj2", ".hevc", ".h264", ".h265",
})
_TEMP_SUFFIXES = (".part", ".partial", ".tmp", ".temp", ".crdownload", ".download")


def watch_database_path() -> Path:
    return log_directory().parent / "watch-folders.sqlite3"


def _canonical(path: Path) -> str:
    return os.path.normcase(str(path.resolve()))


def _signature(info: os.stat_result) -> str:
    # Keep inode/device numbers as text: not every filesystem uses signed 64-bit IDs.
    return f"{info.st_dev}:{info.st_ino}:{info.st_size}:{info.st_mtime_ns}"


def _regular(info: os.stat_result) -> bool:
    return stat.S_ISREG(info.st_mode) and not (
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


@lru_cache(maxsize=1)
def _win_file_functions():
    import ctypes
    from ctypes import wintypes
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    create = kernel.CreateFileW
    create.restype = wintypes.HANDLE
    create.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                       wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE)
    close = kernel.CloseHandle
    close.argtypes = (wintypes.HANDLE,)
    close.restype = wintypes.BOOL
    return create, close, ctypes.c_void_p(-1).value


def _check_writers(paths: list[Path]) -> set[Path]:
    """Check mature candidates in a batch. Reads by players need not delay encoding."""
    if not paths:
        return set()
    if os.name == "nt":
        create, close, invalid = _win_file_functions()
        ready = set()
        for path in paths:
            # Read permission; share READ and DELETE, but not WRITE. Even a
            # recorder that permits other writers must close its writing handle.
            handle = create(str(path), 0x80000000, 0x1 | 0x4, None, 3, 0x80, None)
            if handle != invalid:
                close(handle)
                ready.add(path)
        return ready
    if sys.platform == "darwin":
        # macOS includes lsof. Request just file access modes and names. A short
        # batch avoids ARG_MAX and names are NUL separated (filenames can have LF).
        ready = set()
        for offset in range(0, len(paths), 64):
            batch = paths[offset:offset+64]
            try:
                result = subprocess.run(
                    ["/usr/sbin/lsof", "-nP", "-F0fan", "--", *map(str, batch)],
                    capture_output=True, timeout=5, check=False,
                )
            except (OSError, subprocess.TimeoutExpired):
                continue
            if result.returncode not in (0, 1) or result.stderr.strip():
                continue
            blocked = set()
            mode = b""
            for field in result.stdout.split(b"\0"):
                field = field.lstrip(b"\n")
                if field.startswith(b"f"):
                    mode = b""
                elif field.startswith(b"a"):
                    mode = field[1:]
                elif field.startswith(b"n") and mode != b"r":
                    blocked.add(Path(os.fsdecode(field[1:])))
            ready.update(set(batch) - blocked)
        return ready
    if sys.platform.startswith("linux"):
        import psutil
        by_name = {str(path): path for path in paths}
        for process in psutil.process_iter():
            try:
                handles = process.open_files()
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
            for handle in handles:
                if getattr(handle, "mode", None) != "r":
                    by_name.pop(handle.path, None)
        return set(by_name.values())
    return set(paths)


@dataclass(frozen=True)
class WatchItem:
    path: Path
    key: str
    signature: str
    destination: Path | None


class WatchFolder:
    """Polling is nonrecursive. Call poll() once on enable to take the baseline."""

    def __init__(self, database: Path, source: Path, output: Path, *, settle_seconds: float = 30):
        self.database = Path(database).expanduser().resolve()
        self.source = Path(source).expanduser().resolve()
        self.output = Path(output).expanduser().resolve()
        if self.source == self.output:
            raise ValueError("输出目录与监视目录相同。请选择子目录或其他位置。")
        if settle_seconds < 0:
            raise ValueError("文件稳定时间不能为负数")
        self.settle_seconds = settle_seconds
        self._source_id = _canonical(self.source)
        self.database.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS watched_roots (source TEXT PRIMARY KEY);
                CREATE TABLE IF NOT EXISTS watched_files (
                    source TEXT NOT NULL, name TEXT NOT NULL, signature TEXT NOT NULL,
                    state TEXT NOT NULL, stable_since REAL NOT NULL, destination TEXT,
                    PRIMARY KEY (source, name)
                );
                CREATE INDEX IF NOT EXISTS watch_destinations ON watched_files(destination);
                CREATE TABLE IF NOT EXISTS watch_failures (
                    source TEXT NOT NULL, name TEXT NOT NULL, signature TEXT NOT NULL,
                    path TEXT NOT NULL, reason TEXT NOT NULL, PRIMARY KEY (source, name)
                );
            """)

    @contextmanager
    def _connect(self):
        # A worker may call this from a different thread after a modal dialog closes.
        with closing(sqlite3.connect(self.database, timeout=5)) as db, db:
            yield db

    def reset_baseline(self) -> None:
        """Explicit new monitoring session. The next poll ignores current files."""
        with self._connect() as db:
            db.execute("DELETE FROM watched_files WHERE source=?", (self._source_id,))
            db.execute("DELETE FROM watch_failures WHERE source=?", (self._source_id,))
            db.execute("DELETE FROM watched_roots WHERE source=?", (self._source_id,))

    def _entries(self) -> dict[str, tuple[Path, os.stat_result]]:
        result = {}
        # A failed directory read must not turn a disconnected disk into an empty baseline.
        with os.scandir(self.source) as entries:
            for entry in entries:
                name = entry.name
                path = self.source / name
                if (name.startswith((".", "~")) or path.suffix.lower() not in VIDEO_EXTENSIONS
                        or path.stem.lower().endswith(_TEMP_SUFFIXES)):
                    continue
                try:
                    # DirEntry.stat() may report st_ino=0 on Windows while Path.stat()
                    # reports the true file ID. Use the same query for all checks.
                    info = path.lstat()
                except FileNotFoundError:
                    continue
                if _regular(info):
                    result[os.path.normcase(name)] = (path, info)
        return result

    def _item(self, path: Path, signature: str, destination: str | None) -> WatchItem:
        key = hashlib.sha256(os.fsencode(os.path.normcase(str(path))) + b"\0" + signature.encode()).hexdigest()
        return WatchItem(path, key, signature, Path(destination) if destination else None)

    def poll(self) -> list[WatchItem]:
        entries = self._entries()
        now = time.time()
        mature = []
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            initial = db.execute("INSERT OR IGNORE INTO watched_roots VALUES (?)", (self._source_id,)).rowcount == 1
            rows = db.execute("SELECT name, signature, state, stable_since, destination FROM watched_files "
                              "WHERE source=?", (self._source_id,))
            known = {name: (sig, state, since, dest) for name, sig, state, since, dest in rows}
            for name, (path, info) in entries.items():
                sig = _signature(info)
                old = known.get(name)
                if old is None or old[0] != sig:
                    state = "baseline" if initial else "pending"
                    if old:
                        if old[1] == "baseline" and old[0].rsplit(":", 2)[0] == sig.rsplit(":", 2)[0]:
                            # Even finishing an old recording is not a new arrival.
                            state = "baseline"
                        elif old[1] == "done" and old[0].rsplit(":", 1)[0] == sig.rsplit(":", 1)[0]:
                            # Players/tagging tools can update a completed file's mtime.
                            state = "done"
                    db.execute("INSERT OR REPLACE INTO watched_files VALUES (?, ?, ?, ?, ?, NULL)",
                               (self._source_id, name, sig, state, now))
                elif old[1] == "pending" and info.st_size > 0:
                    if now < old[2]:
                        db.execute("UPDATE watched_files SET stable_since=? WHERE source=? AND name=?",
                                   (now, self._source_id, name))
                    elif now - old[2] >= self.settle_seconds:
                        mature.append(self._item(path, sig, old[3]))
        ready = _check_writers([item.path for item in mature])
        # Recordings can close or be replaced while checking the rest of the directory.
        return sorted((item for item in mature if item.path in ready and self._matches_file(item)),
                      key=lambda item: (entries[os.path.normcase(item.path.name)][1].st_mtime_ns, str(item.path)))

    def _matches_file(self, item: WatchItem) -> bool:
        if item.path.parent != self.source:
            return False
        try:
            info = item.path.lstat()
            return _regular(info) and info.st_size > 0 and _signature(info) == item.signature
        except OSError:
            return False

    def _where(self, item: WatchItem) -> tuple[str, str, str]:
        return self._source_id, os.path.normcase(item.path.name), item.signature

    def is_ready(self, item: WatchItem) -> bool:
        if not self._matches_file(item) or item.path not in _check_writers([item.path]):
            return False
        with self._connect() as db:
            row = db.execute("SELECT stable_since FROM watched_files WHERE source=? AND name=? AND signature=? "
                             "AND state='pending'", self._where(item)).fetchone()
        return row is not None and time.time() - row[0] >= self.settle_seconds

    @contextmanager
    def lease(self, item: WatchItem):
        """Admit one worker per revision across instances; the OS releases locks on exit."""
        file_id = self._item(item.path, item.signature, None).key
        directory = self.database.parent / (self.database.name + ".locks")
        directory.mkdir(exist_ok=True)
        lock_path = directory / file_id
        with lock_path.open("a+b") as stream:
            try:
                _lock(stream)
            except OSError:
                yield False
                return
            yield self.is_ready(item)

    def reserve_output(self, item: WatchItem, candidate: Path) -> Path:
        target = Path(candidate).expanduser()
        if target.parent.resolve() != self.output or target.is_symlink() or target.name in ("", ".", ".."):
            raise ValueError("监视任务的目标必须位于配置的输出目录内")
        target = self.output / target.name
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT destination FROM watched_files WHERE source=? AND name=? AND signature=? "
                             "AND state='pending'", self._where(item)).fetchone()
            if row is None:
                raise ValueError("原视频已改变或已处理，请重新扫描")
            from .splitter import destination_folder
            if row[0]:
                saved = Path(row[0])
                if saved.is_symlink():
                    raise ValueError("原任务的输出路径已变成符号链接")
                if saved.parent == self.output:
                    return saved
                if (os.path.lexists(saved) or os.path.lexists(saved.with_name(saved.name + ".report.json"))
                        or os.path.lexists(destination_folder(saved))):
                    raise ValueError("原输出位置已有任务文件，请先核实其交付状态")
            # The database transaction serializes manual-name collisions between watch
            # workers before either starts writing a temporary media file.
            base = target
            index = 2
            # Split destinations use the stem, regardless of container suffix.
            # Case-folding also protects default case-insensitive macOS volumes.
            def reservation_key(path):
                return str(Path(path).with_suffix("")).casefold()

            others = {reservation_key(row[0]) for row in db.execute(
                "SELECT destination FROM watched_files WHERE destination IS NOT NULL")}
            while (reservation_key(target) in others or os.path.lexists(target)
                   or os.path.lexists(target.with_name(target.name + ".report.json"))
                   or os.path.lexists(destination_folder(target))):
                target = base.with_name(f"{base.stem}_{index}{base.suffix}")
                index += 1
            db.execute("UPDATE watched_files SET destination=? WHERE source=? AND name=? AND signature=?",
                       (str(target), *self._where(item)))
        return target

    def acknowledge(self, item: WatchItem) -> None:
        with self._connect() as db:
            db.execute("UPDATE watched_files SET state='done' WHERE source=? AND name=? AND signature=?",
                       self._where(item))

    def fail(self, item: WatchItem, reason: str) -> None:
        if not self.is_ready(item):
            return
        with self._connect() as db:
            updated = db.execute("UPDATE watched_files SET state='failed' WHERE source=? AND name=? AND signature=? "
                                 "AND state='pending'", self._where(item)).rowcount
            if updated:
                db.execute("INSERT OR REPLACE INTO watch_failures VALUES (?, ?, ?, ?, ?)",
                           (*self._where(item), str(item.path), str(reason)))

    def failed_items(self) -> list[tuple[Path, str]]:
        with self._connect() as db:
            rows = db.execute("SELECT path, reason FROM watched_files JOIN watch_failures "
                              "USING(source, name, signature) WHERE source=? AND state='failed' ORDER BY name",
                              (self._source_id,))
            return [(Path(path), reason) for path, reason in rows]

    def retry_failed(self) -> None:
        with self._connect() as db:
            db.execute("UPDATE watched_files SET state='pending' WHERE source=? AND state='failed'", (self._source_id,))
            db.execute("DELETE FROM watch_failures WHERE source=?", (self._source_id,))
