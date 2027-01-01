"""Read-only NVENC capability queries, opened explicitly by the user.

The x86-64 layouts below were checked with sizeof/offsetof against
nvEncodeAPI.h from FFmpeg/nv-codec-headers n12.2.72.0 and n13.0.19.0.
Only negotiate those API revisions. Do not infer hardware support from
the revision, model name, or whether FFmpeg has an encoder compiled in.
"""
from __future__ import annotations

import ctypes as c
import json
from pathlib import Path
import platform
import subprocess
import sys
from uuid import UUID

from .nvidia import _driver, _ERRORS, _H, _U, _with_cuda_devices, nvenc_version


class _Guid(c.Structure):
    _fields_ = [("a", _U), ("b", c.c_uint16), ("c", c.c_uint16), ("d", c.c_uint8 * 8)]


_CODECS = {
    UUID("6bc82762-4e63-4ca4-aa85-1e50f321f6bf").bytes_le: "H.264",
    UUID("790cdc88-4522-4d7b-9425-bda9975f7603").bytes_le: "HEVC",
    UUID("0a352289-0aa7-4759-862d-5d15cd16d254").bytes_le: "AV1",
}


class _Open(c.Structure):
    _fields_ = [("version", _U), ("device_type", _U), ("device", _H), ("reserved", _H),
                ("api_version", _U), ("reserved1", _U * 253), ("reserved2", _H * 64)]


class _Caps(c.Structure):
    _fields_ = [("version", _U), ("query", _U), ("reserved", _U * 62)]


_call = c.WINFUNCTYPE if sys.platform == "win32" else c.CFUNCTYPE


class _Functions(c.Structure):
    # NV_ENCODE_API_FUNCTION_LIST. Only declare signatures actually invoked.
    _fields_ = [
        ("version", _U), ("reserved", _U), ("legacy_open", _H),
        ("count", _call(c.c_int, _H, c.POINTER(_U))),
        ("profiles", _H * 2),
        ("guids", _call(c.c_int, _H, c.POINTER(_Guid), _U, c.POINTER(_U))),
        ("formats", _H * 2),
        ("caps", _call(c.c_int, _H, _Guid, c.POINTER(_Caps), c.POINTER(c.c_int))),
        ("other", _H * 19),
        ("destroy", _call(c.c_int, _H)),
        ("invalidate_refs", _H),
        ("open", _call(c.c_int, c.POINTER(_Open), c.POINTER(_H))),
        ("remaining", _H * 288),
    ]


def _known_layout():
    return (sys.platform in ("win32", "linux") and sys.byteorder == "little"
            and platform.machine().lower() in ("amd64", "x86_64")
            and (c.sizeof(_H), c.sizeof(_Guid), c.alignment(_Guid), c.sizeof(_Open),
                 c.sizeof(_Caps), c.sizeof(_Functions)) == (8, 16, 4, 1552, 256, 2552)
            and (_Open.device.offset, _Open.api_version.offset, _Caps.query.offset) == (8, 24, 4)
            and (_Functions.count.offset, _Functions.guids.offset, _Functions.caps.offset,
                 _Functions.destroy.offset, _Functions.open.offset) == (16, 40, 64, 224, 240))


def _api_version(version):
    if not version:
        return None
    maximum = tuple(map(int, version.split(".")))
    if maximum >= (13, 0):
        return 13
    if maximum >= (12, 2):
        return 12 | (2 << 24)
    return None


