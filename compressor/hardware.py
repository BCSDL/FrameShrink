"""Hardware discovery and an explicitly approximate FFmpeg runtime budget.

Compiled encoder presence is never treated as proof that a GPU can encode.
Each advertised hardware encoder must successfully encode a tiny test clip.
The governor limits process *run time*, not exact CPU/GPU utilization: queued
GPU work and other applications are outside its control.
"""
from __future__ import annotations

import csv
import ctypes
import io
import math
import json
import tempfile
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import threading
import time
from typing import Any
import uuid

try:
    import psutil
except ImportError:  # Discovery remains available before dependencies install.
    psutil = None


CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_HARDWARE_CODECS = {
    "nvenc": ("h264_nvenc", "hevc_nvenc", "av1_nvenc"),
    "qsv": ("h264_qsv", "hevc_qsv", "av1_qsv"),
    "amf": ("h264_amf", "hevc_amf", "av1_amf"),
    "videotoolbox": ("h264_videotoolbox", "hevc_videotoolbox"),
}
_SOFTWARE_CODECS = (
    "libx264", "libx264rgb", "libx265", "libsvtav1", "libaom-av1",
    "librav1e", "libvpx-vp9", "libvpx", "mpeg4", "mpeg2video", "ffv1",
)


def compatible_pixel(source, supported):
    # Planar and semiplanar storage differ, but preserve chroma and precision.
    aliases = {"yuv420p10le": ("p010le",), "yuv420p": ("nv12",),
               "yuv444p10le": ("yuv444p16le",), "yuvj420p": ("yuv420p", "nv12"),
               "yuvj444p": ("yuv444p",)}
    return next((p for p in (source, *aliases.get(source, ())) if p in supported), None)


def encoder_pixels(executable, encoder):
    result = _run([executable, "-hide_banner", "-h", f"encoder={encoder}"], timeout=20)
    match = re.search(r"Supported pixel formats:\s*([^\r\n]+)", result.stdout)
    return match.group(1).split() if match else []


def _inventory_key(executable, report):
    # The bundled FFmpeg is dynamically linked. Changes to its adjacent
    # libraries invalidate format hints even if ffmpeg.exe did not change.
    binary = Path(executable).resolve(strict=True)
    files = [binary]
    for pattern in ("av*.dll", "libav*.so*", "libav*.dylib"):
        files.extend(sorted(binary.parent.glob(pattern)))
    stamps = []
    for file in files:
        stat = file.stat()
        stamps.append([str(file), stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns, stat.st_ino])
    return [stamps, report["encoders"], sorted({c for d in report["devices"] for c in d["encoders"]})]


def _inventory(executable, report):
    # Only cache bundled/static tool metadata. On Unix the system library
    # search path can change independently, so keep using live queries there.
    if sys.platform != "win32":
        return _codec_metadata(executable, report)
    from .journal import log_directory
    try:
        key = _inventory_key(executable, report)
        path = log_directory().parent / "codec-info-v1.json"
    except (OSError, ValueError):
        return _codec_metadata(executable, report)
    try:
        with path.open("rb") as stream:
            saved = json.loads(stream.read(256 * 1024))
        if saved["key"] == key:
            hints = {k: saved[k] for k in ("decoders", "hwaccels", "pixel_formats")}
            pixels = hints["pixel_formats"]
            if (isinstance(pixels, dict) and set(pixels).issubset(key[2])
                    and all(isinstance(row, list) and row and all(
                        isinstance(v, str) and re.fullmatch(r"[\w-]{1,128}", v) for v in row)
                            for row in [hints["decoders"], hints["hwaccels"], *pixels.values()])):
                report.update(hints)
                return
    except (OSError, ValueError, TypeError, KeyError, RecursionError):
        pass
    _codec_metadata(executable, report)
    hints = {k: report.get(k) for k in ("decoders", "hwaccels", "pixel_formats")}
    expected = {c for d in report["devices"] for c in d["encoders"]
                if d["kind"] != "cpu" or c in ("libx264", "libx265", "libaom-av1", "libvpx-vp9")}
    if not all(hints.values()) or expected != set(hints["pixel_formats"]):
        return
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
            staging = Path(tmp.name)
        try:
            staging.write_text(json.dumps(dict(key=key, **hints)), encoding="utf8")
            os.replace(staging, path)
        finally:
            staging.unlink(missing_ok=True)
    except OSError:
        pass


