"""Create compact signed-for-local-testing and unsigned-for-distribution APKs."""
import argparse
from pathlib import Path
import shutil
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from package_tools import package_work, publish_apks, stage_android


def stage_project(work):
    here = Path(__file__).resolve().parent
    project = stage_android(here, work)
    bridge = project.parent / "ios" / "Sources"
    bridge.mkdir(parents=True)
    for name in ("FSBridge.c", "FSBridge.h"):
        shutil.copy2(here.parent / "ios" / "Sources" / name, bridge / name)
    return project


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--gradle", default="gradle")
    args = p.parse_args()
    gradle = shutil.which(args.gradle)
    if not gradle:
        p.error("Gradle 9.1 is required.")
    # Keep Gradle and NDK intermediates isolated even on ASCII paths.
    with package_work("android-system") as work:
        project = stage_project(work)
        subprocess.run([gradle, "--console=plain", "assembleLocal", "assembleRelease"], cwd=project, check=True)
        output = project / "build/outputs/apk"
        publish_apks(project, [(output / "local", "local"), (output / "release", "unsigned")],
                     "android-system", "system-")


if __name__ == "__main__":
    main()
