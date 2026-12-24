"""Collect pinned sources for the Android release. Requires only the Python stdlib.

Call collect_android_sources(work) inside artifact_cleanup.scratch. Ship its
result beside the matching FrameShrink source tree and the Android APK.
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import hashlib
from io import BytesIO
import json
from pathlib import Path
import re
import tarfile
import time
from urllib.request import Request, urlopen
from zipfile import ZipFile, ZipInfo, ZIP_DEFLATED, ZIP_STORED
import zlib


ANDROID = Path(__file__).resolve().parents[1] / "mobile-local/android-native"
KIT = "469e560b89a9ba4cab357d2c306c676b0c611745"
WORKFLOW = ".github/workflows/build-81-free-min-gpl.yml"
PROVENANCE = "https://github.com/ffmpegkit-maintained/ffmpeg/blob/main/docs/CORRESPONDING-SOURCE.md"
AAR = "dev.ffmpegkit-maintained:ffmpeg-kit-min-gpl:8.1.9"
AAR_SHA = "7deaa1b6f300bd12e97babb71a920883302a0e90055821d10a9dce6340eeca44"
# android-8.1-lts/scripts/source.sh names these exact forks and tags/commits.
# Both the commit recorded by git archive and the download digest must match.
REPOS = {
    "ffmpegkit": ("ffmpegkit-maintained/ffmpeg", KIT, KIT,
        "db61f6698f4a9f9dc380fdfed0250d6e4adda2a7284c36758a6d3ac7ef985d57"),
    "cpu-features": ("arthenica/cpu_features", "v0.8.0",
        "936b9ab5515dead115606559502e3864958f7f6e", "7021729f2db97aa34f218d12727314f23e8b11eaa2d5a907e8426bcb41d7eaac"),
    "ffmpeg": ("arthenica/FFmpeg", "n8.1.3",
        "1041abdc962f4cc4f394aa8de9dc5236c0c3b9e7", "09f990289327d3ebfedf4fc15cae3f884a65dab7a5aac7bbb5b01ff83900efd9"),
    "libvidstab": ("arthenica/vid.stab", "v1.1.1",
        "90c76aca2cb06c3ff6f7476a7cd6851b39436656", "9001b6df73933555e56deac19a0f225aae152abbc0e97dc70034814a1943f3d4"),
    "x264": ("arthenica/x264", "eaa68fad9e5d201d42fde51665f2d137ae96baf0",
        "eaa68fad9e5d201d42fde51665f2d137ae96baf0", "580f07f08af23768074e5346bdf32c77b68b4d4e614f4998ea869b02fc29714d"),
    "x265": ("arthenica/x265", "3.4",
        "a4f320054d67fc3cff04ef72ac3382a4925d53b9", "081f02a2617452bf61b4c5f7123f1bd81df9d8b37e78e1050c9fbbbb81894282"),
    "xvidcore": ("arthenica/xvidcore", "release-1_3_7",
        "d7eeb1a838fb403123711d63acc0430aa3d9edf9", "2fb66dc15580617bfc1289308442a5a93f7f45a411e483c62340529c433b2f3e"),
    "config": ("arthenica/gnu-config", "v20210814",
        "805517123cbfe33d17c989a18e78c5789fab0437", "e7b34eb510ebb76790b2c8e4bfec75393fc5ba121b90f9011a196591f8973228"),
    "smart-exception": ("tanersener/smart-exception", "v0.2.1",
        "e77d0004790d39e5e57888ae8e7292f85711d12f", "0b2a672ce9b89aca1c365145d9b2a6cae565a77ee21e784f887934e79a66f45f"),
}
# Gradle releaseRuntimeClasspath plus the two explicit file dependencies.
JARS = {
    "androidx.media3:media3-exoplayer:1.11.1": "a13b3e52cf278f147020d9b98f29ebd5a19e1dc0798f02595c6849291eb33233",
    "androidx.media3:media3-datasource:1.11.1": "a54ddd9858ed2de57e07c5461dcebdae7a53d92a60210a2a3f5bf501398a5e4a",
    "androidx.media3:media3-muxer:1.11.1": "eefa3f69ad13ccc7c59988bd934cc90653fe24ea64f1eb072db5cf9a674ea47e",
    "androidx.media3:media3-extractor:1.11.1": "547129d7df7ef9cc3d2622036d3880ab205e5fe3241095049b39c6632c64bc4a",
    "androidx.media3:media3-container:1.11.1": "655d0a470126610cceeec1122665d87b041d36942be4eaaab1e01ceb4504fdbd",
    "androidx.media3:media3-database:1.11.1": "1baca4ff0a32e76d08b92ed5d33e0278aa34a9e9c537edbc2fd39573e8ec46a3",
    "androidx.media3:media3-decoder:1.11.1": "1570e072a3c4a8b9915f95bada24f0e4955e4fc4343d738adbb2794d9539d9c5",
    "androidx.media3:media3-common:1.11.1": "c9a67ff8d485c9aeb77229a53ae91e39acdf9f591c9c8aff358307a4da031f21",
    "androidx.media3:media3-transformer:1.11.1": "876a3b2ab33638fdef57d085afdbb63b110b8d8c2ba970e9c32ff25589d0e446",
    "androidx.media3:media3-effect:1.11.1": "a452414ffe8dbc89bf7958120694e061603babb919517b13b79849a01a91685d",
    "androidx.concurrent:concurrent-futures:1.2.0": "38b32cece3cce08eb0e3fb27595325f57e7a6272f085d74288f08417daf7b04f",
    "androidx.exifinterface:exifinterface:1.3.6": "90df2b40e195bce9d2294ff0224f3f37d65d253ea7e804a11a835ddb3929dffa",
    "androidx.annotation:annotation-jvm:1.6.0": "c7b943eab2c9a1c9e815fa93ffc0edef15c7431b3fb7f509e0d00a86d8d50f5a",
    "org.jetbrains.kotlinx:kotlinx-coroutines-core-jvm:1.9.0": "01e0f26a274d8f2f2ae702b161bc0980cea817bfcaf66ca4944434ea7b601771",
    "org.jetbrains.kotlinx:kotlinx-coroutines-guava:1.9.0": "3ee3f24e5f0215db6f1643e18b41f9e02a2c74c671c6e377b4bf4d1d8b6364c8",
    "androidx.annotation:annotation-experimental:1.3.1": "d23e1a3f75f5cb1b45f900eb1a5bcc6accc2db841a4d3d9d334754e73ae60b2c",
    "org.jetbrains.kotlin:kotlin-stdlib:2.2.10": "2983f21e626325f256bc4443c7fe45a83912bba077be119142f68210c0548173",
    "org.jetbrains:annotations:23.0.0": "ff2309b42f7584520497bb48bc609aca04c9886cf48708f14be83f00423ec144",
    "com.google.guava:guava:33.3.1-android": "1933a9fb7ee8535749600d7298fa9511589631010e90907db8459797c31238ca",
    "com.google.guava:failureaccess:1.0.2": "dd3bfa5e2ec5bc5397efb2c3cef044c192313ff77089573667ff97a60c6978e0",
    "com.google.code.findbugs:jsr305:3.0.2": "1c9e85e272d0708c6a591dc74828c71603053b48cc75ae83cce56912a2aa063b",
    "org.checkerframework:checker-qual:3.43.0": "d6bdee58964cd05aabfca4e44947d3cbdada6bf617ed618b62b3b0d5a21de339",
    "com.google.errorprone:error_prone_annotations:2.28.0": "2936e9b315d790d8a6364f0574bcec9c8b2d78688b317e1765c4a16f9ef80632",
    "com.google.j2objc:j2objc-annotations:3.0.0": "bd60019a0423c3a025ef6ab24fe0761f5f45ffb48a8cca74a01b678de1105d38",
    "com.arthenica:smart-exception-common:0.2.1": "dd1541b83d88a284fedf2db38d81b27ad43340a8c890b7414d63c81ec6a7e5b8",
    "com.arthenica:smart-exception-java:0.2.1": "8275af16bcb006e3547edb18f1eda54875a4d749409290d9d0e97fed013e3be9",
}
# The remaining Guava conflict-avoidance artifact contains only metadata.
EMPTY = "com.google.guava:listenablefuture:9999.0-empty-to-avoid-conflict-with-guava"
# The sources JARs omit Android resources, in particular Media3 GLSL shaders.
AARS = {
    "androidx.media3:media3-exoplayer:1.11.1": "588592baec110837c33ce0c82bb76464203e6b0621177bbe5d88779001a6f1ed",
    "androidx.media3:media3-datasource:1.11.1": "490fd23c7562a6a1183d63bf854b291ae3a77dce5a151450aa1937148c80c60b",
    "androidx.media3:media3-muxer:1.11.1": "f68fa5996882a5f08ea0925463bc56e1c2b20ead3f556dadba24686fc4c979f1",
    "androidx.media3:media3-extractor:1.11.1": "6b2d58d23a0c53425249d8b7c945600019d61a8b404c8fb8cd9ca860c5738508",
    "androidx.media3:media3-container:1.11.1": "930fca2f018f06f1d08c12599f8c97f31eddbd728edee5de06eb53a882f8fc54",
    "androidx.media3:media3-database:1.11.1": "520e6f814e42a7d428db187ac073b453c0fcba0f4f5f4edd1cf33fafd2cfb740",
    "androidx.media3:media3-decoder:1.11.1": "c3bcd704959026e0d644b0260f9e682a2e26e7357c2cf82d990bcb323f800d49",
    "androidx.media3:media3-common:1.11.1": "50813cf219c7c93ed8a32a750891ca6d1280729ecf7a90c49567adacd67ef31b",
    "androidx.media3:media3-transformer:1.11.1": "86cef51c2b7602a1bacd0c172e24fdd562b4601b616b56f3a39bb85ae1b46218",
    "androidx.media3:media3-effect:1.11.1": "aacaf7d4cc410ee0e4fe731a1d1b156d22ce263a45bc6bf17a6dbd6f2182f0ab",
    "androidx.exifinterface:exifinterface:1.3.6": "1804105e9e05fdd8f760413bad5de498c381aa329f4f9d94c851bc891ac654c6",
    "androidx.annotation:annotation-experimental:1.3.1": "e4d49dc3880b7b7437ea54ce71461e02897faa4e1ecc53e63ecadb1a14c20c9c",
}
# Extract the stock NDK notices via bounded HTTP ranges instead of downloading
# a 664 MB toolchain. Offsets are raw DEFLATE streams in this specific ZIP.
NDK_URL = "https://dl.google.com/android/repository/android-ndk-r27c-linux.zip"
NDK = {
    "NOTICE": (642400674, 44306, "4d5224d1c0b54ffa88b0dc0088191638fdbb7227835095dfb98f7f66b416a323"),
    "NOTICE.toolchain": (642309152, 91272, "cbe3237be53c0a819f8df6aac5358fdee848eee3b6571b4e2ca20767ebd7465e"),
    "source.properties": (645117166, 75, "70f1c5165e6d997b18782a49cff71da7a3caacd0c4cd811da24c43359fb83cf6"),
    "AndroidVersion.txt": (311892254, 100, "d95503babb0a34447942eb02336795b8aad2dec3c604048e457f021285965c5b"),
    "clang_source_info.md": (298356743, 4177, "5615738fd21dd21cebc4380f1af9f726d2cbfb176d3901a879d571c4b04461a7"),
}
CPP = {
    "arm64-v8a": "f9992c4ba6b7c5a716e3a202fceb1ce029d6a2b0605838ac6b3219f489dd7970",
    "x86_64": "cd110349c4a6d0a3efb4aee6beb1a621e243d2a9bc5566c96fbe0c38c9ca9d39",
}
LLVM_BASE = "https://android.googlesource.com/toolchain/"
LLVM = "d8003a456d14a3deb8054cdaa529ffbf02d9b262"
ANDROID_LLVM = "31a1d3747b77b10185c0adf03ae6036b474719c7"
LLVM_TREES = {
    "libcxx": "22c62f3f5af00b1010dea029c9f515d22f493453e6d71921b8338eeb76842d47",
    "libcxxabi": "96c20aecac81317abda0ec1f96b8a2e23329871841fde9c19eeaa7941b07fbbd",
    "libunwind": "78c9d0b8a2dc7dcc2f53ba30347df36825d38e7498ca21df01437e7fc19ed646",
    "llvm_android": "8eb1af657ad08d2b2b854fe87b2d1909f01d480ba63f622597795d41e70d77cb",
}


def checked(data, expected, label):
    if hashlib.sha256(data).hexdigest() != expected:
        raise ValueError(f"Unexpected SHA-256 for {label}")
    return data


def fetch(url, span=None):
    first, size = span or (0, 55 * 1024 * 1024)
    headers = {"Range": f"bytes={first}-{first + size - 1}"} if span else {}
    for attempt in range(3):
        try:
            with urlopen(Request(url, headers=headers), timeout=100) as response:
                if span and response.status != 206:
                    raise OSError(f"NDK server refused partial request for {first}")
                data = response.read(size + 1)
                if len(data) > size or span and len(data) != size:
                    raise OSError(f"Unexpected download size from {url}")
                return data
        except OSError:
            if attempt == 2:
                raise
            time.sleep(2 ** attempt)


def maven(gav, suffix):
    group, artifact, version = gav.split(":")
    base = ("https://dl.google.com/dl/android/maven2/" if group.startswith("androidx.")
            else "https://repo.maven.apache.org/maven2/")
    return f"{base}{group.replace('.', '/')}/{artifact}/{version}/{artifact}-{version}{suffix}"


def repo(name):
    slug, tag, commit, digest = REPOS[name]
    url = f"https://codeload.github.com/{slug}/tar.gz/{tag}"
    raw = checked(fetch(url), digest, url)
    with tarfile.open(fileobj=BytesIO(raw), mode="r:gz") as tar:
        if tar.pax_headers.get("comment") != commit:
            raise ValueError(f"Unexpected git revision for {name}")
        if name != "ffmpegkit":
            return {f"upstream/{name}.tar.gz": raw}
        # The top-level repository also ships large, unrelated 6.x/7.x builds.
        # Preserve modes for executable scripts in the original 8.1 build tree.
        buf = BytesIO()
        with tarfile.open(fileobj=buf, mode="w") as small:
            for item in tar:
                path = item.name.partition("/")[2]
                if not path.startswith("android-8.1-lts/") and path not in (WORKFLOW, "LICENSE"):
                    continue
                item.name = path
                small.addfile(item, tar.extractfile(item) if item.isfile() else None)
        return {"upstream/ffmpegkit.tar": buf.getvalue()}


def java_source(gav):
    url = maven(gav, "-sources.jar")
    raw = checked(fetch(url), JARS[gav], url)
    result = {"maven/" + url.rsplit("/", 1)[1]: raw}
    if gav.startswith("org.checkerframework:"):
        with ZipFile(BytesIO(raw)) as jar:
            result["licenses/checker-qual-MIT.txt"] = jar.read("META-INF/LICENSE.txt")
    return result


def resources(gav):
    url = maven(gav, ".aar")
    raw = checked(fetch(url), AARS[gav], url)
    folder = "android-resources/" + url.rsplit("/", 1)[1][:-4] + "/"
    with ZipFile(BytesIO(raw)) as aar:
        return {folder + k: aar.read(k) for k in aar.namelist() if not k.endswith("/") and
                (k.startswith("res/") or k in ("AndroidManifest.xml", "proguard.txt", "public.txt"))}


def kit_licenses():
    raw = checked(fetch(maven(AAR, ".aar")), AAR_SHA, AAR)
    output = {}
    with ZipFile(BytesIO(raw)) as archive:
        for abi, digest in CPP.items():
            runtime = checked(archive.read(f"jni/{abi}/libc++_shared.so"), digest, abi)
            config = archive.read(f"jni/{abi}/libavutil.so")
            if LLVM.encode() not in runtime or any(flag not in config for flag in (
                    b"--enable-gpl", b"--enable-version3", b"--enable-libx265", b"--enable-libx264",
                    b"--enable-libxvid", b"--enable-libvidstab", b"--enable-zlib", b"n8.1.3")):
                raise ValueError(f"Unexpected FFmpeg or LLVM build for {abi}")
        for suffix in ("", "_cpu_features", "_libvidstab", "_x264", "_x265", "_xvidcore"):
            file = f"license{suffix}.txt"
            output["licenses/ffmpegkit/" + file] = archive.read("res/raw/" + file)
    return output


def ndk_notice(name):
    first, size, digest = NDK[name]
    raw = zlib.decompress(fetch(NDK_URL, (first, size)), -15, bufsize=1024 * 1024)
    return {"ndk-r27c/" + name: checked(raw, digest, name)}


def llvm_url(name):
    if name == "llvm_android":
        return LLVM_BASE + f"llvm_android/+archive/{ANDROID_LLVM}.tar.gz"
    return LLVM_BASE + f"llvm-project/+archive/{LLVM}/{name}.tar.gz"


def llvm_tree(name):
    # Gitiles embeds the current timestamp in each entry. Verify the tree,
    # including file names, types, links and modes, before packaging it.
    raw = fetch(llvm_url(name))
    tree = hashlib.sha256()
    buf = BytesIO()
    output = {}
    with tarfile.open(fileobj=BytesIO(raw), mode="r:gz") as tar, tarfile.open(fileobj=buf, mode="w") as dest:
        for member in tar:
            tree.update(f"{member.name}:{member.mode}:{member.linkname}:{member.type!r}\n".encode())
            data = None
            if member.isfile():
                data = tar.extractfile(member).read()
                tree.update(hashlib.sha256(data).digest())
                if member.name == "LICENSE.TXT":
                    output[f"licenses/{name}-LICENSE.TXT"] = data
            member.mtime = 0
            member.pax_headers.pop("mtime", None)
            dest.addfile(member, BytesIO(data) if data is not None else None)
    if tree.hexdigest() != LLVM_TREES[name]:
        raise ValueError("Unexpected LLVM source tree for " + name)
    output[f"ndk-r27c/{name}.tar"] = buf.getvalue()
    return output


RESTORE = """#!/usr/bin/env bash
# Invoke from the extracted ZIP. Use a fresh destination, never an existing checkout.
set -euo pipefail
sha256sum --quiet -c SHA256SUMS
top=$PWD
mkdir build-ffmpegkit
cd build-ffmpegkit
tar xf "$top/upstream/ffmpegkit.tar"
cd android-8.1-lts
# android.sh checks git describe, and its per-ABI resets use git checkout.
snapshot() (
    cd "$1"
    git init -q
    git config --local core.autocrlf false
    git config --local gc.auto 0
    git add --force --all
    git -c user.name=Local -c user.email=local@example.invalid -c commit.gpgsign=false \\
        commit -qm "Original source $2"
)
snapshot . 469e560
for name in ffmpeg cpu-features x264 x265 xvidcore libvidstab config; do
    dest="src/$name"
    if [[ "$name" == config ]]; then dest=".tmp/source/config"; fi
    mkdir -p "$dest"
    tar xzf "$top/upstream/$name.tar.gz" --strip-components=1 -C "$dest"
    snapshot "$dest" "$name"
    # Upstream drops unstamped trees when it checks for stale source versions.
    (BASEDIR=$PWD; source scripts/source.sh; get_library_source "$name" 2) > "$dest/.ffmpeg-kit-source-id"
    test -s "$dest/.ffmpeg-kit-source-id"
    # ffbuild/version.sh obtains its version from git describe.
    if [[ "$name" == ffmpeg ]]; then git -C "$dest" -c tag.gpgSign=false tag n8.1.3; fi
