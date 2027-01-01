# Third-party components

FrameShrink's original source is licensed under the MIT License in LICENSE.
Dependencies retain their respective licenses. The wheel-based desktop
setup packages carry the FrameShrink wheel and use separately installed
Python, Qt, FFmpeg, and platform libraries. The optional LAN console uses
aiohttp (Apache-2.0) and its dependencies.

- Python: https://docs.python.org/3/license.html
- PySide6/Qt: https://doc.qt.io/qtforpython-6/licenses.html
- psutil: https://github.com/giampaolo/psutil/blob/master/LICENSE
- FFmpeg: https://ffmpeg.org/legal.html

## Optional desktop components

The component manager uses [pinned packages and checksums](compressor/components.py).
[MediaInfo CLI](https://mediaarea.net/MediaInfo),
[hdr10plus_tool](https://github.com/quietvoid/hdr10plus_tool) and
[dovi_tool](https://github.com/quietvoid/dovi_tool) run as separate, optional
programs. Their archives are not bundled with the desktop application.
Rubber Band and libplacebo are used through filters provided by the selected
FFmpeg build. The NVIDIA monitor queries the installed driver. FrameShrink
does not ship the NVIDIA drivers or SDK.

## Windows offline GUI packages

The Windows Setup EXE and Portable ZIP contain the frozen GUI with Python,
PySide6 Essentials, Qt, Shiboken6, psutil and the PyInstaller bootloader.
The GUI uses replaceable shared libraries. The bundled NOTICE.txt lists
the runtime versions and source locations. The notices directory also
contains the Python, psutil and PyInstaller license texts and the GNU GPLv3
and LGPLv3 texts. The [Qt for Python component list](https://doc.qt.io/qtforpython-6/licenses.html)
covers additional third-party libraries used by Qt.

The separate FFmpeg and ffprobe executables and their private libraries are
from the [Windows shared GPL build](https://github.com/FFmpeg-Builds/FFmpeg-Builds/releases/tag/autobuild-2026-11-30-12-45).
See the [FFmpeg source revision](https://github.com/FFmpeg/FFmpeg/tree/b19b76de5528db185d0887a931957afbb16d3194)
and the [build scripts, dependency recipes and patches](https://github.com/FFmpeg-Builds/FFmpeg-Builds/tree/c749f2e6531ef8ff4b83c5babe7af739d5243aa6).
The optional packet reader has separate notices, source and build instructions.
Before redistributing, verify the corresponding source, third-party licenses
and availability of the exact dependency sources for the binary being shipped.
The notices alone do not establish complete source availability.

## macOS and Linux offline packages

The bundled NOTICE.txt identifies the Python, Qt for Python, psutil and
PyInstaller versions, licenses, and corresponding source locations. The
separate media tools come from [Jellyfin FFmpeg portable GPL 8.1.3-2](https://github.com/jellyfin/jellyfin-ffmpeg/tree/v8.1.3-2).
See the [pinned binaries and checksums](compressor/ffmpeg_setup.py) and
[packaging script](tools/build_unix_offline.py). AppImage uses the
[type 2 runtime](https://github.com/AppImage/type2-runtime/tree/20251108).
Flatpak uses the system-provided Freedesktop runtime. These components keep
their original licensing terms.

## Wheel-based desktop installations

The Windows script installer and macOS launcher can obtain a separate pair
of command-line tools when missing. The pinned upstream builds are
[Gyan Essentials 9.1](https://github.com/GyanD/codexffmpeg/releases/tag/9.1)
and [Jellyfin FFmpeg 8.1.3-2 portable GPL](https://github.com/jellyfin/jellyfin-ffmpeg/releases/tag/v8.1.3-2).
Those wheel-based archives omit the executables.

## Native mobile binaries from 0.2.12

The combined Android APK is provided under GPLv3 and the combined iOS IPA
under GPLv2. Original FrameShrink source remains MIT. Each mobile release
provides the source tree, build scripts and corresponding third-party source
archives alongside the unsigned binaries. See docs/native-engine.md for build
commands. These packages come without warranty. Re-distribution must comply
with the applicable licenses. No patent clearance is implied.

- Android uses [FFmpegKit maintained min-gpl 8.1.9](https://github.com/ffmpegkit-maintained/ffmpeg/tree/469e560b89a9ba4cab357d2c306c676b0c611745)
  and smart-exception-common/java 0.2.1. From 0.2.14, the Android build also compiles
  an 8-bit x265 3.4 companion from the same pinned source for HEVC Main.
  The APK includes GPLv3 notices and
  the [BSD 3-Clause notice](mobile-local/android-native/ENGINE-NOTICE.txt).
- iOS builds [FFmpeg 8.1.3](https://ffmpeg.org/releases/ffmpeg-8.1.3.tar.xz)
  with GPL enabled, [x264 r3108](https://deb.debian.org/debian/pool/main/x/x264/x264_0.164.3108+git31e19f9.orig.tar.gz)
  (from 0.2.14), and [x265 4.1](https://download.videolan.org/pub/videolan/x265/x265_4.1.tar.gz)
  from verified source. See the [iOS notices](mobile-local/ios/ENGINE-NOTICE.txt)
  and [build recipe](mobile-local/ios/native_engine.py).

## Mobile local browser and Android builds

The browser and Android builds use @ffmpeg/ffmpeg 0.12.15 (Jerome Wu, MIT)
and the single-threaded @ffmpeg/core 0.12.10 (GPL-2.0-or-later). The package
integrities are fixed in mobile-local/package-lock.json. License texts are in
mobile-local/licenses and in the built site's licenses directory. The Android
bundled package embeds the site and its engine. The downloadable Android editor
and the public mobile website distribute the interface and MIT wrapper. The
device fetches the pinned runtime directly from the upstream npm distribution
and verifies its SHA-256 before use. Media processing runs locally. The
HarmonyOS development HAP embeds the full offline editor alongside the system
transcoder. The iOS native app uses AVFoundation and the native engine described above.

Upstream published these versions together in [release v12.15](https://github.com/ffmpegwasm/ffmpeg.wasm/releases/tag/v12.15).
The [build recipe](https://github.com/ffmpegwasm/ffmpeg.wasm/blob/v12.15/Dockerfile)
specifies FFmpeg n5.1.4, Emscripten 3.1.40 and the external codec/filter
libraries. The recipe includes branch references. Public distribution of a
prebuilt WASM core needs its corresponding source, build scripts and the
applicable library notices. The local debug APK and offline site are test
candidates; this repository does not yet include a verified complete
corresponding-source archive for that binary.

## Android system-codec edition

The separate Android system-codec APK uses AndroidX Media3 Transformer 1.11.1
and AndroidX libraries under Apache-2.0. It calls the device's platform codecs.
Its notices and license text are in mobile-local/android-native and in the APK.
[AndroidX Media source](https://github.com/androidx/media).
