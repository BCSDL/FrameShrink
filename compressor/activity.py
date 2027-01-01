"""Background-only desktop activity sampling for watched jobs."""
from __future__ import annotations

import ctypes
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
import math
import os
from pathlib import Path
import platform
import plistlib
import re
import shutil
import subprocess
import sys
import time
from uuid import UUID

import psutil

from .hardware import gpu_telemetry


@dataclass(frozen=True)
class ActivitySample:
    cpu_percent: float | None = None
    gpu_percent: float | None = None
    npu_percent: float | None = None
    idle_seconds: float | None = None
    # Aggregate-only drivers cannot separate an encoder from other applications.
    gpu_estimated: bool = False


@dataclass(frozen=True)
class ActivityDecision:
    action: str
    reason: str


def priority_process(names):
    wanted = {s.strip().casefold() for s in re.split(r"[,，;；\n]", names) if s.strip()}
    if wanted:
        for process in psutil.process_iter(["name"]):
            name = process.info.get("name") or ""
            if name.casefold() in wanted:
                return name
    return None


def evaluate_activity(sample: ActivitySample, *, policy: str = "wait", threshold: int = 70,
                      idle_minutes: int = 0, start_minute: int | None = None,
                      end_minute: int | None = None, use_gpu: bool = True,
                      use_npu: bool = False, priority_app: str | None = None, now: datetime | None = None) -> ActivityDecision:
    """Bounds are local wall-clock minutes, inclusive start and exclusive end."""
    if start_minute is not None or end_minute is not None:
        if (start_minute is None or end_minute is None or not 0 <= start_minute < 1440
                or not 0 <= end_minute < 1440 or start_minute == end_minute):
            return ActivityDecision("wait", "请设置不同的时段起止时间")
        current = now or datetime.now()
        minute = current.hour * 60 + current.minute
        inside = (start_minute <= minute < end_minute if start_minute < end_minute
                  else minute >= start_minute or minute < end_minute)
        if not inside:
            return ActivityDecision("wait", "等待允许处理的本地时段")
    if idle_minutes > 0:
        if sample.idle_seconds is None or not math.isfinite(sample.idle_seconds):
            return ActivityDecision("wait", "无法读取本次桌面会话的空闲时间")
        if sample.idle_seconds < idle_minutes * 60:
            return ActivityDecision("wait", f"等待用户空闲满 {idle_minutes} 分钟")
    if policy == "always":
        return ActivityDecision("preset", "按预设处理")
    if priority_app:
        return ActivityDecision("minimum" if policy == "minimum" else "wait", f"为 {priority_app} 让出资源")
    if policy not in ("idle", "wait", "minimum") or not 1 <= threshold <= 100:
        return ActivityDecision("wait", "负载策略或阈值无效")
    sensors = {"CPU": sample.cpu_percent}
    if use_gpu:
        sensors["GPU"] = sample.gpu_percent
    if use_npu:
        sensors["NPU"] = sample.npu_percent
    known = {name: value for name, value in sensors.items()
             if value is not None and 0 <= value <= 100}
    gpu_note = "（参考开工前占用，驱动仅提供总量）" if sample.gpu_estimated and use_gpu else ""
    for name, value in known.items():
        if value >= threshold:
            return ActivityDecision("minimum" if policy == "minimum" else "wait",
                                    f"{name} 占用 {value:.0f}%（阈值 {threshold}%）" + (gpu_note if name == "GPU" else ""))
    if not known or "CPU" not in known:
        return ActivityDecision("wait", "等待可用的 CPU 负载采样")
    unavailable = "、".join(name for name in sensors if name not in known)
    suffix = f"；{unavailable} 负载不可读" if unavailable else ""
    return ActivityDecision("preset", f"按可用负载采样执行预设{suffix}{gpu_note}")


