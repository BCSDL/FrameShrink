"""Run iOS media checks and simulator tests in a disposable Xcode project."""
import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tools"))
from artifact_cleanup import scratch


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--native-engine", action="store_true")
    options = parser.parse_args()
    source = Path(__file__).resolve().parent
    with scratch("ios-simulator") as work:
        project = work / "mobile-local/ios"
        project.mkdir(parents=True)
        shutil.copy2(source.parents[1] / "LICENSE", work / "LICENSE")
        shutil.copy2(source / "project.yml", project)
        for name in ("Sources", "Tests", "UITests", "Fixtures"):
            shutil.copytree(source / name, project / name, ignore=shutil.ignore_patterns("*.mp4"))
        for script in ("make-fixtures.sh", "verify-timeline.sh"):
            subprocess.run(["bash", f"Fixtures/{script}"], cwd=project, check=True)
        if options.native_engine:
            from native_engine import make_fixture, prepare
            prepare(work, project, "iphonesimulator")
            make_fixture(project)
        subprocess.run(["xcodegen", "generate"], cwd=project, check=True)
        devices = json.loads(subprocess.check_output(
            ["xcrun", "simctl", "list", "devices", "available", "-j"]))["devices"]
        simulator = next(d["udid"] for runtime, group in devices.items() if ".iOS-" in runtime
                         for d in group if d["name"].startswith("iPhone"))
        if os.environ.get("GITHUB_ACTIONS") == "true":
            subprocess.run(["defaults", "write", "com.apple.iphonesimulator", "ConnectHardwareKeyboard",
                            "-bool", "NO"], check=True)
        subprocess.run([
            "xcodebuild", "-project", "FrameShrink.xcodeproj", "-scheme", "FrameShrink",
            "-configuration", "Debug", "-destination", f"platform=iOS Simulator,id={simulator}",
            "-derivedDataPath", str(work / "DerivedData"), "-parallel-testing-enabled", "NO",
            "CODE_SIGNING_ALLOWED=NO", "test",
        ], cwd=project, check=True)


if __name__ == "__main__":
    main()
