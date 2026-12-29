"""Stage mobile builds separately from developer checkouts and installed apps."""
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
from zipfile import ZipFile

MOBILE = Path(__file__).resolve().parent
ROOT = MOBILE.parent
sys.path.insert(0, str(ROOT / "tools"))
from artifact_cleanup import publish_files, scratch


def package_work(label: str, base: Path | None = None):
    # Android NDK and DevEco can reject non-ASCII checkout paths.
    parent = base if base is not None else Path(tempfile.gettempdir())
    staging = parent.resolve() / "FrameShrink"
    if staging.resolve() != staging:
        raise ValueError(f"Unexpected mobile staging directory: {staging}")
    return scratch(label, base=staging)


def build_editor(work: Path) -> Path:
    """Run npm in the temporary checkout; a build never replaces local node_modules."""
    npm = shutil.which("npm.cmd") or shutil.which("npm")
    if not npm:
        raise RuntimeError("Install Node.js and npm to build the offline editor.")
    mobile = work / "mobile-local"
    mobile.mkdir(exist_ok=True)
    for name in ("package.json", "package-lock.json", "build.mjs", "sw-template.js", "VERSION"):
        shutil.copy2(MOBILE / name, mobile / name)
    for name in ("public", "licenses"):
        shutil.copytree(MOBILE / name, mobile / name)
    for name in ("LICENSE", "THIRD_PARTY.md"):
        shutil.copy2(ROOT / name, work / name)
    subprocess.run([npm, "ci", "--ignore-scripts", "--prefer-offline"], cwd=mobile, check=True)
    subprocess.run([npm, "run", "build"], cwd=mobile, check=True)
    return work / "dist/mobile-local"


def stage_android(here: Path, work: Path) -> Path:
    project = work / "mobile-local" / here.name
    project.mkdir(parents=True)
    shutil.copytree(here / "src", project / "src")
    for name in ("build.gradle", "settings.gradle", "gradle.properties", "local.properties",
                 "proguard-rules.pro", "APACHE-2.0.txt", "LICENSES.txt", "VERSION"):
        if (here / name).is_file():
            shutil.copy2(here / name, project / name)
    shutil.copy2(ROOT / "LICENSE", work / "LICENSE")
    return project


def android_tools(project: Path) -> Path:
    sdk = os.environ.get("ANDROID_HOME") or os.environ.get("ANDROID_SDK_ROOT")
    local = project / "local.properties"
    if local.is_file():
        for line in local.read_text(encoding="utf-8").splitlines():
            key, _, value = line.partition("=")
            if key.strip() == "sdk.dir":
                sdk = re.sub(r"\\([\\: ])", r"\1", value.strip())
    if not sdk:
        raise RuntimeError("Set ANDROID_HOME or sdk.dir in local.properties.")
    versions = [p for p in (Path(sdk) / "build-tools").iterdir()
                if p.is_dir() and re.fullmatch(r"\d+\.\d+\.\d+", p.name)]
    if not versions:
        raise RuntimeError("Install Android SDK Build Tools.")
    return max(versions, key=lambda p: tuple(map(int, p.name.split("."))))


def _check_android_engine(archive: ZipFile) -> None:
    notices = ("LICENSE", "LICENSES.txt", "APACHE-2.0.txt", "ENGINE-NOTICE.txt", "license.txt",
               "license_cpu_features.txt", "license_libvidstab.txt", "license_x264.txt",
               "license_x265.txt", "license_xvidcore.txt")
    required = {"assets/" + name for name in notices}
    for abi in ("armeabi-v7a", "x86", "arm64-v8a", "x86_64"):
        required.update(f"lib/{abi}/libframeshrink_{suffix}.so" for suffix in ("edges", "mkv"))
    for abi in ("arm64-v8a", "x86_64"):
        required.update(f"lib/{abi}/lib{library}.so" for library in (
            "avcodec", "avdevice", "avfilter", "avformat", "avutil", "c++_shared", "frameshrink_split", "x265_main",
            "ffmpegkit", "ffmpegkit_abidetect", "swresample", "swscale"))
    if not required.issubset(archive.namelist()) or any(not archive.getinfo(name).file_size for name in required):
        raise ValueError("Android package is missing native libraries or license notices")
    for abi in ("arm64-v8a", "x86_64"):
        codec = archive.read(f"lib/{abi}/libavcodec.so")
        if any(item not in codec for item in (b"libx265_main.so", b"x265_api_get_192", b"libx264")):
            raise ValueError(f"Missing FFmpeg x264/x265 dispatch for {abi}")
        if b"x265_api_get_192" not in archive.read(f"lib/{abi}/libx265_main.so"):
            raise ValueError(f"Missing 8-bit HEVC entry point for {abi}")


def publish_apks(project: Path, variants: list[tuple[Path, str]], family: str, edition: str) -> None:
    tools = android_tools(project)
    aapt = tools / ("aapt.exe" if os.name == "nt" else "aapt")
    native = edition == "system-"
    package = "org.frameshrink.systemcodec" if native else "org.frameshrink.local"
    version_file = (project if native else project.parent) / "VERSION"
    version = version_file.read_text(encoding="utf-8").strip()
    if not re.fullmatch(r"\d+\.\d+\.\d+", version):
        raise ValueError("Invalid Android version.")
    candidates = []
    for directory, label in variants:
        metadata = json.loads((directory / "output-metadata.json").read_text(encoding="utf-8"))
        element, = metadata["elements"]
        apk = directory / element["outputFile"]
        if apk.resolve().parent != directory.resolve() or element["versionName"] != version:
            raise ValueError("Unexpected Android package metadata.")
        with ZipFile(apk) as archive:
            required = {"classes.dex", "AndroidManifest.xml"}
            if native:
                _check_android_engine(archive)
                permissions = subprocess.check_output([aapt, "dump", "permissions", apk], encoding="utf-8")
                if ("android.permission.ACCESS_NETWORK_STATE" in permissions or
                        not all("android.permission." + key in permissions for key in
                                ("INTERNET", "REQUEST_INSTALL_PACKAGES"))):
                    raise ValueError("Unexpected update permissions in the native APK")
            else:
                required.add("assets/index.html")
                if not edition:
                    required.add("assets/vendor/ffmpeg-core.wasm")
            if not required.issubset(archive.namelist()) or archive.testzip() is not None:
                raise ValueError(f"Incomplete Android package: {apk.name}")
        badging = subprocess.check_output([aapt, "dump", "badging", apk], encoding="utf-8")
        if f"package: name='{package}'" not in badging or f"versionName='{version}'" not in badging:
            raise ValueError("The APK package name or version differs from the requested build.")
        if native:
            major, minor, patch = map(int, version.split("."))
            code = major * 1000000 + minor * 1000 + patch
            if f"versionCode='{code}'" not in badging or "application-label:'帧度'" not in badging:
                raise ValueError("Unexpected FrameShrink version code or launcher name")
        if label != "unsigned":
            subprocess.run(["java", "-jar", tools / "lib/apksigner.jar", "verify", apk], check=True)
        staged = project / f"FrameShrink-{version}-android-{edition}{label}.apk"
        shutil.copyfile(apk, staged)
        with staged.open("rb") as data:
            digest = hashlib.file_digest(data, "sha256").hexdigest()
        checksum = staged.with_suffix(".apk.sha256")
        checksum.write_bytes(f"{digest}  {staged.name}\n".encode("ascii"))
        candidates.extend((staged, checksum))
    for result in publish_files(candidates, ROOT / "dist" / version / "Android",
                                family=family, version=version):
        if result.suffix == ".apk":
            print(result)
