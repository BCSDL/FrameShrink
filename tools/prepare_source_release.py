"""Create a first-party source archive from a clean, committed snapshot."""
import argparse
import hashlib
from pathlib import Path
import subprocess
import sys
import tempfile
import zipfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def git(*arguments):
    return subprocess.check_output(["git", *arguments], cwd=ROOT)


def build():
    if git("status", "--porcelain", "--untracked-files=normal").strip():
        raise SystemExit("请先检查并提交要发布的源码，以便归档与提交完全一致。")
    from compressor import __version__ as version
    revision = git("rev-parse", "--short=12", "HEAD").decode().strip()
    folder = ROOT / "dist" / "source"
    folder.mkdir(parents=True, exist_ok=True)
    name = f"FrameShrink-{version}-{revision}-source"
    target = folder / (name + ".zip")
    blocked_suffixes = {".exe", ".dll", ".wasm", ".apk", ".hap", ".pfx", ".pem", ".p12", ".jks", ".keystore", ".mobileprovision", ".p7b", ".mp4", ".mkv", ".mov", ".log"}
    with tempfile.TemporaryDirectory(dir=folder) as temp:
        tmp = Path(temp) / "source.zip"
        subprocess.run(["git", "archive", "--format=zip", f"--prefix={name}/", "-o", str(tmp), "HEAD"], cwd=ROOT, check=True)
        with zipfile.ZipFile(tmp) as package:
            members = {Path(x).relative_to(name).as_posix() for x in package.namelist()}
            if not {"LICENSE", "README.md", "THIRD_PARTY.md"}.issubset(members):
                raise RuntimeError("归档缺少源码许可证或说明")
            for member in members:
                path = Path(member)
                if path.suffix.lower() in blocked_suffixes or set(path.parts) & {"test-output", "dist", "node_modules", ".git", ".gradle", ".env"}:
                    raise RuntimeError("归档中含本机产物或凭据文件，请检查 " + member)
        tmp.replace(target)
    checksum = hashlib.sha256(target.read_bytes()).hexdigest()
    target.with_suffix(".zip.sha256").write_text(f"{checksum}  {target.name}\n", encoding="ascii")
    print(target)


if __name__ == "__main__":
    argparse.ArgumentParser(description=__doc__).parse_args()
    build()
