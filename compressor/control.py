"""Shared live controls for a batch, with independent early-finish requests."""
import threading
import time


class TaskControl:
    def __init__(self, percent=100, parent=None):
        self.parent = parent
        self.cancelled = threading.Event()
        self.finish = threading.Event()
        self._paused = False
        self._percent = percent
        self._lock = threading.RLock()
        self._paused_at = None
        self._paused_seconds = 0.
        self.candidate = False
        self.fitting = False

    def is_set(self):
        return self.cancelled.is_set() or bool(self.parent and self.parent.is_set())

    def set(self):
        self.cancelled.set()

    @property
    def paused(self):
        if self.parent:
            return self.parent.paused
        with self._lock:
            return self._paused

    @property
    def percent(self):
        return self.parent.percent if self.parent else self._percent

    def set_percent(self, value):
        if not 1 <= value <= 100:
            raise ValueError("运行时间预算必须在 1–100% 之间")
        with self._lock:
            self._percent = value

    def pause(self, value):
        with self._lock:
            if value == self._paused:
                return
            now = time.monotonic()
            if value:
                self._paused_at = now
            else:
                self._paused_seconds += now - self._paused_at
                self._paused_at = None
            self._paused = value

    def active_clock(self):
        if self.parent:
            return self.parent.active_clock()
        with self._lock:
            return (self._paused_at or time.monotonic()) - self._paused_seconds

    def wait_if_paused(self):
        while self.paused and not self.is_set():
            time.sleep(.05)


class FitControl:
    """Interrupt only the current fitting pass; retain the prior candidate."""
    def __init__(self, base):
        self.base = base

    def is_set(self):
        return self.base.is_set() or (self.base.candidate and self.base.finish.is_set())

    @property
    def paused(self):
        return self.base.paused

    @property
    def percent(self):
        return self.base.percent

    def active_clock(self):
        return self.base.active_clock()

    def wait_if_paused(self):
        while self.paused and not self.is_set():
            time.sleep(.05)
