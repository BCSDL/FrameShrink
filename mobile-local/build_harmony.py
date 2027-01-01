"""Build the native HarmonyOS candidate with DevEco in an ASCII-named staging tree."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
from zipfile import ZipFile

from package_tools import build_editor, package_work
from artifact_cleanup import publish_files, publish_lock


def hap_version(path):
    with ZipFile(path) as archive:
        metadata = json.loads(archive.read("module.json"))
        app = metadata["app"]
        version = app["versionName"]
        required = {"ets/modules.abc", "resources/rawfile/editor/index.html",
                    "resources/rawfile/editor/vendor/ffmpeg-core.wasm"}
        if tuple(map(int, version.split("."))) >= (0, 2, 11):
            required.update({"libs/arm64-v8a/libfscodecs.so", "libs/x86_64/libfscodecs.so"})
        if tuple(map(int, version.split("."))) >= (0, 2, 18):
            required.add("resources/rawfile/editor/merge.js")
        if tuple(map(int, version.split("."))) >= (0, 2, 16):
            required.add("resources/rawfile/LICENSE.txt")
            if (not app.get("versionCode", 0) >= 216 or metadata["module"].get("requestPermissions")
                    or app.get("debug", False) or any(not archive.getinfo(name).file_size for name in required)):
                raise ValueError("Unexpected HarmonyOS build mode, permissions or empty payload.")
        if (app["bundleName"] != "org.frameshrink.mobile" or not re.fullmatch(r"\d+\.\d+\.\d+", version)
                or not required.issubset(archive.namelist()) or archive.testzip() is not None):
            raise ValueError("Failed to validate the FrameShrink HAP.")
        return version


def publish_hap(result, work):
    version = hap_version(result)
    dist = ROOT.parent / "dist"
    alias = dist / "mobile/FrameShrink-HarmonyOS-unsigned.hap"
    staged = work / alias.name
    result.replace(staged)
    with staged.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    checksum = staged.with_suffix(".hap.sha256")
    checksum.write_bytes(f"{digest}  {staged.name}\n".encode("ascii"))
    published, _ = publish_files([staged, checksum], dist / version / "HarmonyOS",
                                 family="harmony-unsigned", version=version)
    # Keep the original download path usable without storing another large copy.
    with publish_lock():
        if alias.parent.resolve() != alias.parent or alias.is_symlink():
            raise ValueError("Unexpected link in the HarmonyOS output path.")
        alias.parent.mkdir(parents=True, exist_ok=True)
        if alias.exists():
            current = hap_version(alias)
            if tuple(map(int, current.split("."))) > tuple(map(int, version.split("."))):
                return published
        with tempfile.TemporaryDirectory(dir=alias.parent) as temp:
            link = Path(temp) / alias.name
            try:
                os.link(published, link)
            except OSError:
                shutil.copy2(published, link)
            link.replace(alias)
    return alias

ROOT = Path(__file__).resolve().parent
parser = argparse.ArgumentParser()
parser.add_argument("--studio", type=Path, default=os.environ.get("DEVECO_STUDIO_HOME", "C:/Program Files/Huawei/DevEco Studio"))
parser.add_argument("--temp", type=Path, help="ASCII directory for DevEco build tools")
parser.add_argument("--verify-only", action="store_true", help="Verify a staged build and clean it without publishing")
args = parser.parse_args()
studio = Path(args.studio).resolve()
env = {**os.environ, "DEVECO_STUDIO_HOME": str(studio), "DEVECO_SDK_HOME": str(studio / "sdk"),
       "NODE_HOME": str(studio / "tools/node"), "JAVA_HOME": str(studio / "jbr")}
# hvigor's HAP packager invokes the bare java executable. Limit the SDK
# path to these build subprocesses so the rest of the machine is unaffected.
env["PATH"] = str(studio / "jbr/bin") + os.pathsep + os.environ.get("PATH", "")
hvigor = studio / ("tools/hvigor/bin/hvigorw.bat" if os.name == "nt" else "tools/hvigor/bin/hvigorw")
ohpm = studio / ("tools/ohpm/bin/ohpm.bat" if os.name == "nt" else "tools/ohpm/bin/ohpm")
if not hvigor.is_file() or not ohpm.is_file():
    parser.error("DevEco Studio missing; specify --studio")
with package_work("harmony", args.temp) as work:
    editor = build_editor(work)
    project = work / "app"
    shutil.copytree(ROOT / "harmony", project, ignore=shutil.ignore_patterns("build", ".hvigor", ".idea", "local.properties", "oh_modules"))
    resources = project / "entry/src/main/resources/rawfile"
    resources.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(ROOT.parent / "LICENSE", resources / "LICENSE.txt")
    shutil.copytree(editor, resources / "editor")
    print("SDK", json.loads((studio / "sdk/default/sdk-pkg.json").read_text(encoding="utf-8"))["data"]["displayName"], flush=True)
    # Resolve the native module's local ArkTS declarations only in staging.
    subprocess.run([str(ohpm), "install"], cwd=project, env=env, check=True)
    subprocess.run([str(hvigor), "assembleHap", "--mode", "module", "-p", "product=default", "-p", "buildMode=release", "--no-daemon"], cwd=project, env=env, check=True)
    result, = (project / "entry/build").rglob("*-unsigned.hap")
    expected = json.loads((project / "AppScope/app.json5").read_text(encoding="utf-8"))["app"]
    with ZipFile(result) as package:
        actual = json.loads(package.read("module.json"))["app"]
    if any(actual.get(key) != expected[key] for key in ("versionCode", "versionName", "bundleName")):
        raise ValueError("The HAP and AppScope metadata differ.")
    version = hap_version(result)
    with ZipFile(result) as package:
        for abi in ("arm64-v8a", "x86_64"):
            code = package.read(f"libs/{abi}/libfscodecs.so")
            for symbol in (b"OH_AVSource_CreateWithFD", b"OH_AVDemuxer_ReadSampleBuffer",
                           b"OH_AVMuxer_WriteSampleBuffer", b"OH_AVCodec_GetCapabilityByCategory"):
                if symbol not in code:
                    raise ValueError(f"Missing AVCodec Kit API {symbol!r} for {abi}")
    print(f"Verified HarmonyOS {version} AVCodec Kit on arm64-v8a and x86_64")
    if not args.verify_only:
        print(publish_hap(result, work))
