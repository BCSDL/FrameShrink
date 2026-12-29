"""Preserve HEVC registered T.35 SEI per presentation timestamp on MKV exports."""
from contextlib import ExitStack
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory

from . import engine as e
from .hdr import _escape_rbsp, restore_bitstream_hdr
from .native_scan import command


def messages(payload, length_size):
    if not payload:
        return b""
    rbsp = bytearray()
    for value in payload.split("|"):
        data = bytes.fromhex(value)
        if not data.startswith((bytes.fromhex("b5003c000104"), bytes.fromhex("2600040005"))):
            raise ValueError("无法辨识动态 HDR 消息。")
        units, rest = divmod(len(data), 255)
        rbsp.extend(b"\x04" + b"\xff" * units + bytes([rest]) + data)
    nal = b"\x4e\x01" + _escape_rbsp(rbsp + b"\x80")
    return len(nal).to_bytes(length_size, "big") + nal


class Metadata(ExitStack):
    """On-disk index to match B frames despite changes to decode order."""
    def __init__(self, directory, cancel, percent):
        super().__init__()
        self.directory = directory
        self.cancel = cancel
        self.percent = percent
        self.count = 0

    def __enter__(self):
        super().__enter__()
        try:
            folder = self.enter_context(TemporaryDirectory(dir=self.directory, prefix="hdr-"))
            self.db = sqlite3.connect(Path(folder) / "clock.sqlite")
            self.callback(self.db.close)
            for table in ("original", "encoded"):
                self.db.execute(f"CREATE TABLE {table}(seq INTEGER PRIMARY KEY, stamp INTEGER UNIQUE, payload TEXT)")
            return self
        except BaseException:
            self.close()
            raise

    def _read(self, path, table):
        args = command(str(path))
        if not args:
            raise RuntimeError("需要原生扫描器回读逐帧 HDR 信息。")
        count = 0
        self.db.execute(f"DELETE FROM {table}")
        try:
            for n, line in enumerate(e._lines([args[0], "--dynamic", args[1]], self.cancel, self.percent)):
                t, sep, payload = line.partition("|")
                if not sep:
                    raise ValueError("动态 HDR 索引无效。")
                if payload:
                    messages(payload, 4)
                    count += 1
                self.db.execute(f"INSERT INTO {table} VALUES (?, ?, ?)", (n, round(float(t)*1_000_000), payload))
        except sqlite3.IntegrityError as exc:
            raise RuntimeError("视频有重复显示时间，无法保证动态 HDR 对齐。") from exc
        self.db.commit()
        return count

    def read_source(self, path):
        self.count = self._read(path, "original")
        if not self.count:
            raise RuntimeError("原片动态 HDR 信息不能可靠提取。")

    def _match(self, path):
        self._read(path, "encoded")
        total, first = self.db.execute("SELECT count(*),min(stamp) FROM original").fetchone()
        count, origin = self.db.execute("SELECT count(*),min(stamp) FROM encoded").fetchone()
        if total != count or not count:
            raise RuntimeError("动态 HDR 回读帧数不匹配。")
        return self.db.execute("""SELECT original.payload, encoded.payload FROM encoded
            LEFT JOIN original ON original.stamp=encoded.stamp+? ORDER BY encoded.seq""", (first-origin,))

    def restore(self, info, path):
        rows = self._match(path)
        def take(width):
            row = rows.fetchone()
            if row is None or row[0] is None or (row[1] and row[1] != row[0]):
                raise RuntimeError("编码帧的时间或动态 HDR 消息冲突，未交付。")
            return messages(row[0], width) if not row[1] else b""
        restore_bitstream_hdr(info, path, lambda: e._check_cancel(self.cancel), take)
        if rows.fetchone() is not None:
            raise RuntimeError("未处理全部动态 HDR 帧。")

    def verify(self, path):
        for n, (original, output) in enumerate(self._match(path)):
            if n % 1024 == 0:
                e._check_cancel(self.cancel)
            if original is None or original != output:
                raise RuntimeError(f"成品第 {n+1} 包动态 HDR 消息不符，未交付。")
