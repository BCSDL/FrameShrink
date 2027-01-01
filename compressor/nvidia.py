"""Optional driver APIs. No NVIDIA runtime is distributed with FrameShrink."""
from __future__ import annotations

import ctypes as c
from functools import lru_cache
from pathlib import Path
import sys
import sysconfig

_ERRORS = (AttributeError, ValueError, OSError, c.ArgumentError)
_U = c.c_uint32
_H = c.c_void_p


@lru_cache(maxsize=4)
def _driver(windows, linux):
    # Never load from the working directory or a user-supplied media directory.
    if sys.platform == "win32":
        folder = c.create_unicode_buffer(32768)
        size = c.windll.kernel32.GetSystemDirectoryW(folder, len(folder))
        if 0 < size < len(folder):
            return c.WinDLL(str(Path(folder.value) / windows), winmode=0x800)
    elif sys.platform.startswith("linux"):
        arch = sysconfig.get_config_var("MULTIARCH")
        for folder in (f"/usr/lib/{arch}", f"/lib/{arch}", "/usr/lib64", "/usr/lib",
                       "/usr/lib/wsl/lib", "/usr/local/nvidia/lib64", "/lib64", "/lib"):
            path = Path(folder) / linux
            if path.is_file():
                return c.CDLL(str(path))
    raise OSError("NVIDIA driver unavailable")


class _Memory(c.Structure):
    _fields_ = [(key, c.c_uint64) for key in ("total", "free", "used")]


class _MemoryV2(c.Structure):
    _fields_ = [("version", _U), ("total", c.c_uint64), ("reserved", c.c_uint64),
                ("free", c.c_uint64), ("used", c.c_uint64)]


class _Utilization(c.Structure):
    _fields_ = [("gpu", _U), ("memory", _U)]


def _query(lib, field, handle, *outputs):
    try:
        function = getattr(lib, "nvmlDeviceGet" + field)
        return function(handle, *(c.byref(x) for x in outputs)) == 0
    except _ERRORS:
        return False


def _percent(value):
    return value if 0 <= value <= 100 else None


def _sample(lib, handle, index):
    def engine(field):
        percent, interval = _U(), _U()
        if _query(lib, field, handle, percent, interval):
            return _percent(percent.value)
        return None

    name = c.create_string_buffer(128)
    try:
        if lib.nvmlDeviceGetName(handle, name, len(name)) != 0:
            name.value = b""
    except _ERRORS:
        pass
    usage, mw = _Utilization(), _U()
    gpu = _query(lib, "UtilizationRates", handle, usage)
    # On WDDM the older interface may fold driver reservations into used VRAM.
    memory = _MemoryV2(version=c.sizeof(_MemoryV2) | (2 << 24))
    mem = _query(lib, "MemoryInfo_v2", handle, memory)
    if not mem:
        memory = _Memory()
        mem = _query(lib, "MemoryInfo", handle, memory)
    mem = mem and memory.used <= memory.total and memory.total > 0
    power = _query(lib, "PowerUsage", handle, mw)
    return {
        "name": name.value.decode("utf8", "replace") or f"NVIDIA #{index}",
        # NVML indexes are for telemetry only. CUDA ordinals can differ.
        "kind": "nvenc", "index": index,
        "gpu_percent": _percent(usage.gpu) if gpu else None,
        "encoder_percent": engine("EncoderUtilization"),
        "decoder_percent": engine("DecoderUtilization"),
        "memory_used_mib": memory.used / 1048576 if mem else None,
        "memory_total_mib": memory.total / 1048576 if mem else None,
        "power_w": mw.value / 1000 if power else None,
    }


def nvml_readings():
    """Read physical GPUs, leaving individual unsupported metrics unknown.

    NVML reference-counts init/shutdown. Pair them for each on-demand sample
    so closing the monitor does not keep a laptop's discrete GPU awake.
    """
    try:
        lib = _driver("nvml.dll", "libnvidia-ml.so.1")
        shutdown = lib.nvmlShutdown
        if lib.nvmlInit_v2() != 0:
            return []
        try:
            count = _U()
            if lib.nvmlDeviceGetCount_v2(c.byref(count)) != 0:
                return []
            results = []
            for idx in range(min(count.value, 64)):
                handle = _H()
                if lib.nvmlDeviceGetHandleByIndex_v2(idx, c.byref(handle)) == 0 and handle.value:
                    results.append(_sample(lib, handle, idx))
            return results
        finally:
            shutdown()
    except _ERRORS:
        return []


def nvenc_version():
    """Query the maximum API version, not support for a particular stream."""
    try:
        lib = _driver("nvEncodeAPI64.dll" if c.sizeof(_H) == 8 else "nvEncodeAPI.dll",
                      "libnvidia-encode.so.1")
        result = _U()
        if lib.NvEncodeAPIGetMaxSupportedVersion(c.byref(result)) == 0 and result.value:
            return f"{result.value >> 4}.{result.value & 15}"
    except _ERRORS:
        pass
    return None


# Stable 88-byte CUVIDDECODECAPS ABI. All reserved fields must be zero.
class _DecodeCaps(c.Structure):
    _fields_ = [
        ("codec", _U), ("chroma", _U), ("depth_minus_8", _U), ("unused", _U * 3),
        ("supported", c.c_uint8), ("engines", c.c_uint8), ("formats", c.c_uint16),
        ("width", _U), ("height", _U), ("macroblocks", _U),
        ("min_width", c.c_uint16), ("min_height", c.c_uint16), ("tail", _U * 11),
    ]


def _decoder_labels(driver):
    supported = []
    for codec, label, depths in [(4, "H.264", (8, 10)), (8, "HEVC", (8, 10, 12)),
                                 (10, "VP9", (8, 10, 12)), (11, "AV1", (8, 10, 12))]:
        values = []
        for depth in depths:
            # chroma enum 1 means 4:2:0.
            caps = _DecodeCaps(codec=codec, chroma=1, depth_minus_8=depth - 8)
            if driver.cuvidGetDecoderCaps(c.byref(caps)) == 0 and caps.supported:
                values.append(str(depth))
        if values:
            supported.append(f"{label} {'/'.join(values)} 位")
    return " · ".join(supported)


def _with_cuda_devices(query):
    """Run a synchronous driver query, releasing the context on every exit."""
    lines = []
    try:
        cuda = _driver("nvcuda.dll", "libcuda.so.1")
        pop = cuda.cuCtxPopCurrent_v2
        release = cuda.cuDevicePrimaryCtxRelease_v2
        count = c.c_int()
        if cuda.cuInit(0) or cuda.cuDeviceGetCount(c.byref(count)):
            return []
        for idx in range(min(count.value, 64)):
            device, context = c.c_int(), _H()
            if cuda.cuDeviceGet(c.byref(device), idx):
                continue
            if cuda.cuDevicePrimaryCtxRetain(c.byref(context), device):
                continue
            try:
                if cuda.cuCtxPushCurrent_v2(context):
                    continue
                try:
                    value = query(idx, context)
                    if value:
                        lines.append(value)
                finally:
                    pop(c.byref(_H()))
            finally:
                release(device)
    except _ERRORS:
        pass
    return lines


def _nvdec():
    def query(idx, context):
        driver = _driver("nvcuvid.dll", "libnvcuvid.so.1")
        labels = _decoder_labels(driver)
        return f"CUDA #{idx} · NVDEC 4:2:0    {labels}" if labels else None
    return _with_cuda_devices(query)


def sdk_details():
    version = nvenc_version()
    lines = [f"驱动支持的最高 NVENC API 版本   {version}"] if version else []
    return "\n".join(lines + _nvdec())