def _codec_metadata(executable, report):
    # Decoder and pixel-format lists are hints. Never block packet copying
    # or software execution when an optional inventory query fails.
    for flag, key in (("-decoders", "decoders"), ("-hwaccels", "hwaccels")):
        try:
            result = _run([executable, "-hide_banner", flag], timeout=10)
        except (OSError, subprocess.TimeoutExpired):
            continue
        if result.returncode:
            continue
        if key == "decoders":
            report[key] = sorted(set(re.findall(r"^\s*[VA][.A-Z]{5}\s+([\w-]+)", result.stdout, re.MULTILINE)))
        else:
            report[key] = [line.strip() for line in result.stdout.splitlines() if re.fullmatch(r"\w+", line.strip())]
    pixels = {}
    for device in report["devices"]:
        for encoder in device["encoders"]:
            if encoder in pixels or device["kind"] == "cpu" and encoder not in ("libx264", "libx265", "libaom-av1", "libvpx-vp9"):
                continue
            try:
                formats = encoder_pixels(executable, encoder)
                if formats:
                    pixels[encoder] = formats
            except (OSError, subprocess.TimeoutExpired):
                continue
    report["pixel_formats"] = pixels


def _run(args: list[str], timeout: float = 12) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace",
        timeout=timeout, creationflags=CREATE_NO_WINDOW, check=False,
    )


def _resolve_executable(name: str) -> str:
    from .components import EXTRAS, external
    if name in EXTRAS:
        return external(name)
    found = shutil.which(str(name))
    if found:
        return str(Path(found).resolve())
    path = Path(name).expanduser()
    return str(path.resolve()) if path.is_file() else ""


def _nvidia_smi() -> str:
    found = _resolve_executable("nvidia-smi")
    if not found and os.name == "nt":
        path = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "nvidia-smi.exe"
        if path.is_file():
            return str(path)
    return found


def _nvidia_rows(fields: list[str]) -> list[list[str]]:
    binary = _nvidia_smi()
    if not binary:
        return []
    try:
        result = _run([
            binary, "--query-gpu=" + ",".join(fields),
            "--format=csv,noheader,nounits",
        ], timeout=5)
        if result.returncode:
            return []
        return [[cell.strip() for cell in row]
                for row in csv.reader(io.StringIO(result.stdout)) if len(row) == len(fields)]
    except (OSError, subprocess.TimeoutExpired):
        return []


def _cuda_devices() -> list[dict[str, Any]] | None:
    """Read CUDA ordinals used by NVENC, instead of assuming nvidia-smi order.

    This also respects CUDA_VISIBLE_DEVICES. PCI/smi order and CUDA order can
    differ on a machine with multiple unlike GPUs.
    """
    if os.name != "nt" and not sys.platform.startswith("linux"):
        return None
    try:
        if os.name == "nt":
            driver_path = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "nvcuda.dll"
            cuda = ctypes.WinDLL(str(driver_path))
        else:
            cuda = ctypes.CDLL("libcuda.so.1")
        cuda.cuInit.argtypes = [ctypes.c_uint]
        cuda.cuInit.restype = ctypes.c_int
        if cuda.cuInit(0):
            return None
        cuda.cuDeviceGetCount.argtypes = [ctypes.POINTER(ctypes.c_int)]
        cuda.cuDeviceGetCount.restype = ctypes.c_int
        cuda.cuDeviceGet.argtypes = [ctypes.POINTER(ctypes.c_int), ctypes.c_int]
        cuda.cuDeviceGet.restype = ctypes.c_int
        cuda.cuDeviceGetName.argtypes = [ctypes.c_char_p, ctypes.c_int, ctypes.c_int]
        cuda.cuDeviceGetName.restype = ctypes.c_int
        cuda.cuDeviceGetPCIBusId.argtypes = [ctypes.c_char_p, ctypes.c_int, ctypes.c_int]
        cuda.cuDeviceGetPCIBusId.restype = ctypes.c_int
        count = ctypes.c_int()
        if cuda.cuDeviceGetCount(ctypes.byref(count)):
            return None
        devices = []
        for ordinal in range(min(count.value, 64)):
            device = ctypes.c_int()
            name, pci = ctypes.create_string_buffer(256), ctypes.create_string_buffer(32)
            if cuda.cuDeviceGet(ctypes.byref(device), ordinal) or cuda.cuDeviceGetName(name, 256, device.value):
                continue
            cuda.cuDeviceGetPCIBusId(pci, 32, device.value)
            devices.append({"name": name.value.decode("utf-8", errors="replace"), "kind": "nvenc",
                            "index": ordinal, "pci_bus_id": pci.value.decode("ascii", errors="replace")})
        return devices
    except (OSError, AttributeError, ValueError):
        return None


