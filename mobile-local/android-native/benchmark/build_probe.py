"""Build the optional Android 10+ offline experiment driver with local Android SDK tools."""
import argparse
import os
from pathlib import Path
import subprocess
from zipfile import ZipFile, ZIP_DEFLATED


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path, help="New or existing disposable host build directory.")
    parser.add_argument("--sdk", type=Path, default=Path(os.environ.get("ANDROID_HOME") or Path.home()/"AppData/Local/Android/Sdk"))
    parser.add_argument("--keystore", type=Path, default=Path.home()/".android/debug.keystore", help="Must match the tested local APK.")
    args = parser.parse_args()
    here = Path(__file__).resolve().parent
    dest = args.output.resolve()
    dest.mkdir(parents=True, exist_ok=True)
    sdk = args.sdk.resolve()
    build = sorted((sdk/"build-tools").glob("*"), key=lambda x: tuple(map(int,x.name.split("."))) if all(i.isdigit() for i in x.name.split(".")) else (0,))[-1]
    android = sdk/"platforms/android-36/android.jar"
    def tool(name):
        return str(next(p for p in (build/name, build/(name+".exe"), build/(name+".bat")) if p.is_file()))
    def run(*cmd):
        subprocess.run([str(x) for x in cmd], cwd=dest, check=True)
    classes = dest/"classes"
    classes.mkdir(exist_ok=True)
    run("javac", "-encoding", "UTF-8", "--release", "8", "-cp", android, "-d", classes, *sorted(here.glob("*.java")))
    run("jar", "cf", dest/"classes.jar", "-C", classes, ".")
    dex = dest/"dex"
    dex.mkdir(exist_ok=True)
    run(tool("d8"), "--min-api", "29", "--lib", android, "--output", dex, dest/"classes.jar")
    unsigned = dest/"resources.apk"
    run(tool("aapt2"), "link", "-I", android, "--manifest", here/"AndroidManifest.xml", "-o", unsigned)
    with ZipFile(unsigned, "a", ZIP_DEFLATED) as archive:
        archive.write(dex/"classes.dex", "classes.dex")
    run(tool("zipalign"), "-f", "4", unsigned, dest/"aligned.apk")
    run(tool("apksigner"), "sign", "--ks", args.keystore, "--ks-key-alias", "androiddebugkey",
        "--ks-pass", "pass:android", "--key-pass", "pass:android", "--out", dest/"experiment.apk", dest/"aligned.apk")
    print(dest/"experiment.apk")


if __name__ == "__main__":
    main()
