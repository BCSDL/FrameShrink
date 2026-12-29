"""Offline Android release signing. Never creates a key or uploads APKs."""

from getpass import getpass
import hashlib
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from zipfile import ZipFile

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from package_tools import ROOT, _check_android_engine, android_tools, package_work, publish_files

VERSION = (HERE / "VERSION").read_text(encoding="utf8").strip()
NAME = f"FrameShrink-{VERSION}-android-system-"
STORE_PASS = "FRAMESHRINK_ANDROID_STORE_PASSWORD"
KEY_PASS = "FRAMESHRINK_ANDROID_KEY_PASSWORD"


def digest(apk):
    with apk.open("rb") as src:
        return hashlib.file_digest(src, "sha256").hexdigest()


def signer(apk, apksigner):
    output = subprocess.check_output([*apksigner, "verify", "--verbose", "--print-certs", apk], encoding="utf8", errors="replace")
    certs = re.findall(r"(?m)^(?:Signer #\d+|V[1-4](?:\.\d+)? Signer:) certificate SHA-256 digest: ([0-9a-fA-F]{64})$", output)
    if (len(set(certs)) != 1 or not re.search(r"(?m)^Number of signers: 1$", output)
            or "cn=android debug" in output.lower()):
        raise ValueError("Expected a single non-debug signing certificate.")
    return certs[0].lower()


def password(name):
    value = os.environ.get(name)
    if not value and sys.stdin.isatty():
        value = getpass(name + ": ")
    if not value:
        raise ValueError(f"Missing {name}.")
    return value


def sign_to(directory, work, *, prior=()):
    """Only sign the local release variant. Verify the exact build and key before publishing."""
    raw = os.environ.get("FRAMESHRINK_ANDROID_KEYSTORE", "")
    alias = os.environ.get("FRAMESHRINK_ANDROID_KEY_ALIAS", "")
    pin = os.environ.get("FRAMESHRINK_ANDROID_CERT_SHA256", "").replace(":", "").lower()
    if not raw or not alias or not re.fullmatch("[0-9a-f]{64}", pin):
        raise ValueError("Configure the Android keystore, alias and certificate SHA-256 per README.md.")
    store = Path(raw).expanduser().resolve()
    if not store.is_file() or store.is_relative_to(ROOT) or store.name.lower() == "debug.keystore":
        raise ValueError("Use a private release keystore outside the project.")
    tools = android_tools(HERE)
    apksigner = ["java", "-jar", tools / "lib/apksigner.jar"]
    aapt = tools / ("aapt.exe" if os.name == "nt" else "aapt")
    for existing in prior:
        if signer(existing, apksigner) != pin:
            raise ValueError("Existing signed release uses a different identity. Keep the original key.")
    unsigned = directory / (NAME + "unsigned.apk")
    staged = work / unsigned.name
    shutil.copyfile(unsigned, staged)
    if unsigned.with_suffix(".apk.sha256").read_text(encoding="ascii").split() != [digest(staged), unsigned.name]:
        raise ValueError("Unsigned APK checksum mismatch.")
    major, minor, patch = map(int, VERSION.split("."))
    code = major * 1000000 + minor * 1000 + patch
    info = subprocess.check_output([aapt, "dump", "badging", staged], encoding="utf8")
    expected = f"package: name='org.frameshrink.systemcodec' versionCode='{code}' versionName='{VERSION}'"
    if not info.startswith(expected + " ") or "application-debuggable" in info:
        raise ValueError("Unexpected app ID, version or build type.")
    with ZipFile(staged) as package:
        _check_android_engine(package)
        if package.testzip() is not None:
            raise ValueError("Invalid release APK.")
    if subprocess.run([*apksigner, "verify", staged], capture_output=True).returncode == 0:
        raise ValueError("Refusing to re-sign a signed APK.")
    signed = work / (NAME + "signed.apk")
    subprocess.run([*apksigner, "sign", "--ks", store, "--ks-key-alias", alias,
                    "--ks-pass", "env:" + STORE_PASS, "--key-pass", "env:" + KEY_PASS,
                    "--out", signed, staged], check=True, stdin=subprocess.DEVNULL,
                   env={**os.environ, STORE_PASS: password(STORE_PASS), KEY_PASS: password(KEY_PASS)})
    if signer(signed, apksigner) != pin:
        raise ValueError("Certificate mismatch. Nothing published.")
    checksum = signed.with_suffix(".apk.sha256")
    checksum.write_bytes(f"{digest(signed)}  {signed.name}\n".encode("ascii"))
    return [signed, checksum]


def main():
    directory = ROOT / "dist" / VERSION / "Android"
    with package_work("android-sign") as work:
        prior = (ROOT / "dist").glob("*/Android/FrameShrink-*-android-system-signed.apk")
        files = sign_to(directory, work, prior=prior)
        for path in publish_files(files, directory, family="android-system-signed", version=VERSION):
            print(path)


if __name__ == "__main__":
    main()