def _idle_seconds() -> float | None:
    try:
        if sys.platform == "win32":
            class LastInput(ctypes.Structure):
                _fields_ = [("cbSize", ctypes.c_uint32), ("dwTime", ctypes.c_uint32)]
            record = LastInput(ctypes.sizeof(LastInput), 0)
            if ctypes.windll.user32.GetLastInputInfo(ctypes.byref(record)):
                # LASTINPUTINFO and GetTickCount both use the low 32 bits of uptime.
                return ((ctypes.windll.kernel32.GetTickCount() - record.dwTime) & 0xffffffff) / 1000
        elif sys.platform == "darwin":
            cg = ctypes.CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
            query = cg.CGEventSourceSecondsSinceLastEventType
            query.argtypes = [ctypes.c_int32, ctypes.c_uint32]
            query.restype = ctypes.c_double
            seconds = query(0, 0xffffffff)  # Combined session, any input type.
            return seconds if math.isfinite(seconds) and seconds >= 0 else None
        elif sys.platform.startswith("linux"):
            if os.environ.get("DISPLAY") and not os.environ.get("WAYLAND_DISPLAY") and shutil.which("xprintidle"):
                try:
                    return max(0, int(_output(["xprintidle"]))) / 1000
                except (OSError, ValueError, subprocess.SubprocessError):
                    pass
            # On Wayland prefer the session compositor's real idle time.
            if "GNOME" in os.environ.get("XDG_CURRENT_DESKTOP", "").upper() and shutil.which("gdbus"):
                result = _output(["gdbus", "call", "--session", "--dest", "org.gnome.Mutter.IdleMonitor",
                                  "--object-path", "/org/gnome/Mutter/IdleMonitor/Core",
                                  "--method", "org.gnome.Mutter.IdleMonitor.GetIdletime"])
                match = re.search(rb"uint64 (\d+)", result)
                if match:
                    return int(match[1]) / 1000
            if shutil.which("loginctl"):
                # An idle hint starts after the desktop's own idle timeout. It is
                # a lower bound on inactivity, and an unsupported hint stays unknown.
                result = _output(["loginctl", "show-session", os.environ.get("XDG_SESSION_ID") or "self",
                                  "-p", "IdleHint", "-p", "IdleSinceHintMonotonic", "-p", "Type"])
                fields = dict(line.split("=", 1) for line in result.decode().splitlines() if "=" in line)
                if fields.get("Type") in ("wayland", "x11"):
                    if fields.get("IdleHint") == "no":
                        return 0.0
                    since = int(fields.get("IdleSinceHintMonotonic", "0"))
                    if fields.get("IdleHint") == "yes" and since > 0:
                        return max(0.0, time.monotonic() - since / 1_000_000)
    except (OSError, ValueError, AttributeError, subprocess.SubprocessError):
        pass
    return None


def _output(command: list[str]) -> bytes:
    return subprocess.run(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, check=False, timeout=2).stdout


def _cpu_clocks() -> tuple[float, float]:
    t = psutil.cpu_times()
    if sys.platform == "win32":
        # Windows DPC and interrupt counters are already included in system time.
        return t.user + t.system + t.idle, t.idle
    total = sum(t) - getattr(t, "guest", 0.0) - getattr(t, "guest_nice", 0.0)
    return total, t.idle + getattr(t, "iowait", 0.0)


def _own_cpu() -> dict[tuple[int, float], float]:
    result = {}
    root = psutil.Process()
    for proc in [root, *root.children(recursive=True)]:
        try:
            with proc.oneshot():
                times = proc.cpu_times()
                result[(proc.pid, proc.create_time())] = times.user + times.system
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    return result


def _external_cpu(previous, current) -> float | None:
    if previous is None:
        return None
    (total, idle), own, wall = current
    (before, old_idle), old_own, old_wall = previous
    elapsed = total - before
    if elapsed <= 0 or idle < old_idle:
        return None
    used = elapsed - (idle - old_idle)
    for key, value in own.items():
        old = old_own.get(key)
        if old is not None:
            used -= max(0, value - old)
        elif old_wall <= key[1] <= wall:
            used -= value  # This child was born inside the sampling interval.
    return max(0.0, min(100.0, 100 * used / elapsed))


# PDH reports one row per process, adapter and hardware engine. Sum shares of
# the same engine, then select the busiest engine across adapters.
_ENGINE = re.compile(r"pid_(\d+)_luid_(0x[\da-f]+)_(0x[\da-f]+)_phys_(\d+)_eng_(\d+)_", re.I)