done
"""


def readme(version):
    return f"""FrameShrink {version} Android dependency sources

Use alongside the FrameShrink {version} source archive from the same release.
FrameShrink's original source is MIT. The combined Android APK is distributed
under GPLv3. See licenses/ffmpegkit/license.txt. Source headers, copyright
notices and the license texts of each included project remain in effect.

FFmpegKit maintained min-gpl 8.1.9, FFmpeg n8.1.3, x264, x265 3.4, Xvid
1.3.7, vid.stab 1.1.1, cpu_features 0.8.0 and GNU config are under upstream/.
The included workflow and 8.1 LTS tree retain the upstream patches. Other
LTS lines and unrelated assets are omitted. Build revision {KIT}
is the one identified by the maintainer's Maven provenance table:
{PROVENANCE}
Upstream describes this revision as tied to artifact upload time.
This package does not claim byte-for-byte reproducibility.

Rebuilding FFmpegKit on Linux x86_64
1. Unzip into an empty directory and run bash restore-sources.sh there.
   This checks SHA256SUMS and creates local Git snapshots for android.sh.
   Modify the extracted sources as desired. Commit local changes before
   building because the upstream workflow resets some files between ABIs.
2. Install the tools listed in build-ffmpegkit/{WORKFLOW},
   JDK 17, Android platform 35 and NDK r27c (27.2.12479018).
   Set ANDROID_HOME and ANDROID_NDK_ROOT. Gradle needs its usual build
   tools and Maven dependencies. No upstream CI cache is needed.
