"""Lifetime of scratch work and verified local packages. Only stdlib is required."""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import sys
import tempfile
import time
import uuid


ROOT = Path(__file__).resolve().parents[1]


def _plain(path: Path) -> bool:
    info = path.lstat()
    return not (stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 1024)


def _directory(path: Path) -> Path:
    if path.resolve() != path or (os.path.lexists(path) and not _plain(path)):
        raise ValueError(f"Refusing redirected build directory: {path}")
    path.mkdir(parents=True, exist_ok=True)
    return path


def _lock(handle):
    if os.name == "nt":
        import msvcrt
        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
    else:
        import fcntl
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)


@contextmanager
def _exclusive(path):
    if os.path.lexists(path) and not _plain(path):
        raise ValueError(f"Refusing redirected lock: {path}")
    with path.open("a+b") as handle:
        deadline = time.monotonic() + 120
        while True:
            try:
                _lock(handle)
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"Timed out waiting for {path}")
                time.sleep(0.1)
        yield


def _discard(path: Path):
    if not os.path.lexists(path):
        return
    if path.resolve(strict=True) != path or not _plain(path):
        raise ValueError(f"Refusing redirected cleanup: {path}")
    if path.is_dir():
        # rmtree unlinks nested symlinks and Windows junctions without following them.
        def retry(func, item, error):
            entry = Path(item)
            if os.name != "nt" or not _plain(entry) or entry.stat().st_nlink > 1:
                raise error[1]
            entry.chmod(stat.S_IWRITE)
            func(item)

        shutil.rmtree(path, onerror=retry)
    else:
        path.unlink()


def _reap(runs: Path):
    # A lease is adjacent to its directory so Windows can remove the entire tree
    # while the lock is held. Only the creating process holds an active lease.
    for lease in runs.glob("*.lease"):
        if not re.fullmatch(r"[a-f0-9]{12}", lease.stem) or not _plain(lease) or not lease.is_file():
            continue
        work = runs / lease.stem
        try:
            with lease.open("r+b") as handle:
                try:
                    _lock(handle)
                except OSError:
                    continue
                handle.seek(0)
                if handle.readline(80) != f"FrameShrink run {work.name}\n".encode():
                    continue
                if work.exists() and (not work.is_dir() or (work / ".git").exists()):
                    continue
                _discard(work)
            lease.unlink()
        except (OSError, ValueError) as exc:
            print(f"Deferred cleanup of {work}: {exc}", file=sys.stderr)


@contextmanager
def scratch(label: str, *, base: Path | None = None):
    """Provide one short, private directory and reclaim abandoned runs on entry."""
    parent = Path(base).resolve() if base is not None else ROOT / "test-output"
    runs = _directory(parent / ".runs")
    guard = runs / ".guard"
    work = runs / uuid.uuid4().hex[:12]
    lease = work.with_suffix(".lease")
    with _exclusive(guard):
        _reap(runs)
        work.mkdir()
        handle = lease.open("xb")
        try:
            handle.write(f"FrameShrink run {work.name}\n{label}\n".encode())
            handle.flush()
            _lock(handle)
        except BaseException:
            handle.close()
            work.rmdir()
            lease.unlink()
            raise
    try:
        yield work
    finally:
        handle.close()
        with _exclusive(guard):
            _reap(runs)


def _state() -> Path:
    return _directory(ROOT / "dist" / ".frameshrink-builds")


@contextmanager
def publish_lock():
    with _exclusive(_state() / "publish.lock"):
        _recover_publication()
        yield


def _version(value):
    if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", value):
        raise ValueError(f"Invalid release version: {value}")
    return tuple(map(int, value.split(".")))


def _digest(path: Path, *, nested=False) -> str:
    """A changed or extra file in a portable tree also invalidates its receipt."""
    if path.resolve(strict=True) != path or not _plain(path):
        raise ValueError(f"Redirected artifact: {path}")
    digest = hashlib.sha256()
    if path.is_dir():
        if not nested:
            executable = path / "FrameShrink.exe"
            if path.name != "FrameShrink" or not executable.is_file() or not executable.stat().st_size:
                raise ValueError(f"Missing or empty portable executable: {path}")
        for child in sorted(path.iterdir()):
            digest.update(child.name.encode("utf-8") + b"\0")
            digest.update(_digest(child, nested=True).encode("ascii"))
    elif path.is_file() and (nested or path.stat().st_size):
        with path.open("rb") as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(chunk)
    else:
        raise ValueError(f"Missing or empty artifact: {path}")
    return digest.hexdigest()


def _atomic(path, payload):
    temp = path.with_name("." + path.name + ".new")
    if os.path.lexists(temp):
        if not _plain(temp) or not temp.is_file():
            raise ValueError(temp)
        temp.unlink()
    with temp.open("xb") as stream:
        stream.write(payload)
        stream.flush()
        os.fsync(stream.fileno())
    temp.replace(path)


