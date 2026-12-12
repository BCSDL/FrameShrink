# 桌面安装

各平台使用同一套压缩、拆分和校验代码。安装包只带帧度自己的代码。FFmpeg 与 ffprobe 至少需要 6.1，建议使用包含 libx264、libx265 的 7.1 或更新版本。图形界面需要桌面会话。

| 系统 | 安装 | 启动 |
| --- | --- | --- |
| Windows 10/11 x64 | 安装 Python 3.10 或更新版本并加入 PATH；安装 FFmpeg，例如 `winget install --id Gyan.FFmpeg -e`。解压 Windows-Setup.zip，双击 `install.cmd`，首次联网安装 Qt 等依赖。 | 开始菜单 → FrameShrink。项目开发机也可双击根目录的「启动帧度.bat」。 |
| macOS | 准备适合本机架构的 Python 和 FFmpeg，例如 `brew install python ffmpeg`。将压缩包或 DMG 内的 `FrameShrink.app` 拖入「应用程序」。 | 双击打开。首次联网创建用户专用 Python 环境。此构建未使用 Developer ID 签名或公证，启用组织安全限制的 Mac 可能需要用下方源码方式启动。 |
| Debian 13 | 在安装包目录运行 `sudo apt install ./frameshrink_*_all.deb`。apt 安装 Qt、FFmpeg 和系统依赖。 | 应用菜单 → 帧度，或运行 `frameshrink`。 |
| 其他 Linux 桌面 | 通过发行版安装 FFmpeg、Python、venv、Qt 所需 X11/Wayland 运行库和中文字体，然后使用下方 wheel 安装。 | 运行虚拟环境里的 `frameshrink`。 |

在 Mac 上需要对 AV1 进行无损像素旋转或无损编码时，可运行 `brew install ffmpeg-full`。应用启动器会优先使用这个带有 `libaom-av1` 编码器的版本。[Homebrew 完整版](https://formulae.brew.sh/formula/ffmpeg-full)

Windows 安装器依赖 PowerShell 5.1 或更新版本。卸载时可移除开始菜单中的 FrameShrink 快捷方式和 `%LOCALAPPDATA%\FrameShrink\app-版本号` 目录。macOS 可移除应用程序及个人 `~/Library/Application Support/FrameShrink/venv-版本号`。如果安装中断，请先退出安装进程，再移除同目录的对应 `.lock` 空目录并重试。Debian 使用 `sudo apt remove frameshrink`。

## 使用 wheel

从源码目录运行 `python -m pip install .`，或者在干净虚拟环境里运行 `python -m pip install /path/to/frameshrink-版本号-py3-none-any.whl`。启动命令是 `frameshrink`。手机远程控制台是可选组件，使用 `python -m pip install ".[lan]"` 或在 wheel 路径后加 `[lan]` 安装。运行 `frameshrink-lan --help` 查看参数。Windows 和 macOS 的安装脚本已包含该组件，Debian 包只安装桌面功能。

## 本机处理和日志

- Windows 在可用的适配器上实测 NVIDIA NVENC、Intel QSV 和 AMD AMF。
- Linux 使用 libcuda 枚举 NVIDIA 卡，使用 DRM render 节点区分 Intel 卡。只有 FFmpeg 微型编码测试成功的编码器可参与任务。AMD VA-API 尚未接入。
- macOS 使用 FFmpeg 的 H.264/HEVC VideoToolbox 编码器。应用会实际试编，当前素材的硬解硬编组合会再做预检。真无损使用已验证的软件编码路径。
- 任务日志在 Windows 的 `%LOCALAPPDATA%\FrameShrink\logs`、macOS 的 `~/Library/Logs/FrameShrink`、Linux 的 `$XDG_STATE_HOME/FrameShrink/logs`（默认 `~/.local/state/FrameShrink/logs`）。

## 构建安装包

先安装 Python 3.10 或更新版本，运行 `python tools/build_desktop.py windows macos` 生成应用 wheel、Windows 安装 ZIP、macOS 应用 ZIP。在 macOS 运行同一命令也会生成 DMG。在安装了 dpkg-deb 的 Linux 上运行 `python tools/build_desktop.py debian` 生成 Deb。默认输出目录为 `dist/installers`。本地依赖各自来自 pip 或系统仓库，安装脚本需要网络。桌面工作流可手动构建、安装并测试后生成下载用构建产物。