def _engine_load(rows, own_pids: set[int], npus: set[tuple[int, int]]) -> tuple[float | None, float | None]:
    engines = defaultdict(float)
    for instance, value in rows:
        match = _ENGINE.match(instance)
        if not match or not math.isfinite(value) or value < 0:
            continue
        pid, high, low, physical, engine = match.groups()
        luid = int(high, 16), int(low, 16)
        key = luid, physical, engine
        engines[key] += value if int(pid) not in own_pids else 0
    return (max((min(v, 100) for (luid, *rest), v in engines.items() if luid not in npus), default=None),
            max((min(v, 100) for (luid, *rest), v in engines.items() if luid in npus), default=None))


def _windows_npu_luids() -> set[tuple[int, int]]:
    """DXCore's explicit NPU hardware attribute; a Compute engine may also be a GPU."""
    raw = ctypes.c_void_p
    uint = ctypes.c_uint32

    def guid(value):
        return (ctypes.c_ubyte * 16).from_buffer_copy(UUID(value).bytes_le)

    def method(obj, slot, returns, *args):
        vtable = ctypes.cast(obj, ctypes.POINTER(ctypes.POINTER(raw))).contents
        return ctypes.WINFUNCTYPE(returns, raw, *args)(vtable[slot])

    factory, listing = raw(), raw()
    adapter_iid = guid("f0db4c7f-fe5a-42a2-bd62-f2a6cf6fc83e")
    result = set()
    try:
        create = ctypes.WinDLL("dxcore").DXCoreCreateAdapterFactory
        if create(guid("78ee5945-c36e-4b13-a669-005dd11c0f06"), ctypes.byref(factory)) < 0:
            return result
        list_adapters = method(factory, 3, ctypes.c_long, uint, raw, raw, raw)
        if list_adapters(factory, 1, guid("d46140c4-add7-451b-9e56-06fe8c3b58ed"),
                         guid("526c7776-40e9-459b-b711-f32ad76dfc28"), ctypes.byref(listing)) < 0:
            return result
        for i in range(method(listing, 4, uint)(listing)):
            adapter = raw()
            if method(listing, 3, ctypes.c_long, uint, raw, raw)(listing, i, adapter_iid, ctypes.byref(adapter)) < 0:
                continue
            try:
                luid = (uint * 2)()
                if method(adapter, 6, ctypes.c_long, uint, ctypes.c_size_t, raw)(adapter, 0, 8, luid) >= 0:
                    result.add((luid[1], luid[0]))
            finally:
                method(adapter, 2, uint)(adapter)
    except (OSError, AttributeError):
        pass
    finally:
        if listing.value:
            method(listing, 2, uint)(listing)
        if factory.value:
            method(factory, 2, uint)(factory)
    return result


class _WindowsEngines:
    def __init__(self):
        self.npus = _windows_npu_luids()
        self.pdh = ctypes.WinDLL("pdh")
        self.query = ctypes.c_void_p()
        self.counter = ctypes.c_void_p()
        if self.pdh.PdhOpenQueryW(None, None, ctypes.byref(self.query)) != 0:
            raise OSError("PDH query unavailable")
        if self.pdh.PdhAddEnglishCounterW(self.query, r"\GPU Engine(*)\Utilization Percentage", None,
                                          ctypes.byref(self.counter)) != 0:
            self.close()
            raise OSError("PDH engines unavailable")

    def close(self):
        if self.query.value:
            self.pdh.PdhCloseQuery(self.query)
            self.query = ctypes.c_void_p()

    def sample(self, own_pids):
        if self.pdh.PdhCollectQueryData(self.query) != 0:
            return None, None
        class Value(ctypes.Structure):
            _fields_ = [("status", ctypes.c_uint32), ("value", ctypes.c_double)]
        class Item(ctypes.Structure):
            _fields_ = [("name", ctypes.c_wchar_p), ("formatted", Value)]
        byte_count, count = ctypes.c_uint32(), ctypes.c_uint32()
        get = self.pdh.PdhGetFormattedCounterArrayW
        status = get(self.counter, 0x200, ctypes.byref(byte_count), ctypes.byref(count), None) & 0xffffffff
        if status != 0x800007d2 or not 0 < byte_count.value <= 64 * 1024**2:  # PDH_MORE_DATA
            return None, None
        buf = ctypes.create_string_buffer(byte_count.value)
        if get(self.counter, 0x200, ctypes.byref(byte_count), ctypes.byref(count), buf) != 0:
            return None, None
        items = ctypes.cast(buf, ctypes.POINTER(Item))
        rows = ((items[i].name, items[i].formatted.value) for i in range(count.value)
                if items[i].name and items[i].formatted.status in (0, 1))
        return _engine_load(rows, own_pids, self.npus)