def _managed_path(relative: str, version: str) -> Path:
    """Never accept arbitrary paths, even in an edited or damaged receipt."""
    _version(version)
    rel = Path(relative)
    if rel.is_absolute() or rel.drive or ".." in rel.parts:
        raise ValueError(relative)
    parent = rel.parent.as_posix()
    if parent == version:
        valid = rel.name in ("FrameShrink", "FrameShrink-LAN.exe")
    elif parent == f"{version}/HarmonyOS":
        valid = rel.name in ("FrameShrink-HarmonyOS-unsigned.hap", "FrameShrink-HarmonyOS-unsigned.hap.sha256")
    elif parent == f"{version}/iOS":
        ipa = f"FrameShrink-{version}-iOS-unsigned.ipa"
        valid = rel.name in (ipa, ipa + ".sha256")
    elif parent == f"{version}/Android":
        valid = re.fullmatch(rf"FrameShrink-{re.escape(version)}-android-[a-z-]+\.apk(?:\.sha256)?", rel.name)
    elif parent == "installers" and re.fullmatch(
        rf"FrameShrink-{re.escape(version)}-(?:macOS-(?:arm64|x86_64)\.dmg|Linux-x86_64\.(?:AppImage|flatpak))(?:\.sha256)?", rel.name
    ):
        valid = True
    elif parent == "installers" and rel.name in {
        f"FrameShrink-{version}-Windows-Setup.exe", f"FrameShrink-{version}-Windows-Setup.exe.sha256"
    }:
        valid = True
    elif parent in ("installers", "source", f"{version}/installers"):
        valid = re.fullmatch(rf"[Ff]rame[Ss]hrink[-_]{re.escape(version)}[-_][a-zA-Z0-9_.-]+\.(?:whl|zip|dmg|deb|zip\.sha256)", rel.name)
    else:
        valid = False
    path = ROOT / "dist" / rel
    if not valid or path.resolve() != path:
        raise ValueError(f"Unexpected package location: {relative}")
    return path


def _intact(version, files):
    try:
        return bool(files) and all(_digest(_managed_path(name, version)) == digest for name, digest in files.items())
    except (ValueError, OSError):
        return False


def _receipt(family):
    if not re.fullmatch(r"[a-z0-9-]+", family):
        raise ValueError(family)
    return _state() / (family + ".json")


def _read(path):
    if not path.exists():
        return {}
    if not _plain(path):
        raise ValueError(path)
    history = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(history, dict) or not all(isinstance(row, dict) for row in history.values()):
        raise ValueError(f"Damaged release history: {path}")
    for version in history:
        _version(version)
    return history


def _save(path, obj):
    _atomic(path, json.dumps(obj, sort_keys=True, indent=2).encode("utf-8"))


def _retire(version, files):
    # A busy Windows executable must not leave a half-deleted application.
    # Move the complete group out of the published tree before deleting it.
    with scratch("retire", base=_state()) as trash:
        moved = []
        try:
            for name in files:
                path = _managed_path(name, version)
                target = trash / path.name
                path.rename(target)
                moved.append((path, target))
        except BaseException:
            for path, target in reversed(moved):
                target.rename(path)
            raise
        for path, _ in moved:
            parent = path.parent
            while parent != ROOT / "dist" and parent.exists() and not any(parent.iterdir()):
                parent.rmdir()
                parent = parent.parent


def _prune(receipt, history):
    # Keep the newest two intact releases of this specific package type.
    valid = [v for v in sorted(history, key=_version, reverse=True) if _intact(v, history[v])]
    if receipt.stem == "windows-portable":
        # Move the launcher off the obsolete version before retiring its files.
        _atomic(_state() / "portable.txt", "".join(v + "\r\n" for v in valid[:2]).encode("ascii"))
    for version in valid[2:]:
        try:
            _retire(version, history[version])
            del history[version]
        except OSError as exc:
            print(f"Deferred removal of {version}: {exc}", file=sys.stderr)
    _save(receipt, history)


