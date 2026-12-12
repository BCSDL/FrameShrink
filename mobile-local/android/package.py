"""Build the offline APK from clean npm dependencies and a local Android SDK."""
import argparse
import hashlib
import json
from pathlib import Path
import shutil
import subprocess


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--gradle", default="gradle", help="Gradle 9.1 path")
    parser.add_argument("--release", action="store_true", help="Build unsigned release for the publisher's key")
    parser.add_argument("--download-engine", action="store_true", help="Fetch the verified engine on first use")
    args = parser.parse_args()
    here = Path(__file__).resolve().parent
    root = here.parents[1]
    npm = shutil.which("npm.cmd") or shutil.which("npm")
    gradle = shutil.which(args.gradle)
    if not gradle or not npm:
        parser.error("Install Node/npm and Gradle 9.1 or pass --gradle /path/to/gradle.")
    subprocess.run([npm, "ci", "--ignore-scripts"], cwd=here.parent, check=True)
    subprocess.run([npm, "run", "build"], cwd=here.parent, check=True)
    variant = "release" if args.release else ("local" if args.download_engine else "debug")
    flavor = "download" if args.download_engine else "bundled"
    subprocess.run([gradle, "--console=plain", "assemble" + flavor.capitalize() + variant.capitalize()], cwd=here, check=True)
    artifacts = here / "build/outputs/apk" / flavor / variant
    metadata = json.loads((artifacts / "output-metadata.json").read_text(encoding="utf-8"))
    element = metadata["elements"][0]
    apk = artifacts / element["outputFile"]
    version = element["versionName"]
    dest = root / "dist" / version / "Android"
    dest.mkdir(parents=True, exist_ok=True)
    edition = "editor-" if args.download_engine else ""
    label = "unsigned" if args.release else variant
    name = f"FrameShrink-{version}-android-{edition}{label}.apk"
    result = dest / name
    shutil.copyfile(apk, result)
    with result.open("rb") as data:
        digest = hashlib.file_digest(data, "sha256").hexdigest()
    (dest / (name + ".sha256")).write_text(f"{digest}  {name}\n", encoding="ascii")
    print(result)


if __name__ == "__main__":
    main()
