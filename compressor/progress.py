"""Per-phase wall-clock estimates; never claim to predict later size fits."""
import math
import time


def _number(value, default=0.0):
    try:
        result = float(value)
        return result if math.isfinite(result) else default
    except (ValueError, TypeError):
        return default


class ProgressEstimator:
    def __init__(self, duration, clock=None, frame_total=None):
        self.duration = max(.001, _number(duration, .001))
        self.frame_total = max(0, _number(frame_total))
        self.clock = clock or time.monotonic
        self.started = self.clock()
        self.frame = 0
        self.fraction = 0.0

    def update(self, values, phase):
        elapsed = max(0., self.clock() - self.started)
        self.frame = max(self.frame, int(max(0, _number(values.get("frame")))))
        media_seconds = max(0., _number(values.get("out_time_us")) / 1_000_000)
        fraction = self.frame / self.frame_total if self.frame_total else media_seconds / self.duration
        self.fraction = max(self.fraction, min(1., fraction))
        finished = values.get("progress") == "end"
        eta = None
        if finished:
            eta = 0
            self.fraction = 1.
        elif elapsed >= 3 and self.fraction >= .01 and self.frame:
            eta = math.ceil(elapsed * (1 - self.fraction) / self.fraction)
        fps = max(0., _number(values.get("fps")))
        if not fps and elapsed > 0:
            fps = self.frame / elapsed
        return {"phase": phase, "frame": self.frame, "fps": fps,
                "eta_seconds": eta, "elapsed_seconds": elapsed,
                "fraction": self.fraction, "finished": finished}


def format_eta(seconds):
    if seconds is None:
        return "估算中"
    seconds = max(0, math.ceil(_number(seconds)))
    hours, rest = divmod(seconds, 3600)
    minutes, seconds = divmod(rest, 60)
    return f"{hours:02}:{minutes:02}:{seconds:02}"
