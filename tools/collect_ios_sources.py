"""Collect the pinned iOS third-party sources and exact build recipe for a release."""
import argparse
import hashlib
import importlib.util
import json
from pathlib import Path
import re
from urllib.request import urlopen
from zipfile import ZIP_DEFLATED, ZIP_STORED, ZipFile, ZipInfo


def collect_ios_sources(folder: Path) -> Path:
    ios = Path(__file__).resolve().parents[1] / "mobile-local/ios"
    build = ios / "native_engine.py"
    spec = importlib.util.spec_from_file_location("native_engine", build)
    recipe = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(recipe)
    version = re.search(r'MARKETING_VERSION: "?([0-9]+\.[0-9]+\.[0-9]+)', (ios / "project.yml").read_text())[1]
    target = folder / f"FrameShrink-{version}-ios-engine-sources.zip"
    files = {"mobile-local/ios/" + name: (ios / name).read_bytes().replace(b"\r\n", b"\n")
             for name in ("ENGINE-NOTICE.txt", "native_engine.py", "project.yml")}
    files["SOURCES.json"] = (json.dumps(recipe.PINNED, sort_keys=True, indent=2) + "\n").encode()
    for name, (url, sha) in recipe.PINNED.items():
        with urlopen(url, timeout=90) as response:
            payload = response.read(20 * 1024 * 1024)
        if hashlib.sha256(payload).hexdigest() != sha:
            raise ValueError("Unexpected source digest for " + name)
        files["sources/" + url.split("/")[-1]] = payload
    files["SHA256SUMS"] = "".join(f"{hashlib.sha256(data).hexdigest()}  {name}\n"
                                   for name, data in sorted(files.items())).encode()
    with ZipFile(target, "x") as output:
        for name, data in sorted(files.items()):
            info = ZipInfo(name)
            info.create_system = 3
            info.external_attr = 0o100644 << 16
            output.writestr(info, data, ZIP_STORED if name.startswith("sources/") else ZIP_DEFLATED)
    with ZipFile(target) as checked:
        if checked.testzip() or set(checked.namelist()) != files.keys():
            raise ValueError("iOS source archive failed verification")
    return target


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    print(collect_ios_sources(parser.parse_args().directory))