3. cd build-ffmpegkit/android-8.1-lts
   touch build.log
   ./android.sh --enable-gpl --enable-libvidstab --enable-x264 --enable-x265 --enable-xvidcore --enable-android-media-codec --enable-android-zlib --disable-arm-v7a --disable-arm-v7a-neon --disable-x86
   Output is prebuilt/bundle-android-aar/ffmpeg-kit/ffmpeg-kit.aar.

Rebuilding FrameShrink
Use mobile-local/android-native/README.md from the matching FrameShrink
source archive for the app toolchain. Build with
python mobile-local/android-native/package.py
Install Ninja and CMake 3.22 or newer. The package.py recipe builds
libx265_main.so (8-bit) with NDK r27d from the included upstream/x265.tar.gz.
FFmpegKit provides the 10-bit encoder. Set FRAMESHRINK_ENGINE_DIR to the
folder containing x265.tar.gz, ffmpeg.tar.gz, the AAR and both JARs to
build from already downloaded dependencies.
The default build retrieves checksum-pinned binaries. To use a rebuilt AAR,
place it and the two smart-exception JARs under their file names in the
ENGINE dictionary of package.py in a directory of your choice. Set
FRAMESHRINK_ENGINE_DIR to this directory. Update the corresponding SHA-256
entries in that source file for your builds. Sign the APK with your own key.
The upstream smart-exception 0.2.1 project includes Gradle scripts and
the source files of the common and java modules (BSD-3-Clause).

