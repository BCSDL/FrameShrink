"""Create a first-party source archive from a clean, committed snapshot."""
import argparse
import hashlib
from pathlib import Path
import subprocess
import sys
import zipfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from tools.artifact_cleanup import publish_files, scratch


def git(*arguments):
    return subprocess.check_output(["git", *arguments], cwd=ROOT)


def build():
    if git("status", "--porcelain", "--untracked-files=normal").strip():
        raise SystemExit("请先检查并提交要发布的源码，以便归档与提交完全一致。")
    from compressor import __version__ as version
    revision = git("rev-parse", "--short=12", "HEAD").decode().strip()
    folder = ROOT / "dist" / "source"
    name = f"FrameShrink-{version}-{revision}-source"
    blocked_suffixes = {".exe", ".dll", ".wasm", ".apk", ".hap", ".pfx", ".pem", ".p12", ".jks", ".keystore", ".mobileprovision", ".p7b", ".mp4", ".mkv", ".mov", ".log"}
    blocked_suffixes.update({".ipa", ".p8", ".pairing", ".mobiledevicepairing"})
    with scratch("source") as workspace:
        tmp = workspace / (name + ".zip")
        subprocess.run(["git", "archive", "--format=zip", f"--prefix={name}/", "-o", str(tmp), revision], cwd=ROOT, check=True)
        with zipfile.ZipFile(tmp) as package:
            if package.testzip():
                raise RuntimeError("源码归档校验失败")
            members = {Path(x).relative_to(name).as_posix() for x in package.namelist()}
            if not {"LICENSE", "README.md", "THIRD_PARTY.md"}.issubset(members):
                raise RuntimeError("归档缺少源码许可证或说明")
            for member in members:
                path = Path(member)
                if path.suffix.lower() in blocked_suffixes or set(path.parts) & {"test-output", "dist", "node_modules", ".git", ".gradle", ".env"}:
                    raise RuntimeError("归档中含本机产物或凭据文件，请检查 " + member)
        checksum = hashlib.sha256(tmp.read_bytes()).hexdigest()
        sidecar = tmp.with_suffix(".zip.sha256")
        sidecar.write_text(f"{checksum}  {tmp.name}\n", encoding="ascii")
        publish_files([tmp, sidecar], folder, family="source", version=version)
    print(folder / tmp.name)


if __name__ == "__main__":
    argparse.ArgumentParser(description=__doc__).parse_args()
    build()
