"""Create compact signed-for-local-testing and unsigned-for-distribution APKs."""
import argparse
import hashlib
import json
from pathlib import Path
import shutil
import subprocess


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--gradle", default="gradle")
    args = p.parse_args()
    gradle = shutil.which(args.gradle)
    if not gradle:
        p.error("Gradle 9.1 is required.")
    here = Path(__file__).resolve().parent
    subprocess.run([gradle, "--console=plain", "assembleLocal", "assembleRelease"], cwd=here, check=True)
    for variant, label in (("local", "local"), ("release", "unsigned")):
        directory = here / "build/outputs/apk" / variant
        el = json.loads((directory / "output-metadata.json").read_text(encoding="utf-8"))["elements"][0]
        version = el["versionName"]
        out = here.parents[1] / "dist" / version / "Android" / f"FrameShrink-{version}-android-system-{label}.apk"
        out.parent.mkdir(exist_ok=True, parents=True)
        shutil.copyfile(directory / el["outputFile"], out)
        with out.open("rb") as data:
            digest = hashlib.file_digest(data, "sha256").hexdigest()
        out.with_suffix(".apk.sha256").write_text(f"{digest}  {out.name}\n", encoding="ascii")
        print(out)


if __name__ == "__main__":
    main()