def _query_session(api, revision, context):
    """Return the advertised codecs and their independent limits for one GPU."""
    version = revision | 0x70010000  # NVENCAPI_STRUCT_VERSION(1)
    params = _Open(version=version, device_type=1, device=context, api_version=revision)
    session = _H()
    if api.open(c.byref(params), c.byref(session)) or not session.value:
        return []
    try:
        count = _U()
        if api.count(session, c.byref(count)) or not 0 < count.value <= 64:
            return []
        guids = (_Guid * count.value)()
        size = _U()
        if api.guids(session, guids, len(guids), c.byref(size)) or size.value > len(guids):
            return []
        result = []
        for i in range(size.value):
            guid = guids[i]
            name = _CODECS.get(bytes(guid))
            if not name:
                continue
            entry = {"codec": name}
            for key, index in (("max_width", 16), ("max_height", 17), ("max_macroblocks", 31),
                               ("yuv444", 33), ("ten_bit", 39)):
                param = _Caps(version=version, query=index)
                answer = c.c_int()
                v = None
                if api.caps(session, guid, c.byref(param), c.byref(answer)) == 0:
                    if key in ("ten_bit", "yuv444"):
                        if answer.value in (0, 1):
                            v = bool(answer.value)
                    elif answer.value > 0:
                        v = answer.value
                entry[key] = v
            result.append(entry)
        return result
    finally:
        api.destroy(session)


def query_encoders():
    """One transient driver session per visible CUDA device. No encoder setup."""
    if not _known_layout():
        return []
    try:
        revision = _api_version(nvenc_version())
        if not revision:
            return []
        driver = _driver("nvEncodeAPI64.dll", "libnvidia-encode.so.1")
        api = _Functions(version=revision | 0x70020000)  # NVENCAPI_STRUCT_VERSION(2)
        create = driver.NvEncodeAPICreateInstance
        create.argtypes = [c.POINTER(_Functions)]
        create.restype = c.c_int
        if create(c.byref(api)) or not all((api.open, api.destroy, api.count, api.guids, api.caps)):
            return []
        return _with_cuda_devices(lambda idx, context: {
            "cuda": idx, "encoders": _query_session(api, revision, context),
        })
    except _ERRORS:
        return []


def describe_encoders(devices):
    def capability(value):
        return "未知" if value is None else ("支持" if value else "不支持")

    lines = []
    for gpu in devices:
        prefix = f"CUDA #{gpu['cuda']}"
        if not gpu["encoders"]:
            lines.append(f"{prefix}  无法取得 NVENC 会话能力，驱动可能正忙。")
        for row in gpu["encoders"]:
            lines.append(f"{prefix}  {row['codec']}    10 位 {capability(row['ten_bit'])}    "
                         f"4:4:4 {capability(row['yuv444'])}    "
                         f"最大宽 {row['max_width'] or '—'}    最大高 {row['max_height'] or '—'}    "
                         f"每帧宏块上限 {row['max_macroblocks'] or '—'}")
    if lines:
        return "\n".join(lines)
    return "当前平台、设备或驱动暂无法查询 NVENC 会话能力。仍以实际编码检测为准。"


def report_stdout():
    """A windowed Windows bootloader may not have Python stdout even with a pipe."""
    payload = json.dumps(query_encoders(), ensure_ascii=True).encode("ascii")
    if sys.stdout is not None:
        sys.stdout.write(payload.decode("ascii"))
        sys.stdout.flush()
        return 0
    if sys.platform == "win32":
        kernel = c.windll.kernel32
        kernel.GetStdHandle.restype = _H
        handle = _H(kernel.GetStdHandle(-11))  # STD_OUTPUT_HANDLE
        written = _U()
        if (handle.value and kernel.GetFileType(handle) == 3  # FILE_TYPE_PIPE
                and kernel.WriteFile(handle, payload, len(payload), c.byref(written), None)
                and written.value == len(payload)):
            return 0
    return 1


def isolated_report():
    """Bound an opt-in probe so a busy or failing driver cannot interrupt a job."""
    if not _known_layout():
        return describe_encoders([])
    frozen = getattr(sys, "frozen", False)
    command = ([sys.executable, "--query-nvenc"] if frozen else
               [sys.executable, "-B", "-m", "compressor.nvenc_caps"])
    try:
        result = subprocess.run(
            command, timeout=10, check=True, stdin=subprocess.DEVNULL,
            cwd=None if frozen else Path(__file__).resolve().parent.parent,
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return describe_encoders(json.loads(result.stdout))
    except (subprocess.SubprocessError, OSError, ValueError, KeyError, TypeError):
        return describe_encoders([])


if __name__ == "__main__":
    raise SystemExit(report_stdout())