def _dxgi_adapters() -> list[dict[str, Any]]:
    """Enumerate DirectX adapter indices without relying on WMI ordering.

    IDXGIFactory1.EnumAdapters1 is the index namespace used by FFmpeg's
    d3d11va child devices. NVIDIA's CUDA/NVENC index namespace is separate.
    """
    if os.name != "nt":
        return []

    class GUID(ctypes.Structure):
        _fields_ = [("data", ctypes.c_ubyte * 16)]

    class LUID(ctypes.Structure):
        _fields_ = [("low", ctypes.c_uint32), ("high", ctypes.c_int32)]

    class AdapterDesc(ctypes.Structure):
        _fields_ = [
            ("description", ctypes.c_wchar * 128),
            ("vendor", ctypes.c_uint32), ("device", ctypes.c_uint32),
            ("subsystem", ctypes.c_uint32), ("revision", ctypes.c_uint32),
            ("video_memory", ctypes.c_size_t), ("system_memory", ctypes.c_size_t),
            ("shared_memory", ctypes.c_size_t), ("luid", LUID),
            ("flags", ctypes.c_uint32),
        ]

    def method(pointer: ctypes.c_void_p, slot: int, result_type: Any, *arg_types: Any) -> Any:
        table = ctypes.cast(pointer, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
        return ctypes.WINFUNCTYPE(result_type, ctypes.c_void_p, *arg_types)(table[slot])

    factory = ctypes.c_void_p()
    adapters: list[dict[str, Any]] = []
    try:
        dll = ctypes.WinDLL("dxgi")
        create = dll.CreateDXGIFactory1
        create.argtypes = [ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p)]
        create.restype = ctypes.c_long
        iid = GUID((ctypes.c_ubyte * 16).from_buffer_copy(
            uuid.UUID("770aae78-f26f-4dba-a829-253c83d1b387").bytes_le))
        if create(ctypes.byref(iid), ctypes.byref(factory)) < 0:
            return []
        for index in range(32):
            adapter = ctypes.c_void_p()
            result = method(factory, 12, ctypes.c_long, ctypes.c_uint32,
                            ctypes.POINTER(ctypes.c_void_p))(factory, index, ctypes.byref(adapter))
            if result < 0:
                break
            try:
                desc = AdapterDesc()
                result = method(adapter, 10, ctypes.c_long, ctypes.POINTER(AdapterDesc))(
                    adapter, ctypes.byref(desc))
                if result >= 0 and not desc.flags & 2:  # DXGI_ADAPTER_FLAG_SOFTWARE
                    adapters.append({"index": index, "name": desc.description,
                                     "vendor_id": desc.vendor})
            finally:
                method(adapter, 2, ctypes.c_ulong)(adapter)
    except (OSError, AttributeError, ValueError):
        return []
    finally:
        if factory.value:
            method(factory, 2, ctypes.c_ulong)(factory)
    return adapters


def _linux_intel_devices(root=Path("/sys/class/drm")):
    devices = []
    for render in sorted(root.glob("renderD*")):
        try:
            vendor = int((render / "device" / "vendor").read_text().strip(), 16)
            index = int(render.name.removeprefix("renderD"))
        except (OSError, ValueError):
            continue
        if vendor == 0x8086:
            node = "/dev/dri/" + render.name
            devices.append({"name": "Intel QSV · " + render.name, "kind": "qsv",
                            "index": index, "render_node": node})
    return devices


