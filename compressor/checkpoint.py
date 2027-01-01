"""Durable, per-output storage for independently completed video segments."""
from __future__ import annotations

import dataclasses
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import shutil
import sys
import uuid


def _json_bytes(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")


def _hash(path, cancel=None, progress=None):
    from .engine import _check_cancel
    digest = hashlib.sha256()
    buffer = bytearray(4 * 1024 * 1024)
    total = path.stat().st_size
    read, last = 0, -1
    with path.open("rb", buffering=0) as stream:
        while size := stream.readinto(buffer):
            _check_cancel(cancel)
            digest.update(memoryview(buffer)[:size])
            read += size
            percent = int(read * 100 / max(1, total))
            if progress and percent >= last + 5:
                progress(0., f"正在核对断点源文件指纹 · {percent}%")
                last = percent
    return digest.hexdigest()


def _windows_move(source, target, replace):
    # os.replace does not request a write-through rename on Windows.
    import ctypes
    from ctypes import wintypes
    move = ctypes.WinDLL("kernel32", use_last_error=True).MoveFileExW
    move.argtypes = (wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD)
    move.restype = wintypes.BOOL
    def long_path(path):
        name = str(Path(path).resolve())
        if name.startswith("\\\\?\\"):
            return name
        return "\\\\?\\UNC\\" + name[2:] if name.startswith("\\\\") else "\\\\?\\" + name

    if not move(long_path(source), long_path(target), 0x8 | int(replace)):
        raise ctypes.WinError(ctypes.get_last_error())


def _replace(source, target):
    if os.name == "nt":
        _windows_move(source, target, True)
    else:
        os.replace(source, target)
        _sync_dir(target.parent)


def _sync_dir(path):
    if os.name != "nt":
        fd = os.open(path, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def _mkdir(path):
    if not path.exists():
        path.mkdir(exist_ok=True)
        _sync_dir(path.parent)


def _atomic_json(path, data):
    temp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        with temp.open("xb") as stream:
            stream.write(_json_bytes(data))
            stream.flush()
            os.fsync(stream.fileno())
        _replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def _lock(stream):
    if os.name == "nt":
        import msvcrt
        stream.seek(0)
        msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
    else:
        import fcntl
        fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)


def _read_json(path):
    try:
        with path.open("rb") as stream:
            data = json.load(stream)
        return data if isinstance(data, dict) else {}
    except (FileNotFoundError, ValueError, UnicodeError):
        return {}


def publish_exclusive_file(temp, target):
    """Commit a synced file atomically on the same volume without clobbering."""
    if os.name == "nt":
        _windows_move(temp, target, False)
        return
    try:
        os.link(temp, target)
    except FileExistsError:
        raise
    except OSError:
        # Linux FAT/exFAT may support rename-noreplace without hard links.
        import ctypes
        libc = ctypes.CDLL(None, use_errno=True)
        args = (os.fsencode(temp), os.fsencode(target))
        if sys.platform.startswith("linux") and hasattr(libc, "renameat2"):
            result = libc.renameat2(-100, args[0], -100, args[1], 1)
        elif sys.platform == "darwin" and hasattr(libc, "renamex_np"):
            result = libc.renamex_np(*args, 4)
        else:
            raise
        if result:
            err = ctypes.get_errno()
            raise OSError(err, os.strerror(err), str(target))
    else:
        temp.unlink()
    _sync_dir(target.parent)


def _group(output):
    key = hashlib.sha256(os.path.normcase(str(output)).encode("utf-8")).hexdigest()[:32]
    return output.parent / ".frameshrink-checkpoints" / key


@contextmanager
def _locked_group(group):
    # Keep the inode between runs. Unlinking a lock file can create two
    # independently lockable files for the same path on POSIX.
    with (group / "job.lock").open("a+b") as stream:
        try:
            _lock(stream)
        except OSError as exc:
            raise RuntimeError("另一个进程正在使用这个输出的断点，请等待或更换输出名。") from exc
        yield


def _file_id(stat):
    return [stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns]


def _same_file_id(stat, identity):
    return bool(stat.st_ino and _file_id(stat) == identity)


def _report_path(output):
    return output.with_name(output.name + ".report.json")


def _write_report(directory, output, report):
    temp = directory / ("report-" + uuid.uuid4().hex + ".tmp")
    try:
        with temp.open("x", encoding="utf-8") as stream:
            json.dump(report, stream, ensure_ascii=False, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        publish_exclusive_file(temp, _report_path(output))
    finally:
        temp.unlink(missing_ok=True)


def _publication_checksum(data):
    # Report dictionaries include integer stream and segment keys. JSON
    # turns these into strings during storage; hash their on-disk form.
    return hashlib.sha256(_json_bytes(json.loads(_json_bytes(data)))).hexdigest()


def _write_pending(group, data):
    _atomic_json(group / "publication.json", dict(data, checksum=_publication_checksum(data)))


def _write_completed(group, output, pending):
    report_path = _report_path(output)
    # Bind the receipt to the report our transaction actually wrote. A
    # concurrent replacement of an output or report is never acknowledged.
    raw = report_path.read_bytes()
    if _publication_checksum(json.loads(raw)) != _publication_checksum(pending["report"]):
        raise RuntimeError("已发布的报告发生变化，已保留原有断点记录。")
    if pending["published_id"] != _file_id(output.stat()):
        raise RuntimeError("已发布的成品发生变化，已保留原有断点记录。")
    data = {"source_sha256": pending["source_sha256"], "published_id": pending["published_id"],
            "candidate_sha256": pending.get("candidate_sha256"), "report_sha256": hashlib.sha256(raw).hexdigest()}
    _atomic_json(group / "completed.json", dict(data, checksum=_publication_checksum(data)))


def has_pending_publication(output):
    output = Path(output).resolve()
    group = _group(output)
    return output.is_file() and ((group / "publication.json").is_file() or
                                 ((group / "completed.json").is_file() and _report_path(output).is_file()))


def _completed_result(output, report):
    return {"path": str(output), "size": report["bytes"], "target_bytes": report["target_bytes"],
            "report_path": str(_report_path(output)), "warnings": report.get("recovered_warnings", []),
            "checks": report["checks"], "validation_mode": report["validation_mode"],
            "frames_verified": report["frames_verified"], "packets_verified": report["packets_verified"],
            "log_path": report.get("log_path")}


def recover_publication(plan, output, cancel=None, progress=None):
    """Finish an interrupted media+report publication, without re-encoding."""
    from .engine import _check_cancel
    output = Path(output).resolve()
    if not has_pending_publication(output):
        return None
    group = _group(output)
    with _locked_group(group):
        marker = group / "publication.json"
        completed = not marker.is_file()
        pending = _read_json(group / "completed.json" if completed else marker)
        checksum = pending.pop("checksum", None)
        if not checksum or _publication_checksum(pending) != checksum:
            return None
        if completed:
            raw = _report_path(output).read_bytes()
            if hashlib.sha256(raw).hexdigest() != pending["report_sha256"]:
                return None
            report = json.loads(raw)
        else:
            report = pending["report"]
        if (Path(report["source"]).resolve() != Path(plan.info.path).resolve()
                or Path(report["output"]).resolve() != output):
            return None
        settings, recorded = dataclasses.asdict(plan.settings), dict(report["settings"])
        # Earlier compression reports predate the optional processing controls.
        for key in ("orientation_rotation", "orientation_mirror", "orientation_method"):
            settings.pop(key, None)
            recorded.pop(key, None)
        for key, default in (("speed_enabled", False), ("speed_factor", "1"), ("speed_max_fps", ""), ("speed_change_pitch", False)):
            recorded.setdefault(key, default)
        recorded.setdefault("below_limit", "copy")
        recorded.setdefault("scene_budget", False)
        recorded.setdefault("speed_audio_engine", "atempo")
        recorded.setdefault("resize_engine", "lanczos")
        settings.pop("resource_percent", None)
        recorded.pop("resource_percent", None)
        if settings != recorded or plan.target_bytes != report.get("target_bytes"):
            return None
        _check_cancel(cancel)
        source = Path(plan.info.path)
        before = source.stat()
        if _hash(source, cancel, progress) != pending["source_sha256"] or _file_id(before) != _file_id(source.stat()):
            return None
        actual = output.stat()
        if actual.st_size != report["bytes"]:
            return None
        if completed:
            if not _same_file_id(actual, pending["published_id"]):
                if actual.st_ino or not pending["candidate_sha256"] or _hash(output, cancel) != pending["candidate_sha256"]:
                    return None
            if _file_id(actual) != _file_id(output.stat()):
                return None
            if progress:
                progress(1., "已核对上次交付的成品和完整报告，此任务已完成。")
            return _completed_result(output, report)
        signature = pending["signature"]
        if len(signature) != 64 or any(c not in "0123456789abcdef" for c in signature):
            return None
        directory = group / signature
        candidate = (directory / pending["candidate"]).resolve()
        if not candidate.is_relative_to(directory.resolve()):
            return None
        identity_matches = (_same_file_id(actual, pending.get("published_id"))
                            or _same_file_id(actual, pending["candidate_id"]))
        if not candidate.exists() and pending.get("candidate_sha256"):
            if _hash(output, cancel) != pending["candidate_sha256"]:
                return None
            method = "rename"
        elif identity_matches:
            method = "hardlink" if candidate.exists() else "rename"
        elif candidate.is_file():
            # On filesystems without hard links compare all bytes of the
            # interrupted copy with its verified original before adopting it.
            with candidate.open("rb") as expected, output.open("rb") as result:
                while True:
                    _check_cancel(cancel)
                    block = expected.read(4 * 1024 * 1024)
                    if block != result.read(4 * 1024 * 1024):
                        return None
                    if not block:
                        break
            method = "copy"
        else:
            return None
        if _file_id(actual) != _file_id(output.stat()):
            return None
        report.setdefault("publication", method)
        _check_cancel(cancel)
        report_path = _report_path(output)
        if report_path.exists():
            if _read_json(report_path) != report:
                raise FileExistsError(f"现有报告与断点记录不同，已保留文件：{report_path}")
        else:
            _write_report(group, output, report)
        # Save the actual result before cleanup so recovery is itself restartable.
        pending.update(report=report, published_id=_file_id(actual))
        _write_pending(group, pending)
        _write_completed(group, output, pending)
        shutil.rmtree(directory, ignore_errors=True)
        marker.unlink()
        _sync_dir(group)
        if progress:
            progress(1., "已核对源文件和已交付成品，并恢复校验报告。")
        return _completed_result(output, report)


class Checkpoint:
    """The OS releases the kernel lock when the process dies, including on reboot."""

    def __init__(self, plan, output, configuration, cancel, progress):
        self.plan = plan
        self.output = Path(output).resolve()
        self.config = configuration
        self.cancel = cancel
        self.progress = progress
        self.directory = None
        self.workdir = None
        self._guard = None
        self._finished = False

    @classmethod
    def for_job(cls, plan, output, configuration, cancel=None, progress=None):
        return cls(plan, output, configuration, cancel, progress)

    def _signature(self):
        from . import engine
        source = Path(self.plan.info.path).resolve()
        before = source.stat()
        self.source_digest = _hash(source, self.cancel, self.progress)
        after = source.stat()
        if (before.st_size, before.st_mtime_ns, before.st_ino) != (after.st_size, after.st_mtime_ns, after.st_ino):
            raise RuntimeError("计算断点指纹期间源文件发生变化，请重新分析。")
        devices = []
        for encoder, pixel, device in self.config["devices"]:
            devices.append({
                "encoder": encoder, "pixel": pixel, "device": {
                    k: device[k] for k in ("kind", "name", "index", "uuid", "render_node", "decode_pipeline",
                                            "nvenc_split", "bounded_vbr") if k in device},
                "command": engine.build_command(self.plan, None, encoder, pixel, device,
                                                self.plan.video_bitrate, preflight=True),
            })
        tools = {name: _hash(Path(engine._tool(name)).resolve(strict=True), self.cancel) for name in ("ffmpeg", "ffprobe")}
        settings = dataclasses.asdict(self.plan.settings)
        settings.pop("below_limit", None)
        if not settings["scene_budget"]:
            settings.pop("scene_budget")
        if settings["resize_engine"] == "lanczos" or not (settings["width"] or settings["height"]):
            settings.pop("resize_engine")
        settings.pop("speed_audio_engine")
        # Scheduling and validation controls may change between invocations
        # without changing a video's encoded packets.
        # The speed pipeline has its own staging and never creates these checkpoints.
        # Exclude its unused controls so an old compression cache keeps its identity.
        for key in ("resource_percent", "validation_mode", "speed_enabled", "speed_factor", "speed_max_fps",
                    "speed_change_pitch", "orientation_rotation", "orientation_mirror", "orientation_method"):
            settings.pop(key, None)
        # Bump schema whenever segment encoding, boundaries or receipt semantics change.
        data = {"schema": 1, "source": os.path.normcase(str(source)), "size": before.st_size,
                "sha256": self.source_digest, "tools": tools, "devices": devices, "segments": self.config["segments"],
                "settings": settings, "audio": self.plan.audio_actions,
                "codec": self.plan.video_codec, "suffix": self.plan.output_suffix, "target": self.plan.target_bytes}
        # 0.2.15 embedded the absolute executable path. First try that exact
        # signature so existing receipts remain valid on in-place upgrades.
        group = _group(self.output)
        legacy = hashlib.sha256(_json_bytes(data)).hexdigest()
        if (group / legacy).is_dir():
            return legacy
        # A new portable directory or AppImage mount changes argv[0] only.
        # Keep the executable digests, encoder arguments and device identity.
        for device in devices:
            device["command"][0] = "ffmpeg"
        binary = Path(engine._tool("ffmpeg")).resolve()
        if binary.name.lower() == "ffmpeg.exe":
            for library in sorted(binary.parent.glob("av*.dll")):
                tools[library.name] = _hash(library, self.cancel)
        data["schema"] = 2
        return hashlib.sha256(_json_bytes(data)).hexdigest()

    def __enter__(self):
        group = _group(self.output)
        _mkdir(group.parent)
        _mkdir(group)
        self._guard = _locked_group(group)
        self._guard.__enter__()
        try:
            if self.output.exists():
                raise FileExistsError(f"输出文件已存在：{self.output}")
            self.signature = self._signature()
            self.directory = group / self.signature
            _mkdir(self.directory)
            self._state_path = self.directory / "fit.json"
            self._state = _read_json(self._state_path)
            for old in self.directory.glob("work-*"):
                if old.is_dir():
                    shutil.rmtree(old, ignore_errors=True)
            self.workdir = self.directory / ("work-" + uuid.uuid4().hex)
            self.workdir.mkdir()
            return self
        except BaseException:
            self._guard.__exit__(*sys.exc_info())
            raise

    @property
    def calibration(self):
        return self._state.get("calibration")

    def save_calibration(self, calibration):
        self._state["calibration"] = calibration
        _atomic_json(self._state_path, self._state)

    def initial_bitrate(self, proposed):
        return self._save_rate("initial", proposed)

    def fit_bitrate(self, attempt, proposed, audio_actions):
        audio = [(a.get("index"), a.get("codec"), a.get("bitrate")) for a in audio_actions]
        key = hashlib.sha256(_json_bytes(audio)).hexdigest()[:20]
        return self._save_rate(f"attempt-{attempt}-{key}", proposed)

    def _save_rate(self, key, proposed):
        saved = self._state.get(key)
        if type(saved) is int and saved >= 0:
            return saved
        self._state[key] = int(proposed)
        _atomic_json(self._state_path, self._state)
        return int(proposed)

    def rate_directory(self, bitrate):
        directory = self.directory / f"rate-{int(bitrate)}"
        _mkdir(directory)
        return directory

    def lookup(self, directory, index, frames, devices):
        path = directory / f"segment-{index}.mkv"
        receipt = _read_json(path.with_suffix(".json"))
        checksum = receipt.pop("receipt_hash", None)
        if (not checksum or hashlib.sha256(_json_bytes(receipt)).hexdigest() != checksum
                or receipt.get("signature") != self.signature or receipt.get("bucket") != directory.name
                or receipt.get("index") != index or receipt.get("frames") != frames
                or receipt.get("device") not in devices):
            return None
        try:
            if path.stat().st_size != receipt["bytes"] or _hash(path, self.cancel) != receipt["sha256"]:
                return None
        except FileNotFoundError:
            return None
        return path, receipt

    def seal(self, temp, directory, index, frames, rate, device):
        path = directory / f"segment-{index}.mkv"
        with temp.open("r+b") as stream:
            os.fsync(stream.fileno())
        receipt = {"signature": self.signature, "bucket": directory.name, "index": index, "frames": frames,
                   "bytes": temp.stat().st_size, "sha256": _hash(temp, self.cancel), "rate": rate, "device": device}
        _replace(temp, path)
        receipt["receipt_hash"] = hashlib.sha256(_json_bytes(receipt)).hexdigest()
        _atomic_json(path.with_suffix(".json"), receipt)
        return path

    def stage_publication(self, candidate, report):
        candidate = Path(candidate).resolve()
        with candidate.open("r+b") as stream:
            os.fsync(stream.fileno())
        self._pending = {"signature": self.signature, "source_sha256": self.source_digest,
                         "candidate": candidate.relative_to(self.directory).as_posix(),
                         "candidate_id": _file_id(candidate.stat()), "report": report}
        if not self._pending["candidate_id"][1]:
            # Filesystems that do not expose stable inode IDs need a content
            # fingerprint to identify a candidate after a consuming rename.
            self._pending["candidate_sha256"] = _hash(candidate, self.cancel)
        _write_pending(self.directory.parent, self._pending)

    def publish_report(self, report):
        _sync_dir(self.output.parent)
        self._pending.update(report=report, published_id=_file_id(self.output.stat()))
        _write_pending(self.directory.parent, self._pending)
        _write_report(self.workdir, self.output, report)

    def complete(self):
        if hasattr(self, "_pending"):
            _write_completed(self.directory.parent, self.output, self._pending)
        self._finished = True

    def __exit__(self, exc_type, exc, tb):
        try:
            shutil.rmtree(self.directory if self._finished else self.workdir, ignore_errors=True)
            if self._finished and hasattr(self, "_pending"):
                (self.directory.parent / "publication.json").unlink(missing_ok=True)
                _sync_dir(self.directory.parent)
        finally:
            self._guard.__exit__(exc_type, exc, tb)