def _recover_publication():
    """Resolve a process kill between file swaps. The atomic receipt is the commit point."""
    journal = _state() / "publish.pending"
    if not journal.exists():
        return
    if not _plain(journal):
        raise ValueError(journal)
    info = json.loads(journal.read_text("utf-8"))
    version, files, prior = info["version"], info["files"], info["prior"]
    if not re.fullmatch(r"swap-[a-f0-9]{12}", info["folder"]):
        raise ValueError(journal)
    folder = _state() / info["folder"]
    if folder.resolve() != folder or (folder.exists() and not _plain(folder)):
        raise ValueError(folder)
    receipt = _receipt(info["family"])
    history = _read(receipt)
    committed = history.get(version) == files and _intact(version, files)
    for name, digest in files.items():
        dest = _managed_path(name, version)
        saved = folder / dest.name
        if saved.exists() and _digest(saved) != prior.get(name):
            raise ValueError(f"Preserving changed backup: {saved}")
        if committed:
            continue
        if name in prior and not saved.exists():
            # This entry was never swapped or has already been restored.
            if not dest.exists() or _digest(dest) != prior[name]:
                raise ValueError(f"Check interrupted build: {dest}")
            continue
        if dest.exists():
            if _digest(dest) != digest:
                raise ValueError(f"Preserving changed package: {dest}")
            dest.rename(folder / ("undo-" + dest.name))
        if saved.exists():
            saved.rename(dest)
    if committed:
        _prune(receipt, history)
    if folder.exists():
        with scratch("retired backups", base=_state()) as trash:
            folder.rename(trash / "swap")
    journal.unlink()


def _publish_managed(staged, receipt, version, files, prior, history):
    # Never let a transient working directory own the sole copy of a good build.
    folder = _state() / ("swap-" + uuid.uuid4().hex[:12])
    journal = _state() / "publish.pending"
    info = dict(folder=folder.name, family=receipt.stem, version=version, files=files, prior=prior)
    _atomic(journal, json.dumps(info).encode())
    try:
        folder.mkdir()
        for src, name in zip(staged, files):
            dest = _managed_path(name, version)
            pending = folder / ("new-" + dest.name)
            if src.is_dir():
                src.rename(pending)
            else:
                shutil.copy2(src, pending)
            if name in prior:
                dest.rename(folder / dest.name)
            pending.rename(dest)
        if not _intact(version, files):
            raise OSError("Published package verification failed")
        history[version] = files
        _save(receipt, history)
    finally:
        _recover_publication()


def register_verified(paths: list[Path], *, family: str, version: str):
    """Adopt a checked legacy package explicitly. No discovery by loose glob."""
    with publish_lock():
        receipt = _receipt(family)
        history = _read(receipt)
        files = {p.relative_to(ROOT / "dist").as_posix(): _digest(p) for p in paths}
        if not _intact(version, files):
            raise ValueError(f"Invalid existing release: {version}")
        history[version] = files
        _prune(receipt, history)


def _copy_custom(staged, paths):
    """An explicit output directory has no managed release history."""
    with tempfile.TemporaryDirectory(prefix=".frameshrink-copy-", dir=paths[0].parent) as temp:
        backup = Path(temp)
        installed = []
        try:
            for src, dest in zip(staged, paths):
                pending = backup / ("new-" + dest.name)
                if src.is_dir():
                    src.rename(pending)
                else:
                    shutil.copy2(src, pending)
                if os.path.lexists(dest):
                    if not _plain(dest) or dest.is_dir() != pending.is_dir():
                        raise ValueError(f"Unexpected file destination: {dest}")
                    dest.replace(backup / dest.name)
                installed.append(dest)
                pending.replace(dest)
        except BaseException:
            for dest in reversed(installed):
                original = backup / dest.name
                if dest.is_dir():
                    _discard(dest)
                if original.exists():
                    original.replace(dest)
                else:
                    dest.unlink(missing_ok=True)
            raise


def publish_files(staged_files: list[Path], destination: Path, *, family: str,
                  version: str, managed: bool = True) -> list[Path]:
    """Publish already checked files. Only default output locations rotate."""
    _version(version)
    paths = [destination / file.name for file in staged_files]
    if not paths or len(set(paths)) != len(paths):
        raise ValueError("Expected a nonempty set of distinct artifacts")
    expected = {p: _digest(src) for p, src in zip(paths, staged_files)}
    if not managed:
        destination.mkdir(exist_ok=True, parents=True)
        _copy_custom(staged_files, paths)
        return paths
    with publish_lock():
        receipt = _receipt(family)
        history = _read(receipt)
        files = {p.relative_to(ROOT / "dist").as_posix(): digest for p, digest in expected.items()}
        for name in files:
            _managed_path(name, version)
        _directory(destination)
        old = history.get(version, {})
        replaced = {name: value for name, value in old.items() if name not in files}
        newer = [v for v in history if _version(v) > _version(version) and _intact(v, history[v])]
        if len(newer) >= 2:
            raise ValueError(f"Two newer verified releases already exist for {family}")
        prior = {}
        for name in files:
            path = _managed_path(name, version)
            if path.exists():
                prior[name] = _digest(path)
                if prior[name] != old.get(name, files[name]):
                    raise ValueError(f"Preserving unrecognized or modified package: {path}")

        _publish_managed(staged_files, receipt, version, files, prior, history)
        if _intact(version, replaced):
            for name in replaced:
                _discard(_managed_path(name, version))
    return paths