def device_options(device: dict[str, Any]) -> dict[str, list[str]]:
    """Return options for selecting the same physical encoder tested here.

    input_args precede -i; encoder_args follow -c:v. No pixel conversion,
    scaling or frame-rate change is requested by this helper.
    """
    kind = device.get("kind", "cpu")
    index = int(device.get("index", -1))
    result: dict[str, list[str]] = {"input_args": [], "encoder_args": []}
    if kind == "nvenc" and index >= 0:
        result["encoder_args"] = ["-gpu", str(index)]
    elif kind == "qsv" and index >= 0 and os.name == "nt":
        result["input_args"] = [
            "-init_hw_device",
            f"qsv=compressor_qsv:hw,child_device={index},child_device_type=d3d11va",
        ]
    elif kind == "qsv" and sys.platform.startswith("linux"):
        node = device.get("render_node")
        suffix = f":hw,child_device={node},child_device_type=vaapi" if node else ":hw"
        result["input_args"] = ["-init_hw_device", "qsv=compressor_qsv" + suffix]
    elif kind == "amf" and index >= 0 and os.name == "nt":
        result["input_args"] = ["-init_hw_device", f"d3d11va=compressor_amf:{index}"]
    elif kind == "videotoolbox":
        result["encoder_args"] = ["-allow_sw", "0"]
    return result


def _test_encoder(ffmpeg: str, encoder: str, device: dict[str, Any]) -> tuple[bool, str]:
    options = device_options(device)
    command = [
        ffmpeg, "-hide_banner", "-nostdin", "-loglevel", "error",
        *options["input_args"], "-f", "lavfi", "-i", "color=c=black:s=256x256:r=30",
        "-frames:v", "3", "-an", "-vf", "format=nv12", "-c:v", encoder,
        *options["encoder_args"], "-b:v", "500k", "-f", "null", "-",
    ]
    try:
        result = _run(command, timeout=15)
        if result.returncode == 0:
            return True, "微型编码实测通过（8 bit 4:2:0；源文件能力需单独校验）"
        message = " ".join(result.stderr.strip().splitlines())
        return False, message[-900:] or f"FFmpeg 退出码 {result.returncode}"
    except subprocess.TimeoutExpired:
        return False, "硬件编码测试超过 15 秒，已终止测试进程"
    except OSError as exc:
        return False, str(exc)


