"""Compare copied packet timing in track order without requiring identical mux interleaving."""
from __future__ import annotations
from contextlib import ExitStack
from fractions import Fraction
import math
import struct
import tempfile
import threading


class TrackClock(ExitStack):
    """Spool compact clocks while payloads are being hashed. Do not rescan video."""
    def __init__(self, source, dest, mapping, indexes):
        super().__init__()
        self.files = {}
        self.mapping = {mapping[i]: i for i in indexes if i in mapping}
        self.active = {s['index'] for s in source.streams if s['index'] in indexes
                       and s.get('codec_type') in ('audio','subtitle','video','data')}
        def origin(info):
            try:
                return float(info.video.get("start_time", 0))
            except (TypeError, ValueError):
                return 0.
        self.origins = origin(source), origin(dest)
        self.tol = {}
        for info, out in ((source,False),(dest,True)):
            for stream in info.streams:
                i = stream["index"]
                if out:
                    i = self.mapping.get(i)
                if i in self.active:
                    tick = float(Fraction(stream.get('time_base') or '0'))
                    self.tol[i] = max(.0021, self.tol.get(i,0), tick)
        self.layout = struct.Struct("<dd")
        self.out_files = {}
        self._registration = threading.Lock()

    def add(self, out, index, stamp, duration):
        if out:
            index = self.mapping.get(index)
        if index not in self.active:
            return
        files = self.out_files if out else self.files
        if index not in files:
            with self._registration:
                files[index] = self.enter_context(tempfile.SpooledTemporaryFile(max_size=512*1024))
        try:
            t = float(stamp) - self.origins[out]
            d = float(duration) if duration not in (None, "N/A", "") else 0.
            if not math.isfinite(t) or not math.isfinite(d):
                raise ValueError()
        except (TypeError, ValueError):
            raise RuntimeError(f"保留流 {index} 缺少有效时间戳，不能确认同步。")
        files[index].write(self.layout.pack(t, d))

    def verify(self, cancel):
        from .engine import _check_cancel
        for index in self.active:
            a,b = self.files.get(index), self.out_files.get(index)
            if a is None and b is None:
                continue
            if a is None or b is None or a.tell() != b.tell():
                raise RuntimeError(f"保留流 {index} 的时间戳数量改变。")
            a.seek(0)
            b.seek(0)
            tol = self.tol[index]
            k = 0
            while True:
                _check_cancel(cancel)
                left, right = a.read(131072), b.read(131072)
                if not left:
                    break
                if left != right:
                    for j, ((s,d),(t,u)) in enumerate(zip(self.layout.iter_unpack(left),self.layout.iter_unpack(right))):
                        if abs(s-t) > tol or abs(d-u) > tol:
                            raise RuntimeError(f"保留流 {index} 第 {k+j+1} 个包的相对时间或持续时间改变，未交付。")
                k += len(left)//self.layout.size
