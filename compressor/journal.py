"""Flush a readable per-job activity log on success, cancellation and failure."""
from datetime import datetime
import json
import os
from pathlib import Path
import sys
import threading
import time
import uuid


def log_directory():
    """A writable per-user location, independent of the output or app version."""
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Logs" / "FrameShrink"
    if sys.platform == "win32":
        local = os.environ.get("LOCALAPPDATA")
        base = Path(local) if local else Path.home() / "AppData" / "Local"
    else:
        state = Path(os.environ.get("XDG_STATE_HOME", ""))
        base = state if state.is_absolute() else Path.home() / ".local" / "state"
    return base / "FrameShrink" / "logs"


class JobJournal:
    def __init__(self, output):
        directory = log_directory()
        directory.mkdir(parents=True, exist_ok=True)
        self.path = directory / f"FrameShrink-{datetime.now():%Y%m%d-%H%M%S}-{uuid.uuid4().hex[:8]}.log"
        self.file = self.path.open("x", encoding="utf-8")
        self.lock = threading.Lock()
        self.last_message = None
        self.last_phase = None
        self.last_metric = -float("inf")

    def write(self, kind, message):
        with self.lock:
            self.file.write(f"{datetime.now().isoformat(timespec='seconds')} [{kind}] {message}\n")
            self.file.flush()

    def progress(self, value, message):
        if message != self.last_message:
            self.last_message = message
            self.write("进度", message)

    def metrics(self, data):
        now = time.monotonic()
        if data["phase"] != self.last_phase or now - self.last_metric >= 5 or data.get("finished"):
            self.last_phase, self.last_metric = data["phase"], now
            self.write("帧统计", json.dumps(data, ensure_ascii=False))

    def close(self):
        self.file.close()