def detect_capabilities(ffmpeg: str = "ffmpeg") -> dict[str, Any]:
    """Discover encoders and test each physical GPU with bounded subprocesses.

    Call in a worker thread; on broken drivers each codec test can take 15s.
    ``encoders`` is the *compiled* list; ``device['encoders']`` contains only
    successful hardware tests (or compiled software encoders for the CPU).
    """
    executable = _resolve_executable(ffmpeg)
    sibling = Path(executable).with_name("ffprobe.exe" if os.name == "nt" else "ffprobe") if executable else None
    probe = str(sibling) if sibling and sibling.is_file() else _resolve_executable("ffprobe")
    report: dict[str, Any] = {
        "ffmpeg": executable, "ffprobe": probe, "encoders": [], "devices": [],
        "notes": [
            "硬件实测仅证明该编码器能处理测试格式；分辨率、色深、色度采样等仍须按源视频校验。",
            "占用百分比是进程运行时间预算，不能保证任务管理器中的 CPU 或 GPU 百分比。",
            "混合队列在 CPU 和多块 GPU 之间分配任务；单视频并行会按帧分段，并在合并后验证所有帧与时间轴。",
        ],
    }
    if not executable:
        report["notes"].append("未找到 FFmpeg，请安装 FFmpeg 和 FFprobe，并加入 PATH。")
        return report
    if not probe:
        report["notes"].append("未找到 ffprobe，无法分析源媒体。")
    try:
        result = _run([executable, "-hide_banner", "-encoders"], timeout=10)
        if result.returncode:
            report["notes"].append("无法读取 FFmpeg 编码器列表：" + result.stderr[-500:])
            return report
        encoders = sorted(set(re.findall(r"^\s*[VAS][.A-Z]{5}\s+([\w-]+)", result.stdout, re.MULTILINE)))
    except (OSError, subprocess.TimeoutExpired) as exc:
        report["notes"].append("FFmpeg 检测失败：" + str(exc))
        return report
    report["encoders"] = encoders
    cpu_codecs = [codec for codec in _SOFTWARE_CODECS if codec in encoders]
    report["devices"].append({
        "name": "CPU · 软解软编", "kind": "cpu", "index": 0,
        "usable": bool(cpu_codecs), "reason": "软件编码器已编译；具体源格式在编码前校验",
        "encoders": cpu_codecs, "encoder_errors": {},
    })
    candidates: list[dict[str, Any]] = []
    if sys.platform.startswith("linux"):
        candidates.extend(_linux_intel_devices())
    adapters = _dxgi_adapters()
    cuda_devices = _cuda_devices()
    nvidia = _nvidia_rows(["index", "name"]) if cuda_devices is None else []
    if cuda_devices is not None:
        candidates.extend(cuda_devices)
    else:
        for row in nvidia:
            try:
                candidates.append({"name": row[1], "kind": "nvenc", "index": int(row[0])})
            except ValueError:
                continue
        if nvidia:
            report["notes"].append("未能读取 CUDA 设备顺序，暂使用 nvidia-smi 编号；自定义 CUDA 可见设备或不同型号多卡时请核对物理设备。")
    for adapter in adapters:
        kind = {0x8086: "qsv", 0x1002: "amf"}.get(adapter["vendor_id"])
        if kind:
            candidates.append({"name": adapter["name"], "kind": kind, "index": adapter["index"]})
    if cuda_devices is None and not nvidia and any(a["vendor_id"] == 0x10DE for a in adapters):
        candidates.append({"name": "NVIDIA 默认设备（索引 0）", "kind": "nvenc", "index": 0})
        report["notes"].append("nvidia-smi 不可用，只测试默认 NVIDIA 设备，无法可靠枚举多张 NVIDIA GPU。")
    if not adapters:
        # No reliable adapter inventory: test runtime defaults, never invent
        # physical device names or claim a multi-GPU mapping.
        present = {device["kind"] for device in candidates}
        for kind, codecs in _HARDWARE_CODECS.items():
            if kind == "videotoolbox" and sys.platform != "darwin":
                continue
            if kind not in present and any(codec in encoders for codec in codecs):
                candidates.append({"name": f"{kind.upper()} 默认设备", "kind": kind,
                                   "index": 0 if kind == "nvenc" else -1})
        if os.name == "nt":
            report["notes"].append("未能枚举 DirectX 适配器，非 NVIDIA 后端仅验证默认设备。")
    for device in candidates:
        supported: list[str] = []
        errors: dict[str, str] = {}
        for codec in _HARDWARE_CODECS[device["kind"]]:
            if codec not in encoders:
                errors[codec] = "当前 FFmpeg 未编译此编码器"
                continue
            passed, reason = _test_encoder(executable, codec, device)
            if passed:
                supported.append(codec)
            else:
                errors[codec] = reason
        device.update({
            "usable": bool(supported), "encoders": supported, "encoder_errors": errors,
            "reason": ("实测可用：" + "、".join(supported)) if supported else
                      "未通过硬件编码测试；详情见 encoder_errors",
        })
        device.update(device_options(device))
        report["devices"].append(device)
    if psutil is None:
        report["notes"].append("未安装 psutil，无法使用运行时间预算或 CPU 监控。")
    _inventory(executable, report)
    return report


