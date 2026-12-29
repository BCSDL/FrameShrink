# macOS 和 Linux 桌面版

从 [GitHub Releases](https://github.com/BCSDL/FrameShrink/releases) 下载与处理器、系统相符的包和同名 `.sha256` 文件。下面以 0.2.16 为例，换版本时请同时替换包名和校验文件名。安装包内有 Python、Qt、FFmpeg、ffprobe，视频处理完全在本地运行。Linux 的驱动、桌面运行库和中文字体由系统提供，Flatpak 还需要共享运行时。可选的局域网服务端请参阅 [wheel 安装说明](DESKTOP.md#使用-wheel)。

## 选择安装包

| 环境 | 文件 | 操作 |
| --- | --- | --- |
| Mac，Apple 芯片 | `FrameShrink-0.2.16-macOS-arm64.dmg` | 打开映像，将 `FrameShrink.app` 拖到「应用程序」，推出映像后从「应用程序」启动。 |
| Mac，Intel | `FrameShrink-0.2.16-macOS-x86_64.dmg` | 同上。 |
| Linux，x86-64，直接运行 | `FrameShrink-0.2.16-Linux-x86_64.AppImage` | 在属性中允许作为程序执行，双击启动。 |
| Linux，x86-64，软件中心管理 | `FrameShrink-0.2.16-Linux-x86_64.flatpak` | 用支持 Flatpak 的软件中心打开，安装后从应用菜单启动。 |

macOS 可用 `shasum -a 256 -c FrameShrink-0.2.16-macOS-arm64.dmg.sha256` 校验。Intel Mac 请换用对应文件名。Mac 包使用本地签名，未使用 Apple Developer ID 签名和公证。下载后可能被系统安全策略拦截。遇到这种情况，保留可用的旧版本，也可使用 [源码安装方式](DESKTOP.md#使用-wheel)。

Linux 示例在安装包和校验文件所在的目录执行。AppImage 在缺少可用 FUSE 的环境可加 `--appimage-extract-and-run`，每次启动需要少量解包时间。

```sh
sha256sum -c FrameShrink-0.2.16-Linux-x86_64.AppImage.sha256
chmod +x FrameShrink-0.2.16-Linux-x86_64.AppImage
./FrameShrink-0.2.16-Linux-x86_64.AppImage
```

Flatpak 首次安装时，如系统缺少 Freedesktop Platform 25.08，请按提示联网获取运行时。安装和升级均可用 [Flatpak 安装命令](https://docs.flatpak.org/en/latest/flatpak-command-reference.html#flatpak-install)。

```sh
sha256sum -c FrameShrink-0.2.16-Linux-x86_64.flatpak.sha256
flatpak install --user --or-update ./FrameShrink-0.2.16-Linux-x86_64.flatpak
flatpak run org.frameshrink.desktop
```

Flatpak 默认可读写系统视频和下载目录，以及 `/run/media`、`/media`、`/mnt` 下挂载的存储。若沙箱无法持久访问其他目录，建议把输入、监视和输出目录选在可访问位置。硬编还取决于系统驱动在运行环境中是否可用，请以帧度检测结果为准。

## 升级时保留数据

1. 在「工具」中检查桌面更新。程序按架构或安装格式选择下载包。确认保存时会校验大小和 SHA-256。程序不会后台替换自身。
2. 完成当前任务，暂停自动队列，退出应用。Mac 请用新映像里的应用替换旧应用。AppImage 请先保留原文件，直接打开新文件。Flatpak 用上方命令覆盖安装，沿用原用户和安装范围。
3. 重新打开后检查输出目录、预设和队列。确认可以正常使用后再移除旧应用。请保留原始素材、输出目录、其中的 `.frameshrink-checkpoints` 以及用户配置。恢复分段前会检查源文件、工具、设备和参数。条件变化时可保留旧数据，回到原版本继续。

同一用户、同一安装类型升级沿用应用标识。Flatpak 使用独立的 `~/.var/app/org.frameshrink.desktop` 用户目录，切换到或离开沙箱时不自动迁移宿主机偏好。升级时请勿清除应用数据。应用内日志位置见 [桌面说明](DESKTOP.md#本机处理和日志)。

## 构建与验收

在原生处理器和系统上安装 Python 3.12。Linux 还需要 `flatpak`、`squashfs-tools` 和 Qt 的桌面运行库，完整列表见 [工作流](../.github/workflows/unix-offline.yml)。构建过程需要联网下载并校验 [Jellyfin FFmpeg](https://github.com/jellyfin/jellyfin-ffmpeg/releases/tag/v8.1.3-2)、许可证文本及 Linux 的 [AppImage runtime](https://github.com/AppImage/type2-runtime/tree/20251108)。

```sh
python -m pip install -r requirements.txt PySide6-Essentials==6.11.2 psutil==7.2.2 PyInstaller==6.22.3 Pillow==13.0.0
python -B tools/build_unix_offline.py --arch "$(uname -m)"
```

- `--check-only` 只验收，完成后清理包。Linux 的 `--appimage-only` 可单独构建 AppImage。默认将验证通过的包和校验文件发布到 `dist/installers`，按架构和包型分别保留最近两个通过验证的版本。
- Mac 会只读挂载映像、核对架构和应用签名。Linux 会解开 AppImage、将 Flatpak 安装到隔离目录。应用目录中的实际程序在没有系统 FFmpeg 的 PATH 下完成无损压缩、组合拆分、0.5 倍保音高变速和旋转镜像。Flatpak 这一步直接运行已安装的程序，沙箱内的驱动和文件访问需要另测。
- 云端工作流另外运行固定提交的 0.2.15 桌面源码和新版程序，在隔离的 Qt INI 配置下实际导出，验证输入目录、输出目录和监视文件夹预设。Linux 还通过 Xvfb 测试 AppImage 的 X11 启动。该测试不覆盖所有主机偏好存储和跨版本分段恢复。
- 发布步骤按相同版本号校验附件。仓库中已经存在的同名包及校验文件会重新核对，出现不完整或不匹配就停止，保留现有附件。
