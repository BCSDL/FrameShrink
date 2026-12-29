"""Exercise offline release signing against the staged build with a one-day throwaway key."""
import hashlib
import os
from pathlib import Path
import secrets
import subprocess
import sys
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from sign_release import KEY_PASS, NAME, ROOT, STORE_PASS, VERSION, package_work, sign_to


def verify():
    directory = ROOT / "dist" / VERSION / "Android"
    with package_work("android-sign-test") as work:
        key = work / "temporary.p12"
        password = secrets.token_hex(18)
        alias = "temporary"
        keytool = ["-alias", alias, "-storetype", "PKCS12", "-keystore", key, "-storepass:env", STORE_PASS]
        pin = "FRAMESHRINK_ANDROID_CERT_SHA256"
        with patch.dict(os.environ, {STORE_PASS: password, KEY_PASS: password,
                                    "FRAMESHRINK_ANDROID_KEYSTORE": str(key),
                                    "FRAMESHRINK_ANDROID_KEY_ALIAS": alias}):
            subprocess.run(["keytool", "-genkeypair", "-keyalg", "RSA", "-keysize", "2048",
                            "-validity", "1", "-dname", "CN=Temporary signing fixture", *keytool],
                           check=True, capture_output=True)
            cert = subprocess.check_output(["keytool", "-exportcert", *keytool])
            os.environ[pin] = hashlib.sha256(cert).hexdigest()
            good = work / "valid"
            good.mkdir()
            signed, digest = sign_to(directory, good)
            if signed.name != NAME + "signed.apk" or not digest.is_file():
                raise ValueError("Signed APK or checksum missing")
            bad = work / "invalid"
            bad.mkdir()
            os.environ[pin] = "00" * 32
            for prior in ([], [signed]):
                try:
                    sign_to(directory, bad, prior=prior)
                except ValueError as ex:
                    if str(ex).startswith(("Certificate mismatch", "Existing signed release")):
                        continue
                    raise
                raise ValueError("A different key was accepted")
    print("Offline signing and both certificate mismatch checks passed. No test artifacts retained.")


if __name__ == "__main__":
    verify()
