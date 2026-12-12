"""Create compact signed-for-local-testing and unsigned-for-distribution APKs."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--gradle", default="gradle")
    args = p.parse_args()
    gradle = shutil.which(args.gradle)
    if not gradle:
        p.error("Gradle 9.1 is required.")
    here = Path(__file__).resolve().parent
    # ndk-build on Windows can misdecode non-ASCII project paths. Stage the
    # small build inputs only. Gradle still uses the user's normal SDK/cache/key.
    with tempfile.TemporaryDirectory(prefix="frameshrink-native-") as temp:
        project = here
        if os.name == "nt" and not str(here).isascii():
            root = Path(temp)
            project = root / "mobile-local" / "android-native"
            project.mkdir(parents=True)
            shutil.copytree(here / "src", project / "src")
            for name in ("build.gradle", "settings.gradle", "gradle.properties", "proguard-rules.pro",
                         "APACHE-2.0.txt", "LICENSES.txt"):
                shutil.copy2(here / name, project / name)
            (root / "compressor").mkdir()
            shutil.copy2(here.parents[1] / "compressor/__init__.py", root / "compressor/__init__.py")
            shutil.copy2(here.parents[1] / "LICENSE", root / "LICENSE")
        subprocess.run([gradle, "--console=plain", "assembleLocal", "assembleRelease"], cwd=project, check=True)
        collect(project, here.parents[1])


def collect(project, root):
    for variant, label in (("local", "local"), ("release", "unsigned")):
        directory = project / "build/outputs/apk" / variant
        el = json.loads((directory / "output-metadata.json").read_text(encoding="utf-8"))["elements"][0]
        version = el["versionName"]
        out = root / "dist" / version / "Android" / f"FrameShrink-{version}-android-system-{label}.apk"
        out.parent.mkdir(exist_ok=True, parents=True)
        shutil.copyfile(directory / el["outputFile"], out)
        with out.open("rb") as data:
            digest = hashlib.file_digest(data, "sha256").hexdigest()
        out.with_suffix(".apk.sha256").write_text(f"{digest}  {out.name}\n", encoding="ascii")
        print(out)


if __name__ == "__main__":
    main()