Other Android dependencies
maven/ holds original sources JARs (ZIP format). android-resources/ adds
manifests, resources, GLSL source and consumer rules from the matching AARs.
The version 9999 Guava listenablefuture placeholder contains metadata only.
AndroidX, Media3, Kotlin, kotlinx.coroutines, JetBrains annotations, Guava,
JSR 305, Error Prone, and J2ObjC annotations carry Apache-2.0 terms.
See licenses/checker-qual-MIT.txt for Checker Framework qualifiers.
Media3 build repository https://github.com/androidx/media/tree/1.11.1

ndk-r27c/ contains Android's NOTICE files, Clang source information, LLVM
runtime sources and Android toolchain build scripts. The two libc++_shared.so
files in the upstream AAR match the stock NDK r27c for both supported ABIs.
See licenses/ for the LLVM license texts and exceptions. Android MediaCodec
and zlib are platform libraries. URLs, revisions and digests of inputs are
in SOURCES.json. SHA256SUMS covers the actual files supplied here.
"""


def manifest():
    repos = {name: dict(url=f"https://codeload.github.com/{slug}/tar.gz/{tag}", commit=rev, sha256=digest)
             for name, (slug, tag, rev, digest) in REPOS.items()}
    return json.dumps({
        "upstream": repos, "provenance": PROVENANCE,
        "ffmpegkitAar": dict(url=maven(AAR, ".aar"), sha256=AAR_SHA, libcxxSharedSha256=CPP),
        "mavenSources": {maven(g, "-sources.jar"): h for g, h in JARS.items()},
        "androidResourcesFromAar": {maven(g, ".aar"): h for g, h in AARS.items()},
        "emptyPlaceholder": EMPTY,
        "ndk": dict(url=NDK_URL, sha256ByFile={name: v[2] for name, v in NDK.items()}),
        "llvmTreeSha256": {llvm_url(name): digest for name, digest in LLVM_TREES.items()},
    }, indent=2, sort_keys=True).encode() + b"\n"


def collect_android_sources(work: Path) -> Path:
    """Build and check a ZIP in an existing staging directory. Never publish here."""
    work = Path(work)
    version = (ANDROID / "VERSION").read_text(encoding="ascii").strip()
    if not re.fullmatch(r"\d+\.\d+\.\d+", version):
        raise ValueError("Invalid Android release version")
    target = work / f"FrameShrink-{version}-android-engine-sources.zip"
    if target.exists():
        raise FileExistsError(target)
    if (AAR_SHA not in (ANDROID / "package.py").read_text(encoding="utf-8") or
            "androidx.media3:media3-transformer:1.11.1" not in (ANDROID / "build.gradle").read_text(encoding="utf-8")):
        raise ValueError("Review changed Android dependencies and update source pins")
    files = {"README.txt": readme(version).encode(), "SOURCES.json": manifest(),
             "restore-sources.sh": RESTORE.encode()}
    for name in ("ENGINE-NOTICE.txt", "LICENSES.txt", "APACHE-2.0.txt"):
        files["licenses/" + name] = (ANDROID / name).read_text(encoding="utf-8").encode()
    with ThreadPoolExecutor(max_workers=8) as pool:
        jobs = [pool.submit(fn, key) for fn, names in (
            (llvm_tree, LLVM_TREES), (repo, REPOS), (java_source, JARS),
            (resources, AARS), (ndk_notice, NDK)) for key in names]
        jobs.append(pool.submit(kit_licenses))
        for job in jobs:
            files.update(job.result())
    files["SHA256SUMS"] = "".join(f"{hashlib.sha256(files[name]).hexdigest()}  {name}\n"
                                   for name in sorted(files)).encode()
    with ZipFile(target, "x") as archive:
        for name in sorted(files):
            info = ZipInfo(name)
            info.create_system = 3
            info.external_attr = 0o100644 << 16
            mode = ZIP_STORED if name.endswith((".jar", ".gz")) else ZIP_DEFLATED
            archive.writestr(info, files[name], mode)
    with ZipFile(target) as archive:
        if archive.testzip() is not None or set(archive.namelist()) != files.keys():
            raise ValueError("Invalid Android source ZIP")
    return target


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path, help="An existing temporary release staging directory")
    print(collect_android_sources(parser.parse_args().directory))
