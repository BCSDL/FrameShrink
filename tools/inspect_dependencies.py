"""Read-only PE dependency diagnostics for the local application bundle."""
from pathlib import Path
import ctypes
import os
import pefile

root = Path(__file__).resolve().parents[1] / "dist" / "FrameShrink" / "_internal"
files = {p.name.lower(): p for p in root.rglob("*") if p.suffix.lower() in (".dll", ".pyd")}
directories = [os.add_dll_directory(str(p)) for p in {x.parent for x in files.values()}]
for name in ("python3.dll", "shiboken6.abi3.dll", "Qt6Core.dll", "pyside6.abi3.dll", "QtCore.pyd"):
    path = files[name.lower()]
    try:
        ctypes.WinDLL(str(path))
        print("LOAD OK", name)
    except OSError as error:
        print("LOAD FAIL", name, error)
    pe = pefile.PE(str(path))
    for dependency in getattr(pe, "DIRECTORY_ENTRY_IMPORT", []):
        key = dependency.dll.decode().lower()
        if key != "icuuc.dll":
            continue
        dep_path = files.get(key) or Path(os.environ["SystemRoot"]) / "System32" / key
        if not dep_path.is_file() or key.startswith(("api-ms-", "ext-ms-")):
            continue
        dep_pe = pefile.PE(str(dep_path))
        exports = {entry.name for entry in getattr(getattr(dep_pe, "DIRECTORY_ENTRY_EXPORT", None), "symbols", [])}
        missing = [item.name for item in dependency.imports if item.name and item.name not in exports]
        if missing:
            print("MISSING SYMBOL", name, key, [x.decode(errors="replace") for x in missing][:6])
