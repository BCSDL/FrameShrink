"""Locate the optional packet reader without altering FFmpeg discovery."""
from __future__ import annotations

import os
from pathlib import Path
import sys

NAME = "frameshrink-scan" + (".exe" if os.name == "nt" else "")
DIRECTORY = "frameshrink-scan"
MSYS2 = Path("C:/msys64/ucrt64/bin")


def _binary() -> Path | None:
    preference = os.environ.get("FRAMESHRINK_NATIVE_SCAN", "").strip()
    if preference.lower() in {"0", "off", "no", "false"}:
        return None
    if preference:
        candidates = [Path(preference)]
    else:
        base = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parents[1]))
        candidates = [base / DIRECTORY / NAME, base / "bin" / NAME]
        if sys.prefix != sys.base_prefix:
            candidates.append(Path(sys.prefix) / DIRECTORY / NAME)
    for binary in candidates:
        try:
            if binary.is_absolute() and binary.is_file() and os.access(binary, os.X_OK):
                return binary
        except OSError:
            continue
    return None


def command(path: str, ffprobe: str = "ffprobe") -> list[str] | None:
    """Use a configured absolute path, the app bundle, or our private venv.

    Don't search PATH, the working directory, or directories containing media.
    Running as a subprocess preserves cancellation, pause and throttling.
    """
    del ffprobe
    binary = _binary()
    try:
        if binary and Path(path).is_file():
            return [str(binary), str(Path(path).resolve())]
    except OSError:
        pass
    return None


def spawn_options(argv) -> dict:
    """Isolate just the Windows helper's DLL search from FFmpeg and Qt.

    The optional redistributable has its own FFmpeg libraries alongside the
    executable. A developer build can use an explicit SDK bin directory or
    MSYS2 UCRT64, without placing that directory on the application's PATH.
    """
    if os.name != "nt" or not argv:
        return {}
    binary = Path(argv[0])
    if not binary.is_absolute() or (binary.name.lower() != NAME and
                                     str(binary) != os.environ.get("FRAMESHRINK_NATIVE_SCAN")):
        return {}
    if binary != _binary():
        return {}
    folder = binary.parent.resolve()
    system = Path(os.environ["SystemRoot"])
    dirs = [system / "System32", system]
    if not (folder / "avformat-62.dll").is_file():
        override = os.environ.get("FRAMESHRINK_SCAN_RUNTIME", "")
        sdk = Path(override) if override else MSYS2
        if sdk.is_absolute() and os.pathsep not in str(sdk) and sdk.is_dir():
            dirs.insert(0, sdk)
    return {"cwd": str(folder), "env": dict(os.environ, PATH=os.pathsep.join(map(str, dirs)))}