class ResourceGovernor:
    """Duty-cycle a process tree, always resuming owned suspensions on exit.

    ``percent=100`` never suspends anything. Lower values allocate that fraction
    of each 0.5s period to execution. This is not a GPU wattage/utilization cap.
    Cancellation stops the governor and resumes the tree; the owner decides
    whether to terminate FFmpeg. ``stop()`` must precede waiting for termination.
    """

    def __init__(self, process: subprocess.Popen[Any], percent: float = 100,
                 cancel_event: threading.Event | None = None) -> None:
        self.process = process
        self.cancel_event = cancel_event
        self._stop_event = threading.Event()
        self._changed = threading.Event()
        self._lock = threading.RLock()
        self._suspended: dict[int, Any] = {}
        self._thread: threading.Thread | None = None
        self.percent = self._validate(percent)
        self.error: str | None = None

    @staticmethod
    def _validate(percent: float) -> float:
        value = float(percent)
        if not math.isfinite(value) or value < 1 or value > 100:
            raise ValueError("运行时间预算必须在 1–100% 之间")
        return value

    def set_percent(self, percent: float) -> None:
        value = self._validate(percent)
        if psutil is None and value < 100:
            raise RuntimeError("运行时间预算需要 psutil；请安装依赖后重试")
        with self._lock:
            self.percent = value
        self._changed.set()

    def start(self) -> "ResourceGovernor":
        if self._thread and self._thread.is_alive():
            return self
        if psutil is None and self.percent < 100:
            raise RuntimeError("运行时间预算需要 psutil；请安装依赖后重试")
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._loop, name=f"ffmpeg-budget-{self.process.pid}", daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        self._stop_event.set()
        self._changed.set()
        if self._thread and self._thread is not threading.current_thread():
            self._thread.join(timeout=3)
        self._resume()

    def __enter__(self) -> "ResourceGovernor":
        return self.start()

    def __exit__(self, *_: Any) -> None:
        self.stop()

    def _done(self) -> bool:
        return (self._stop_event.is_set() or
                bool(self.cancel_event and self.cancel_event.is_set()) or
                self.process.poll() is not None)

    def _wait(self, seconds: float) -> bool:
        deadline = time.monotonic() + seconds
        while not self._done():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            if self._changed.wait(min(remaining, 0.05)):
                self._changed.clear()
                return True
        return True

    def _suspend(self) -> None:
        if psutil is None:
            return
        with self._lock:
            try:
                root = psutil.Process(self.process.pid)
                # Freeze the parent first, then discover descendants. Only
                # resume processes actually suspended by this governor.
                targets = [root]
                for target in targets:
                    if target.pid in self._suspended:
                        continue
                    try:
                        if target.status() == psutil.STATUS_STOPPED:
                            continue
                        target.suspend()
                        self._suspended[target.pid] = target
                        if target.pid == root.pid:
                            targets.extend(root.children(recursive=True))
                    except psutil.NoSuchProcess:
                        continue
                    except psutil.Error as exc:
                        self.error = f"无法暂停进程 {target.pid}：{exc}"
            except psutil.NoSuchProcess:
                return
            except psutil.Error as exc:
                self.error = str(exc)

    def _resume(self) -> None:
        with self._lock:
            for pid, process in reversed(list(self._suspended.items())):
                try:
                    if process.is_running():
                        process.resume()
                except Exception as exc:
                    if psutil is not None and not isinstance(exc, psutil.NoSuchProcess):
                        self.error = f"无法恢复进程 {pid}：{exc}"
                        continue
                self._suspended.pop(pid, None)

    def _loop(self) -> None:
        try:
            while not self._done():
                if getattr(self.cancel_event, "paused", False):
                    self._suspend()
                    self._wait(.05)
                    continue
                self._resume()
                with self._lock:
                    fraction = getattr(self.cancel_event, "percent", self.percent) / 100
                if fraction >= 1 or psutil is None:
                    self._wait(0.2)
                    continue
                if self._wait(0.5 * fraction):
                    continue
                if self._done():
                    break
                self._suspend()
                self._wait(0.5 * (1 - fraction))
        except Exception as exc:
            self.error = str(exc)
        finally:
            self._resume()


def gpu_telemetry():
    """Prefer the driver API. Keep a bounded CLI fallback for other setups."""
    from .nvidia import nvml_readings

    readings = nvml_readings()
    if readings:
        return "NVML", readings

    def number(value: str, maximum=math.inf) -> float | None:
        try:
            parsed = float(value)
            return parsed if math.isfinite(parsed) and 0 <= parsed <= maximum else None
        except ValueError:
            return None

    for row in _nvidia_rows(["index", "name", "utilization.gpu", "utilization.encoder",
                             "memory.used", "memory.total", "utilization.decoder", "power.draw"]):
        try:
            index = int(row[0])
        except ValueError:
            continue
        readings.append({
            "index": index, "name": row[1], "kind": "nvenc",
            "gpu_percent": number(row[2], 100), "encoder_percent": number(row[3], 100),
            "memory_used_mib": number(row[4]), "memory_total_mib": number(row[5]),
            "decoder_percent": number(row[6], 100), "power_w": number(row[7]),
        })
    return "nvidia-smi" if readings else None, readings


def telemetry() -> dict[str, Any]:
    """System-wide readings. CPU first sample may be zero. Unavailable metrics are None."""
    report: dict[str, Any] = {"timestamp": time.time(), "cpu_percent": None, "memory_percent": None}
    if psutil is not None:
        report["cpu_percent"] = psutil.cpu_percent(interval=None)
        report["memory_percent"] = psutil.virtual_memory().percent
    report["gpu_source"], report["gpus"] = gpu_telemetry()
    return report
