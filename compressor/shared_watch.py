"""Cooperative workers on a trusted shared filesystem with OS-enforced locks."""
from contextlib import contextmanager
import errno
import hashlib
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile
import unicodedata

from .checkpoint import _lock


def _name(value):
    if not isinstance(value, str) or value in ("", ".", "..") or any(c in value for c in "/\\:\0"):
        raise ValueError("共享队列记录含无效路径")
    return value


def _sha(path, cancel=None):
    from .engine import _check_cancel
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while block := stream.read(4 * 1024**2):
            _check_cancel(cancel)
            digest.update(block)
    return digest.hexdigest()


class Receipt:
    def __init__(self, root, record, source, cancel):
        self.root = root
        self.record = record
        self.source = source
        self.cancel = cancel

    def completed(self):
        if not self.record.exists() or self.record.stat().st_size > 4 * 1024**2:
            return None
        try:
            data = json.loads(self.record.read_text(encoding="utf-8"))
            product = self.root / _name(data["name"])
            if product.is_symlink() or product.resolve().parent != self.root:
                return None
            if data.get("source") != _sha(self.source, self.cancel):
                return None
            if "parts" not in data:
                if (product.is_file() and product.stat().st_size == data["bytes"]
                        and _sha(product, self.cancel) == data["digest"]):
                    return product
            elif product.is_dir() and data["parts"] and all(
                    (product / _name(name)).is_file() and not (product / name).is_symlink()
                    and (product / name).stat().st_size == size and _sha(product / name, self.cancel) == digest
                    for name, size, digest in data["parts"]):
                return product
        except (FileNotFoundError, ValueError, KeyError, TypeError):
            return None
        return None

    def publish(self, output):
        product = Path(output).resolve(strict=True)
        if product.parent != self.root:
            raise ValueError("协同任务必须交付到同一个共享目录")
        data = {"name": product.name, "source": _sha(self.source, self.cancel)}
        if product.is_dir():
            data["parts"] = [[p.name, p.stat().st_size, _sha(p, self.cancel)] for p in product.iterdir() if p.is_file() and not p.is_symlink()]
            if not data["parts"]:
                raise ValueError("未找到拆分结果")
        else:
            data["bytes"] = product.stat().st_size
            data["digest"] = _sha(product, self.cancel)
        with NamedTemporaryFile(mode="w", dir=self.record.parent, delete=False, encoding="utf-8") as f:
            path = Path(f.name)
            try:
                json.dump(data, f)
                f.flush()
                os.fsync(f.fileno())
            except BaseException:
                f.close()
                path.unlink(missing_ok=True)
                raise
        try:
            os.replace(path, self.record)
        finally:
            path.unlink(missing_ok=True)


@contextmanager
def shared_lease(source, output, enabled, rule=None, cancel=None):
    if not enabled:
        yield True, None
        return
    stat = source.stat()
    # Scheduling differences between computers must not create a second job.
    preset = dict((rule or {}).get("preset", {}))
    for key in ("workers", "acceleration", "resource_percent", "gpu_index", "gpu_indexes",
                "selected_devices", "decode_mode", "encoder"):
        preset.pop(key, None)
    identity = ((rule or {}).get("output_name"), preset, unicodedata.normalize("NFC", source.name), stat.st_size, stat.st_mtime_ns // 1_000_000)
    key = hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()
    root = output.resolve()
    directory = root / ".frameshrink-queue"
    directory.mkdir(parents=True, exist_ok=True)
    if directory.resolve() != directory:
        raise OSError("共享队列目录不能为链接")
    lock = directory / (key + ".lock")
    if lock.is_symlink():
        raise OSError("共享锁不能为链接")
    # Keep the inode. Removing a locked file would let another client lock its replacement.
    with lock.open("a+b") as handle:
        try:
            _lock(handle)
        except OSError as e:
            if e.errno not in (errno.EAGAIN, errno.EACCES, errno.EDEADLK):
                raise
            yield False, None
            return
        yield True, Receipt(root, directory / (key + ".json"), source, cancel)
