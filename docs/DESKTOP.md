# 桌面安装

[0.2.16 安装及升级指南](upgrade-0.2.16.md) · [macOS 和 Linux 离线包](unix-offline.md)

## Windows 10 22H2 / Windows 11 x64 离线桌面版

从 0.2.15 开发版开始，Windows 有两种离线包。两种都带有相同的桌面程序、Python、Qt、FFmpeg 和 ffprobe，无需预装运行环境。安装仅针对当前用户。可选的局域网服务端命令行程序仍需单独使用下方的 wheel 或脚本安装。请根据 [Releases 实际附件](https://github.com/BCSDL/FrameShrink/releases) 选择版本。0.2.7 预发布只有旧式安装脚本，0.2.14 仅发布了手机包。

- **安装版**　双击 `FrameShrink-版本-Windows-Setup.exe`，按中文向导选择安装位置和是否创建桌面快捷方式。在开始菜单搜索 FrameShrink。升级前完成任务并退出帧度，再运行新版安装器。默认沿用原安装目录。卸载可在 Windows「设置 → 应用 → 已安装的应用」中进行。
- **便携版**　把 `FrameShrink-版本-Windows-Portable.zip` 完整解压到新目录，双击其中的 `FrameShrink.exe`。请保留相邻的 `_internal` 和 `notices`。切换版本时先关闭旧版，再打开新目录中的程序。验证正常后可移除旧的应用文件。便携版与安装版共享当前用户的设置，移动文件夹不会带走设置。
- **从 0.2.7 升级**　可以直接选择新版离线包。安装版请使用独立程序目录，不要覆盖原便携版或旧 Python 环境。原脚本安装器的程序目录会保留。请保留日志、断点和用户文件。切换前完成正在处理的任务，跨版本未完成任务的断点兼容性不作保证。

0.2.16 的「工具 → 检查桌面更新」默认检查正式版，预发布版可单独勾选。启动检查默认关闭。下载后核对大小和 SHA-256。安装版经确认会退出并升级，自检通过后重新打开。其他包型按提示手动安装。Windows 版没有代码签名，安装时可能显示未知发布者。

### 验证范围

本机使用同一个隔离配置目录，依次运行 0.2.7 便携程序、0.2.15 测试安装版及从 ZIP 解压的便携版。三个程序均可处理带 AAC 的 48 帧样片。自定义输入目录在重装、卸载与切换包型后保持一致。安装及卸载测试使用独立测试目录，并未修改日常配置。另用新便携包与 RTX 4090 Laptop 实测 HEVC Main 10、BT.2020/PQ 及 AAC，360 帧，4 MiB 上限，经过两轮编码输出 4,075,711 字节。此处未验证跨版本断点或全部预设。

## 旧版和兼容安装脚本

使用 build_desktop.py 构建的 Windows 和 macOS 兼容脚本包在缺少可用的 FFmpeg 或 ffprobe 时联网获取专用副本，不修改系统 PATH。首次运行需要 Python、网络和桌面会话。0.2.7 的脚本包和 Mac 包还需自行预装 FFmpeg 6.1 或更新版本。

| 系统 | 安装 | 启动 |
| --- | --- | --- |
| Windows 旧式 ZIP | 安装 Python 3.10 或更新版本并加入 PATH。解压 Windows-Setup.zip，双击 `install.cmd`，首次联网安装 Qt 等依赖。 | 开始菜单 → FrameShrink。项目开发机也可双击根目录的「启动帧度.bat」。 |
| macOS | 准备适合本机架构的 Python 3.10 或新版，例如 `brew install python`。将压缩包或 DMG 内的 `FrameShrink.app` 拖入「应用程序」。 | 双击打开。首次联网创建用户专用 Python 环境。此构建未使用 Developer ID 签名或公证，启用组织安全限制的 Mac 可能需要用下方源码方式启动。 |
| Debian 13 | 在安装包目录运行 `sudo apt install ./frameshrink_*_all.deb`。apt 安装 Qt、FFmpeg 和系统依赖。 | 应用菜单 → 帧度，或运行 `frameshrink`。 |
| 其他 Linux 桌面 | 通过发行版安装 Python、venv、Qt 所需 X11/Wayland 运行库和中文字体，然后使用下方 wheel 安装。FFmpeg 可用系统包或以下专用工具。 | 运行虚拟环境里的 `frameshrink`。 |

需要 AV1 无损像素旋转或无损编码时，请在首次启动前准备含 `libaom-av1` 的 FFmpeg。Mac 可用 [Homebrew 完整版](https://formulae.brew.sh/formula/ffmpeg-full) 的 `brew install ffmpeg-full`。专用工具支持的编码器随平台而异，硬编还取决于驱动与实际试编结果。

### 专用工具和离线使用

Windows 脚本安装器使用 [Gyan 9.1 Essentials](https://github.com/GyanD/codexffmpeg/releases/tag/9.1)。macOS 和 Linux 的 x86-64、ARM64 使用 [Jellyfin FFmpeg 8.1.3-2](https://github.com/jellyfin/jellyfin-ffmpeg/releases/tag/v8.1.3-2) 的 portable GPL 构建。安装器验证原始压缩包的 SHA-256，只提取两个程序并检查版本。桌面界面与手机控制台优先使用校验通过的专用工具，后续处理无需联网。Windows 解压后的专用工具约 211 MiB。

在帧度虚拟环境中运行 `python -m compressor.ffmpeg_setup` 可补装或修复。指定 `--private` 可忽略现有系统工具。若下载不便，按 [安装脚本中的平台和文件名](https://github.com/BCSDL/FrameShrink/blob/main/compressor/ffmpeg_setup.py) 预先下载对应的完整原始包，用 `--archive 路径` 安装。Windows 的 `install.ps1` 也接受 `-PrivateFFmpeg` 或 `-FFmpegArchive 路径`。这些选项仅用于 FFmpeg，首次安装 Qt 等 Python 包仍需可用的软件源或本地 wheel。

Windows 验证时，从安装器和应用的 PATH 中移除系统 FFmpeg 及 ffprobe，安装到含中文和空格的目录，实际通过 GUI 无损压缩、按大小和时间拆分、0.5 倍保音高变速、旋转镜像校验。可运行 `python tools/verify_desktop_install.py 应用路径 --without-system-ffmpeg` 复测。测试脚本本身用主机 FFmpeg 生成样片。Ubuntu x64 在 WSL 中验证过专用引擎安装、离线复用和 30 帧 H.264 编码及读取。macOS 已核对下载包和启动脚本，此处未验证真机安装。

Windows 旧式脚本安装器依赖 PowerShell 5.1 或更新版本。卸载时可移除开始菜单中的 FrameShrink 快捷方式和 `%LOCALAPPDATA%\FrameShrink\app-版本号` 目录。macOS 可移除应用程序及个人 `~/Library/Application Support/FrameShrink/venv-版本号`。如果安装中断，请先退出安装进程，再移除同目录的对应 `.lock` 空目录并重试。Debian 使用 `sudo apt remove frameshrink`。

## 使用 wheel

从源码目录运行 `python -m pip install .`，或者在干净虚拟环境里运行 `python -m pip install /path/to/frameshrink-版本号-py3-none-any.whl`。启动命令是 `frameshrink`。手机远程控制台是可选组件，使用 `python -m pip install ".[lan]"` 或在 wheel 路径后加 `[lan]` 安装。运行 `frameshrink-lan --help` 查看参数。Windows 旧式脚本包和 macOS 安装脚本已包含该组件，Debian 包只安装桌面功能。

## 本机处理和日志

- Windows 在可用的适配器上实测 NVIDIA NVENC、Intel QSV 和 AMD AMF。
- Linux 使用 libcuda 枚举 NVIDIA 卡，使用 DRM render 节点区分 Intel 卡。只有 FFmpeg 微型编码测试成功的编码器可参与任务。AMD VA-API 尚未接入。
- macOS 使用 FFmpeg 的 H.264/HEVC VideoToolbox 编码器。应用会实际试编，当前素材的硬解硬编组合会再做预检。真无损使用已验证的软件编码路径。
- 任务日志在 Windows 的 `%LOCALAPPDATA%\FrameShrink\logs`、macOS 的 `~/Library/Logs/FrameShrink`、Linux 的 `$XDG_STATE_HOME/FrameShrink/logs`（默认 `~/.local/state/FrameShrink/logs`）。

## 监视文件夹

1. 在主窗口选好处理方式、目标大小、设备、并发数和运行预算。在「01 源视频与任务队列」打开「监视文件夹」，启用监视，选择录屏目录，把当前设置保存为自动预设。之后手动处理其他视频时可以独立改设置。
2. 选择输出位置。默认选项是在源目录新建 `FrameShrink` 子目录，也可选系统视频目录中的 `FrameShrink` 或另指定一个目录。监视只读取源目录的直属视频。首次启用时已有的文件跳过，新文件大小和修改时间稳定至少 30 秒，并通过本机可用的写入检查后才开始。
3. 选择「等待负载回落」「繁忙时按滑条最低档」或「用户和硬件都空闲」。新任务和正在分析、编码的任务都会按所选策略让步。最低档是 10% 运行时间预算，实际显卡利用率和功耗随素材、驱动而变。资源恢复后使用预设原值。还可以限制本地运行时段，例如 22:00–07:00。
4. 保持帧度运行，窗口可最小化。再次打开「自动队列」能看当前文件、等待原因、最近结果，或暂停和重试失败项。关闭程序会安全停止；再次启动后自动补扫，并恢复未完成的监视任务。手动队列运行时自动队列让步。长片要从已编码分段继续，请在保存预设前开启「断点续作」。

Windows 使用当前会话的最近输入时间判断用户空闲。CPU 和支持逐进程计数的 GPU 会扣除帧度自身的占用，多显卡机器参考可测显卡里最忙的引擎。仅提供总量的驱动在编码中会显示「参考开工前占用」。纯 CPU 预设只看 CPU。桌面当前的视频处理链使用 CPU 和 GPU。无法读取输入空闲时，「仅空闲」策略会显示原因并等待。[Windows 输入空闲检测](https://learn.microsoft.com/en-us/windows/win32/api/winuser/nf-winuser-getlastinputinfo)

## 构建安装包

在 Windows x64 上准备 64 位 Python 3.12 和生成测试素材所需的 FFmpeg，在仓库根目录执行以下命令。

```powershell
python -m pip install -r requirements.txt PyInstaller==6.22.3 Pillow==13.0.0
python -B -X utf8 tools/build_windows.py
```

该命令在线获取经摘要校验的 [Inno Setup](https://jrsoftware.org/inno-setup/downloads)、[FFmpeg](https://github.com/FFmpeg-Builds/FFmpeg-Builds/releases/tag/autobuild-2026-11-30-12-45) 和许可文本。生成的安装包可离线使用。若需内置原生扫描器，配置 [MSYS2 编译工具](native-scan.md) 并加 `--native-scan`，或用 `--scanner 路径` 提供经过验证的专用目录。构建会核对 ZIP 的每个文件，用测试旧版验证覆盖升级、用户文件保留和卸载，验证便携版与安装版均能独立完成四种导出。成功后才在 `dist/installers` 中按类型保存最近两版和校验文件。

GitHub 的 Desktop installers 工作流支持手动构建。Windows 离线包在 `FrameShrink-Windows-Offline` 构件中。使用与桌面版本一致的 `v主版本.次版本.修订号` 发布时，工作流在桌面各项检查通过后附加 Windows 离线包及其校验文件，保留已上传且通过检查的同名包。发布前需核对 [第三方组件和对应源码](../THIRD_PARTY.md)。

### 兼容脚本包和非 Windows 平台

先安装 Python 3.10 或更新版本，运行 `python tools/build_desktop.py windows macos` 生成应用 wheel、Windows 安装 ZIP、macOS 应用 ZIP。在 macOS 运行同一命令也会生成 DMG。在安装了 dpkg-deb 的 Linux 上运行 `python tools/build_desktop.py debian` 生成 Deb。默认输出目录为 `dist/installers`。本地依赖各自来自 pip 或系统仓库，安装脚本需要网络。桌面工作流可手动构建、安装并测试后生成下载用构建产物。