def _mac_gpu() -> float | None:
    try:
        driver_class = "AGXAccelerator" if platform.machine() == "arm64" else "IOAccelerator"
        devices = plistlib.loads(_output(["/usr/sbin/ioreg", "-a", "-r", "-c", driver_class, "-d", "1"]))
        values = [d.get("PerformanceStatistics", {}).get("Device Utilization %") for d in devices]
        return max((v for v in values if isinstance(v, (int, float)) and 0 <= v <= 100), default=None)
    except (OSError, subprocess.SubprocessError, plistlib.InvalidFileException, ValueError):
        return None


def _aggregate_gpu() -> float | None:
    if sys.platform == "darwin":
        return _mac_gpu()
    readings = []
    if sys.platform.startswith("linux"):
        for path in Path("/sys/class/drm").glob("card*/device/gpu_busy_percent"):
            try:
                readings.append(float(path.read_text()))
            except (OSError, ValueError):
                continue
    # Use aggregate driver load only when per-process attribution is unavailable.
    # Encoder / decoder saturation may coexist with minimal 3D / compute use.
    for gpu in gpu_telemetry()[1]:
        readings.extend(gpu[field] for field in ("gpu_percent", "encoder_percent", "decoder_percent")
                        if gpu[field] is not None)
    return max((v for v in readings if 0 <= v <= 100), default=None)


def _linux_npu_clocks() -> dict[Path, int]:
    clocks = {}
    for path in Path("/sys/class/accel").glob("accel*/device/npu_busy_time_us"):
        try:
            clocks[path] = int(path.read_text())
        except (OSError, ValueError):
            continue
    return clocks


class ActivityMonitor:
    """Use one sampler off the UI thread. Successive calls provide CPU/engine deltas."""
    def __init__(self):
        self._cpu_before = None
        self._npu_before = None
        self._windows = None
        self._windows_attempted = False
        self._external_gpu = None

    def close(self):
        if self._windows:
            self._windows.close()
            self._windows = None

    def sample(self, *, encoding: bool = False) -> ActivitySample:
        own = {}
        cpu = None
        try:
            own = _own_cpu()
            current = _cpu_clocks(), own, time.time()
            cpu = _external_cpu(self._cpu_before, current)
            self._cpu_before = current
        except (psutil.Error, OSError):
            self._cpu_before = None
        gpu = npu = None
        if sys.platform == "win32":
            if not self._windows_attempted:
                self._windows_attempted = True
                try:
                    self._windows = _WindowsEngines()
                except (AttributeError, OSError):
                    pass
            if self._windows:
                gpu, npu = self._windows.sample({os.getpid(), *(pid for pid, _ in own)})
        elif sys.platform.startswith("linux"):
            now, clocks = time.monotonic(), _linux_npu_clocks()
            if self._npu_before:
                then, previous = self._npu_before
                interval = now - then
                if interval > 0:
                    rates = [100 * (ticks - previous[path]) / (interval * 1_000_000)
                             for path, ticks in clocks.items() if path in previous and ticks >= previous[path]]
                    npu = min(100, max(rates)) if rates else None
            self._npu_before = now, clocks
        estimated = False
        if gpu is None:
            total = _aggregate_gpu()
            if not encoding:
                self._external_gpu = total
            elif total is not None and self._external_gpu is not None:
                # An aggregate cannot attribute a rise to another application.
                # A falling total does bound the last observed external demand.
                self._external_gpu = min(self._external_gpu, total)
            gpu = self._external_gpu if total is not None else None
            estimated = encoding and gpu is not None
        return ActivitySample(cpu, gpu, npu, _idle_seconds(), estimated)
