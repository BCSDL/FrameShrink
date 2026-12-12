"""Bounded presentation-order packet index collected during media analysis."""
from array import array
import heapq
import math


class PacketIndex:
    def __init__(self, max_timestamps=2_000_000):
        self.heap = []
        self.timestamps = array('d')
        self.keys = []
        self.count = 0
        self.first = self.last = self.previous = None
        self.last_duration = 0.
        self.error = None
        self.limit = max_timestamps
        self.min_step, self.max_step = float('inf'), 0.

    def add(self, fields):
        try:
            stamp = float(fields['pts_time'])
            duration = float(fields.get('duration_time', 0) or 0)
        except (KeyError, ValueError):
            self.error = '视频数据包缺少有效时间戳'
            return
        self.add_packet(stamp, duration, 'K' in fields.get('flags', ''))

    def add_packet(self, stamp, duration, key):
        if not math.isfinite(stamp) or not math.isfinite(duration):
            self.error = '视频数据包缺少有效时间戳'
            return
        heapq.heappush(self.heap, (stamp, key, max(0., duration)))
        if len(self.heap) > 256:
            self._pop()

    def _pop(self):
        stamp, key, duration = heapq.heappop(self.heap)
        if self.last is not None and stamp < self.last:
            self.error = '视频数据包重排超过 256 包'
        if self.last is not None and stamp > self.last:
            step = stamp - self.last
            self.min_step, self.max_step = min(self.min_step, step), max(self.max_step, step)
        if self.first is None:
            self.first = stamp
        if key:
            if len(self.keys) < 200_000:
                self.keys.append((self.count, stamp))
            else:
                self.error = '关键帧索引超过安全内存上限'
        if self.count < self.limit:
            self.timestamps.append(stamp)
        elif self.count == self.limit:
            # Retain only compact keyframe indexing for unusually long inputs.
            self.timestamps = None
        self.previous, self.last = self.last, stamp
        self.last_duration = duration
        self.count += 1

    def finish(self):
        while self.heap:
            self._pop()
        step = self.last_duration or (self.last - self.previous if self.previous is not None else 0)
        end = self.last + max(.001, step) if self.last is not None else None
        return {'frames': self.count, 'first_time': self.first, 'end_time': end,
                'last_pts_time': self.last, 'last_duration_time': self.last_duration,
                'keyframes': self.keys, 'timestamps': self.timestamps, 'error': self.error,
                'is_vfr': self.max_step - self.min_step > max(.0021, self.max_step * .05)}
