"""Build the native HarmonyOS candidate with DevEco in an ASCII-named staging tree."""
import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parent
parser = argparse.ArgumentParser()
parser.add_argument("--studio", type=Path, default=os.environ.get("DEVECO_STUDIO_HOME", "C:/Program Files/Huawei/DevEco Studio"))
parser.add_argument("--temp", type=Path, help="ASCII directory for DevEco build tools")
args = parser.parse_args()
studio = Path(args.studio).resolve()
env = {**os.environ, "DEVECO_STUDIO_HOME": str(studio), "DEVECO_SDK_HOME": str(studio / "sdk"),
       "NODE_HOME": str(studio / "tools/node"), "JAVA_HOME": str(studio / "jbr")}
hvigor = studio / ("tools/hvigor/bin/hvigorw.bat" if os.name == "nt" else "tools/hvigor/bin/hvigorw")
if not hvigor.is_file():
    parser.error("DevEco Studio missing; specify --studio")
npm = shutil.which("npm.cmd" if os.name == "nt" else "npm")
if not npm:
    parser.error("Install Node.js and npm to build the offline editor")
if not (ROOT / "node_modules/@ffmpeg/core/dist/esm/ffmpeg-core.wasm").is_file():
    subprocess.run([npm, "ci", "--ignore-scripts"], cwd=ROOT, check=True)
subprocess.run([npm, "run", "build"], cwd=ROOT, check=True)
with tempfile.TemporaryDirectory(prefix="frameshrink_harmony_", dir=args.temp) as temp:
    project = Path(temp) / "app"
    shutil.copytree(ROOT / "harmony", project, ignore=shutil.ignore_patterns("build", ".hvigor", ".idea", "local.properties", "oh_modules"))
    resources = project / "entry/src/main/resources/rawfile"
    resources.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(ROOT.parent / "LICENSE", resources / "LICENSE.txt")
    shutil.copytree(ROOT.parent / "dist/mobile-local", resources / "editor")
    print("SDK", json.loads((studio / "sdk/default/sdk-pkg.json").read_text(encoding="utf-8"))["data"]["displayName"], flush=True)
    subprocess.run([str(hvigor), "assembleHap", "--mode", "module", "-p", "product=default", "-p", "buildMode=debug", "--no-daemon"], cwd=project, env=env, check=True)
    result, = (project / "entry/build").rglob("*-unsigned.hap")
    out = ROOT.parent / "dist/mobile/FrameShrink-HarmonyOS-unsigned.hap"
    out.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(result, out)
    print(out)
