# 桌面原生媒体扫描器

原生扫描器逐包读取媒体，统计音视频体积、关键帧、字幕区间和时间信息。普通扫描失败时帧度会改用 FFprobe 完整重扫。它不会改变压缩时使用的 FFmpeg、显卡或编码器。0.2.16 发布的 Windows 离线安装版和便携版内置扫描器。没有内置扫描器的包默认使用 FFprobe。

检测到 HEVC/MKV 中的 HDR10+ 或 HDR Vivid 时，受支持的处理可以按显示时间读回和核对原始消息。遇到重复时间、无法辨认的帧、Dolby Vision 等情况，帧度会拒绝不安全的转码。该能力需要可用的扫描器，不能仅靠 FFprobe 推断逐帧数据。

0.2.19 对 MKV 中的 HEVC 和 PCM F32LE 轨道增加了完整解码合并校验。需要基于 FFmpeg 7 或更新版本构建。遇到该通路不能表示的附加信息会回退到 FFprobe 从头检查。解码出错、数据包变化或报告缺少结尾时会停止交付。见[组件与实测](sdk-integration.md)。

## 在源码目录启用

准备 Python 3.10 或更高版本、支持 C++17 的编译器、可用的 FFmpeg 和对应的开发库。建议使用 FFmpeg 6.1 及以上版本。

- Windows 可用 MSYS2 的 UCRT64 GCC 和 FFmpeg 开发包。构建工具默认识别 `C:\msys64\ucrt64\bin`，其他目录请用 `--cxx` 指定编译器，并设置 `FRAMESHRINK_SCAN_RUNTIME` 为包含配套 DLL 的可信绝对目录。帧度只对扫描器子进程使用该目录。
- macOS 可用 Xcode 命令行工具、Homebrew 的 `pkg-config` 和 FFmpeg。
- Debian 可安装 `g++ pkg-config libavformat-dev libavcodec-dev libavutil-dev ffmpeg`。标准 Debian 包保持跨架构，需自行构建扫描器。

```sh
python -B -m tools.build_native_scan --check-only
python -B -m tools.build_native_scan
```

第二条命令将通过样片测试的程序放进源码目录下的 `bin`。已有同名文件时会拒绝覆盖。需要配合已安装的桌面版使用时，可以把文件放到单独目录并指定程序的绝对路径，例如 Linux 桌面终端运行

```sh
python3 -B -m tools.build_native_scan --output "$HOME/.local/lib/frameshrink/frameshrink-scan"
FRAMESHRINK_NATIVE_SCAN="$HOME/.local/lib/frameshrink/frameshrink-scan" frameshrink
```

设置 `FRAMESHRINK_NATIVE_SCAN=0` 可禁用。可执行文件与运行库都应来自可信目录，勿指向收到的视频文件夹。开发构建不下载运行库。

## 制作可选安装包

在目标平台运行以下对应命令。Windows 需要 MSYS2 UCRT64 GCC 与 Bash，macOS 需要 Xcode 命令行工具。打包建议使用 Python 3.12。GitHub Actions 的 Desktop installers 可以在手动启动时勾选 `native_scan`。

```sh
python -B -X utf8 tools/build_desktop.py windows --native-scan
python -B -X utf8 tools/build_desktop.py macos --native-scan
```

单独准备本机可移植扫描器可用 `python -B -m tools.build_native_scan --portable`，加 `--check-only` 只做临时编译和样片测试。Windows 的 PyInstaller 打包脚本也支持 `-NativeScan`。可选构建使用 [FFmpeg 8.1.3 原始源码](https://ffmpeg.org/releases/ffmpeg-8.1.3.tar.xz)，按仓库固定 SHA-256 校验后编译独立动态库，仅启用本地文件读取。Windows 缺少 GNU make、cmp 时，从 MSYS2 下载校验过的构建工具到临时目录。不会修改电脑的系统 PATH，也不会安装系统软件。

独立的 `frameshrink-scan` 包附带原始 FFmpeg 源码、许可、扫描器源码和构建脚本。扫描器使用私有可替换动态库，视频编码仍需桌面安装说明所列 FFmpeg 工具。这个包仅适配构建主机的架构。

0.2.19 macOS 和 Linux 离线包由 `tools/build_unix_offline.py` 编译扫描器，源码和许可放在包内 `notices/frameshrink-scan`。Linux 本机可用 GCC、G++、Make 和 NASM 运行上述 `--portable` 命令。Windows 缺少 NASM 时在本次临时工作区内提取经过校验的工具。Linux 和 Intel Mac 没有 NASM 时会停用 x86 汇编优化。
