# 帧度 · 在 Windows 上安装 iPhone 和 iPad 版

设备需要 iOS 或 iPadOS 16 及以上。GitHub 提供未签名的 ARM64 真机包，个人签名在本机完成。帧度的脚本不经手 Apple 账户、验证码、证书或设备配对文件。

## 第一次安装

1. 安装 [Sidelight 官方 Windows 版](https://github.com/second-light/Sidelight/releases)。首次连接请用 USB 数据线，解锁手机，核实电脑后在手机上确认信任。若电脑看不到手机，先检查 Apple Devices 和 USB 驱动。Sidelight 可能在配对后自动启用[无线同步](https://github.com/second-light/Sidelight/blob/v1.0.2/docs/without-the-cable.md)。
2. 打开 [0.2.7 下载页](https://github.com/BCSDL/FrameShrink/releases/tag/v0.2.7)，下载 `FrameShrink-0.2.7-iOS-unsigned.ipa` 和相邻的 `.ipa.sha256`。用 PowerShell 的 `Get-FileHash` 核对 SHA-256，或使用下方助手自动校验。
3. 点击 Sidelight 中央的 **Drop an app here** 选择 IPA，也可以拖入。核对左上角目标设备、应用名「帧度」、原始标识 `org.frameshrink.mobile` 和版本。在 Sidelight 本机登录自己的 Apple 账户。遇到要求撤销现有证书的提示，先取消，以免影响同一账户下其他应用。
4. 只安装时保持 **Auto Refresh** 关闭，点击 **Install**。如需自动续签，在点击安装前打开该开关，首次启用可能会让 Sidelight 随 Windows 登录启动。等到 **Finished!** 后在手机上打开帧度。若系统要求，请在设备上核对开发者身份，按 [Apple 开发者模式说明](https://developer.apple.com/documentation/xcode/enabling-developer-mode-on-a-device) 自行操作。
5. 先用一段短视频试导出，检查文件可播放、画面方向、声音同步和目标体积。原生版监视文件夹需保持应用在前台。确认外部保存的文件可用后再清理测试副本。

## 续签和版本更新

[Apple 免费个人团队的描述文件有效期为 7 天](https://developer.apple.com/help/account/basics/about-your-developer-account/)。[Sidelight 自动续签](https://github.com/second-light/Sidelight/blob/v1.0.2/docs/auto-refresh.md)需要电脑开机、Sidelight 在运行且手机可通过 Wi-Fi 或 USB 连接。请在到期前检查托盘中的续签状态，长期关机或离开本机网络可能导致过期。

更新帧度时重新导入新版 IPA，沿用相同的 Apple 账户和应用标识。先备份重要输出，保留原应用。自动续签仅维持已安装版本的有效期。

## Windows 双击助手

使用包含助手的[当前源码](https://github.com/BCSDL/FrameShrink/archive/refs/heads/main.zip)，完整解压到可写目录。需要 Python 3.10 或更高版本，无需安装桌面版的 Qt、FFmpeg 或第三方 Python 包。

双击根目录的 **用Sidelight安装帧度.bat**。助手检查最近 30 条 GitHub 发布记录，选择带 IPA 和校验文件的最高三段数字版本，包含预发布版。校验 GitHub 附件摘要、校验文件、应用标识、版本和 ARM64 真机程序后，打开 Sidelight 并在资源管理器选中 IPA。请按上面第 3 步继续。

已校验文件保存在 `dist/<版本>/iOS/`。助手保留当前和上一个校验通过的版本。查询发布记录时遇到网络故障可使用已验证的本地包。远端同版本 IPA 指纹发生变化时助手会停止，先核查发布来源。

```powershell
# 只下载、验证和检查 Sidelight 路径，不打开窗口
.\用Sidelight安装帧度.bat --check
# 离线使用已校验的本地包
.\用Sidelight安装帧度.bat --local-only
# 手动指定便携版的位置
.\用Sidelight安装帧度.bat --sidelight 'D:\Apps\Sidelight\Sidelight.exe'
```

## 自行构建

在装有 Xcode 和 XcodeGen 的 Mac 上，从仓库根目录运行 `python3 -B mobile-local/ios/package.py`。也可手动运行 [iOS device IPA](https://github.com/BCSDL/FrameShrink/actions/workflows/ios-device.yml) 并下载该次运行的构建产物。手动运行只生成构建产物。发布新版本时，工作流会向版本匹配的 Release 附加 IPA 和校验文件，保留已有同名附件。GitHub 构建无需 Apple 账户或个人证书。

## 0.2.7 验证范围

[真机包构建](https://github.com/BCSDL/FrameShrink/actions/runs/49903313759)生成 ARM64、iPhoneOS、构建号 207 的未签名 IPA。[模拟器 9 项测试和网页测试](https://github.com/BCSDL/FrameShrink/actions/runs/49903313678)通过。Windows 从公开发布链接下载的 IPA 为 281140 字节，SHA-256 为 `0d80260b132177564887f1f4287e134fe1878e2d0ee63ac7b995bf33ccb4c690`。Sidelight 1.0.2 通过 Wi-Fi 在一台 iPhone 上完成安装，Auto Refresh 关闭。此轮未验证真机启动、视频导出、自动续签和 iPad 安装。
