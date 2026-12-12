# Third-party components

FrameShrink's original source is licensed under the MIT License in LICENSE.
Dependencies retain their respective licenses. The cross-platform desktop
setup packages carry the FrameShrink wheel and use separately installed
Python, Qt, FFmpeg, and platform libraries. The optional LAN console uses
aiohttp (Apache-2.0) and its dependencies.

- Python: https://docs.python.org/3/license.html
- PySide6/Qt: https://doc.qt.io/qtforpython-6/licenses.html
- psutil: https://github.com/giampaolo/psutil/blob/master/LICENSE
- FFmpeg: https://ffmpeg.org/legal.html
- Windows FFmpeg build: https://www.gyan.dev/ffmpeg/builds/

The bundled FFmpeg reports --enable-gpl --enable-version3 and third-party
codec libraries. It must not be represented as an LGPL-only build.
Its executable remains a separate command-line process. This local development
bundle is not a claim of completed redistribution/source-offer compliance.

See upstream sources and component license texts before distributing the
bundle to third parties.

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
transcoder. The iOS native app uses AVFoundation.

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
