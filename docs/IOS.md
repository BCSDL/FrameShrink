# 帧度 · 在 Windows 上安装 iPhone 和 iPad 版

帧度在同一个应用中集成 [FFmpeg、libx264 和 libx265](native-engine.md)。默认硬件加速，保留所有原音轨。勾选「强制 CPU 软解软编」后，可用内置引擎处理兼容的 H.264 和 HEVC 文件。单独的「原码流拆分」可以按大小或时间分段。沿用原有的应用标识和签名团队。

设备需要 iOS 或 iPadOS 16 及以上。GitHub 提供未签名的 ARM64 真机包，个人签名在本机完成。登录、验证和证书由 Sidelight 管理。无线助手通过已配对的设备连接读取帧度版本，并在本机检查签名后的应用标识、设备和有效期。

锁屏导出需要系统允许持续后台处理。请等待应用显示「可锁屏」，导出过程中不要划掉应用。请参阅[实际支持范围](native-engine.md)。

## 第一次安装

1. 安装 [Sidelight 官方 Windows 版](https://github.com/second-light/Sidelight/releases)。首次连接请用 USB 数据线，解锁手机，核实电脑后在手机上确认信任。若电脑看不到手机，先检查 Apple Devices 和 USB 驱动。Sidelight 可能在配对后自动启用[无线同步](https://github.com/second-light/Sidelight/blob/v1.0.2/docs/without-the-cable.md)。
2. 打开 [正式发布页](https://github.com/BCSDL/FrameShrink/releases/latest)，下载 `FrameShrink-<版本>-iOS-unsigned.ipa` 和相邻的 `.ipa.sha256`。用 PowerShell 的 `Get-FileHash` 核对 SHA-256，或使用下方助手自动校验。
3. 点击 Sidelight 中央的 **Drop an app here** 选择 IPA，也可以拖入。核对左上角目标设备、应用名「帧度」、原始标识 `org.frameshrink.mobile` 和版本。在 Sidelight 本机登录自己的 Apple 账户。遇到要求撤销现有证书的提示，先取消，以免影响同一账户下其他应用。
4. 只安装时保持 **Auto Refresh** 关闭，点击 **Install**。如需自动续签，在点击安装前打开该开关，首次启用可能会让 Sidelight 随 Windows 登录启动。等到 **Finished!** 后在手机上打开帧度。若系统要求，请在设备上核对开发者身份，按 [Apple 开发者模式说明](https://developer.apple.com/documentation/xcode/enabling-developer-mode-on-a-device) 自行操作。
5. 先用一段短视频试导出，检查文件可播放、画面方向、声音同步和目标体积。原生版监视文件夹需保持应用在前台。确认外部保存的文件可用后再清理测试副本。

## 续签和版本更新

[Apple 免费个人团队的描述文件有效期为 7 天](https://developer.apple.com/help/account/basics/about-your-developer-account/)。[Sidelight 自动续签](https://github.com/second-light/Sidelight/blob/v1.0.2/docs/auto-refresh.md)需要电脑开机、Sidelight 在运行且手机可通过 Wi-Fi 或 USB 连接。请在到期前检查托盘中的续签状态，长期关机或离开本机网络可能导致过期。

从 0.2.16 起，在手机的「版本更新」中点「检查更新」可查看更新内容。默认只看正式版。「启动时检查更新」和「包括预发布版」默认关闭。联网只查询公开发布记录，手机不会自行安装或续签。Sidelight 自动续签仅维持已安装版本的有效期。

1. 保存成品，等压缩、拆分、真机测试和队列操作结束。还有待处理文件时，请暂停自动队列。新版本不会为正在处理的任务批准无线安装。
2. 在 0.2.16 或更高版本点「为无线升级暂停新任务」。手机暂缓新任务 15 分钟。请保持解锁，在前 10 分钟内使用下方 Wi-Fi 命令升级。中途放弃可在手机取消准备。已经开始外部安装时请等待完成再恢复处理。
3. 沿用相同的 Apple 账户、签名团队和应用标识，**直接覆盖，切勿先卸载**。更新后确认版本、预设和监视目录权限，手动恢复先前暂停的队列。手动导出选项从 0.2.16 起保存，旧版未保存的临时选项无法恢复。续作兼容 214 和 215 版生成的同参数分段，请选回同一源文件和参数。

直接拖入 Sidelight 或通过第三方工具安装时，手机无法拦截外部安装。请自行确认空闲并暂停新任务。

## Windows 双击助手

使用包含助手的[当前源码](https://github.com/BCSDL/FrameShrink/archive/refs/heads/main.zip)，完整解压到可写目录。需要 Python 3.10 或更高版本，无需安装桌面版的 Qt、FFmpeg 或第三方 Python 包。

双击根目录的 **用Sidelight安装帧度.bat**。助手检查最近 30 条 GitHub 发布记录，选择带 IPA 和校验文件的最高三段数字正式版。需要预发布版可加 `--previews`。校验 GitHub 附件摘要、校验文件、应用标识、版本和 ARM64 真机程序后，打开 Sidelight 并在资源管理器选中 IPA。请按上面第 3 步继续。

已校验文件保存在 `dist/<版本>/iOS/`。助手保留当前和上一个校验通过的版本。无法核实在线正式版时，确认本地版本后可加 `--local-only` 使用已验证的最高本地版本，其中可能包含预发布版。远端同版本 IPA 指纹发生变化时助手会停止，先核查发布来源。

```powershell
# 只下载、验证和检查 Sidelight 路径，不打开窗口
.\用Sidelight安装帧度.bat --check
# 离线使用已校验的本地包
.\用Sidelight安装帧度.bat --local-only
# 手动指定便携版的位置
.\用Sidelight安装帧度.bat --sidelight 'D:\Apps\Sidelight\Sidelight.exe'
```

## 用命令行通过 Wi-Fi 更新

首次安装完成后，确保电脑和已解锁的设备在同一局域网，并已信任配对。使用 [Sidelight 1.0.2 官方发布页](https://github.com/second-light/Sidelight/releases/tag/v1.0.2)的 `sidelight-cli-windows-x86_64.exe`，保存为 `%LOCALAPPDATA%\Programs\Sidelight-CLI\sidelight-cli.exe`。助手核对本版 CLI 的 SHA-256。需要 Python 3.12、pymobiledevice3 11.77.5 以及 Sidelight 已登录的原账户。

```powershell
# 从帧度源码根目录运行。若使用其他 Python 环境，请改成对应的解释器路径。
$py = "$env:LOCALAPPDATA\Programs\Sidelight-CLI\device-tools\Scripts\python.exe"
# 首次搭建环境时执行下面两行，已安装则跳过
# py -3.12 -m venv "$env:LOCALAPPDATA\Programs\Sidelight-CLI\device-tools"
# & $py -m pip install pymobiledevice3==11.77.5
# 检查设备、包和后台任务标识，不安装
& $py -B -X utf8 tools/ios_wifi_install.py --check
# 仅用于手机上仍是 0.2.15 或更早的版本。确认无任务、已保存成品并暂停队列后执行
& $py -B -X utf8 tools/ios_wifi_install.py --confirm-legacy-idle
# 从 0.2.16 起，在手机上暂停新任务后签名、覆盖安装并回读版本
& $py -B -X utf8 tools/ios_wifi_install.py
# 手动重签同一版本，使用已校验的本地包
& $py -B -X utf8 tools/ios_wifi_install.py --local-only --allow-same-version
```

命令行与双击助手使用相同发布渠道。旧版没有手机端空闲检查，必须手动确认。0.2.16 起，无线助手在签名前和安装前分别核对手机应用容器中的暂停记录。取消、过期、记录变化或读取失败都会阻止安装，旧版确认参数不能绕过这项检查。若提示许可无效，请检查两端时钟、解锁手机并重新准备升级。仅检查模式不会签名、安装或要求暂停。

若有多台设备，请添加 `--host` 和目标设备的局域网 IP。助手不会开启定时续签。临时签名包用完即回收。个人签名可能改变应用标识，首次 GUI 安装后若只显示「建议保持前台」，可通过上面的同版本重签命令修正后台标识。

## 指定大小导出

手动选择「指定大小」时，已经小于上限的原片会直接复制。超过上限时，默认只重编视频，先扣除原音频、字幕和封装占用，再按实际编码进度调整视频码率。仅当成品达到或超过上限才降低预算重试，最多三轮。无法保留原音轨或原格式时会停止并说明原因。需要变速时，音频跟随变速。高级菜单的「使用系统兼容导出」可能改变音频、视频和元数据。

默认路径适用于应用能安全重封装的单视频轨、非分片 MP4、M4V 和 MOV。支持常见 H.264 和 HEVC 配置。加密、外部引用、复杂编辑列表、部分 HDR 扩展和多种视频配置混用的素材可能被拒绝。视频有损重编码会改变压缩数据、帧间预测和关键帧分布。

在 iOS 26 及以上手动开始压缩后，等到界面显示「可锁屏」再锁屏。这表示系统已启动[持续后台任务](https://developer.apple.com/documentation/backgroundtasks/performing-long-running-tasks-on-ios-and-ipados)。如果显示「建议保持前台」，请保持亮屏。系统资源不足、用户取消或强制关闭应用仍可能中断任务。完成后解锁，回到帧度选择保存位置。监视文件夹仍在前台检查。

有些个人签名工具会改变应用标识。若已安装的帧度使用带十位后缀的标识，请将以下示例替换成签名后的完整标识。助手仅在本机调整后台任务标识，校验临时副本后再打开 Sidelight。安装或取消后按回车清理副本。不要将个人副本放到公开仓库。

```powershell
.\用Sidelight安装帧度.bat --local-only --signed-bundle org.frameshrink.mobile.XXXXXXXXXX
```

## 0.2.11 设备能力与 MKV 压缩

指定大小压缩新增 MKV 输入和原封装输出，面向单视频轨的 H.264 或 HEVC 录屏。变速和显示方向仍使用各自原有的封装范围。设备支持某个编解码器不保证能处理任意位深、声道数、分辨率或封装组合。

「编解码」中可查看本机音视频能力。视频编码列表按 1080p 探测，实际导出还要用原片规格创建会话。缺少所需硬件时可手动打开一个「强制 CPU 软解软编」开关。它会约束本次需要转码的视频和音频。系统没有对应软件编解码器、无法确认所选路径或者无法保留原规格时，应用会停止并说明原因。原样复制的音轨无需解码。高级菜单的系统兼容导出由系统自行选择组件，强制 CPU 时禁用。

新建指定大小任务默认原样复制所有音轨。若目标无法容纳原音轨，请提高上限，也可以进入「高级 · 音频与兼容性」另选策略。

| 策略 | 处理方式 |
| --- | --- |
| 自动判断 | 音频占扣除封装开销后可用空间的 35% 及以下时复制，达到 60% 时单轨应急，其余按比例分配。 |
| 单轨应急 | 保留默认轨，未设默认轨则保留第一轨。超过预算时再尝试 AAC。其他音轨会被删除。 |
| 保持原音频体积占比 | 保留全部音轨，按原片音频占比分配空间并核对成品。 |

MKV 降码率目前限单声道或立体声 32 位浮点 PCM 转 AAC。录制了六条八声道浮点 PCM 时请保留默认复制。

### 六轨 OBS 验收

2026-12-17，在 iPhone18,2（iOS 27.0.1）通过 USB 测试。以本地 PQ 录屏生成 120 秒有限范围 HEVC Main 10 样片，加入已知的 HDR10 静态元数据，音频取自 OBS 实录。以下结果按测试用 MKV 对比。用户原片、样片、成品均未上传。

| 检查 | 真机结果 |
| --- | --- |
| 体积 | 输入 1,495,086,198 字节。上限 1,216 MiB。首轮成品 1,269,275,784 字节，约 1,210.48 MiB，占上限的 99.55%。 |
| 性能 | VideoToolbox 硬解硬编。编码、封装和应用内校验共 60.20 秒，平均 119.60 帧/秒，不计 USB 传输和电脑复核。 |
| 锁屏 | 系统批准持续后台任务后锁屏。受保护数据不可用期间，编码计数从 1,592 增至 7,200，共 94 次进度记录，直到完成都处于后台。 |
| 视频 | 输入和输出均完整解码，2560×1600、60 fps、7,200 帧的播放时间一致。保留 10 位 4:2:0、BT.2020、PQ、有限范围。视频有损重编，未断言像素一致。 |
| HDR10 | 在 0、30、60、90、119 秒附近比对，母版显示信息、MaxCLL 1000 和 MaxFALL 400 一致。 |
| 音频 | 保留六条 48 kHz 八声道 32 位浮点 PCM。合计 33,750 包、1,105,920,000 字节，逐包内容、时间、时长、轨道属性一致。 |

本轮未覆盖 iPad、强制 CPU 导出、动态 HDR、长时间电池供电或系统中途终止任务。[验收摘要](iphone-0.2.11-obs-test.json) · [真机包构建](https://github.com/BCSDL/FrameShrink/actions/runs/50173378170) · [模拟器和键盘回归](https://github.com/BCSDL/FrameShrink/actions/runs/50173378237)

### 复测方法

当前脚本默认连接构建 212。复测 0.2.11 硬编时加 `--build 211`。在 212 上验收内置引擎时加 `--native-cpu`，续测也要带同一选项。测试计划写入设备后仍需手动点击开始。样片需包含一条 HEVC Main 10 BT.2020 PQ 视频、两类 HDR10 静态元数据和六条 32 位浮点 PCM。只在本机和已配对设备之间传输。直接使用已有 MKV，或用全范围 BT.2020 PQ 视频及含六轨音频的 OBS 录屏生成 120 秒样片。

```powershell
$py = "$env:LOCALAPPDATA\Programs\Sidelight-CLI\device-tools\Scripts\python.exe"
& $py -B -X utf8 tools/iphone_obs_trial.py --wifi --sample obs.mkv --mib 1216
# 或者生成测试样片
& $py -B -X utf8 tools/iphone_obs_trial.py --wifi --video pq.mp4 --audio recording.mkv
# 已有 MKV 传输中断时，用同一文件核对已传内容后续传
& $py -B -X utf8 tools/iphone_obs_trial.py --wifi --resume --sample obs.mkv --mib 1216
# 断线后，若样片和测试计划已传完，可重新读取
& $py -B -X utf8 tools/iphone_obs_trial.py --wifi --resume
```

打开帧度，点「开始 OBS 六轨锁屏测试」，等到编码进度开始增长再锁屏。手动启动无需挂载开发者镜像。脚本只接受锁屏后仍有编码进度、结束时受保护数据仍不可读且保持后台的记录。还会核对实际编码器是否符合所选模式、严格小于大小上限、全片解码、画面时刻、六条音轨的逐包摘要和五处 HDR10 静态信息。手机完成传输并核对目录后回收本次测试文件，电脑只在终端打印摘要。

## 0.2.10 音频格式与音轨记录

| 操作 | 0.2.10 iOS 原生版 | 验证范围 |
| --- | --- | --- |
| 只压视频，保持声音 | 默认只替换视频轨，保留各条音轨、声道和时间轴。上限容不下时停止。 | iPhone 硬编实测 48 kHz 立体声 AAC-LC，逐包核对见下文。 |
| MP4 原音轨保留 | AAC、ALAC、FLAC、MP3、Opus 双声道及 AC-3、E-AC-3 5.1 声道 | Mac 上用应用内的 Swift 封装代码替换视频，再用 FFmpeg 逐包比对和解码。 |
| MOV 原音轨保留 | 双声道 PCM 16、24、32 位整数和 32 位浮点，另测六条独立的 32 位浮点立体声音轨 | 同一套封装测试。六条独立音轨与一条 5.1 音轨分别验证。 |
| 变速、压缩并变速 | 支持单声道或立体声 AAC，逐轨重新渲染，默认保留音高，可选变调 | 校验采样率、声道数和时长。声音数据会改变。 |
| 高级菜单的系统兼容导出 | 编码由系统决定，音轨或元数据可能变化 | 需要保留原音频时请关闭此项。 |

[Mac 封装测试记录](https://github.com/BCSDL/FrameShrink/actions/runs/49930515446/job/153892531447)包含 11 种编码配置和一组六轨样片，核对了音频包内容、时间戳、声道布局、采样率、可用的位深及轨道信息。它不能保证 iOS 能读取或播放每种组合。0.2.10 无法直接处理 MKV 录屏。MOV 中的六轨测试只验证这种音轨结构。

### 与 Windows 桌面版对照

2026-12-16 在 Windows 用桌面压缩流程重编四段 3 秒 H.264 合成视频，手动选「原样复制」音频。下表每一行是一个文件。四次都低于上限，成品可完整解码。共 24 条音轨，逐轨比较音频包数量、内容哈希、编码、声道布局、采样率和可用位深，全部一致。

| 封装 | 通过的音轨组合 | 成品 / 上限（字节） |
| --- | --- | --- |
| MKV | 6 条独立 32 位浮点 PCM 立体声 | 7,357,283 / 7,379,250 |
| MKV | FLAC、Vorbis、Opus、MP3、AAC 立体声，AC-3、E-AC-3、DTS、TrueHD 5.1 | 1,674,190 / 1,697,919 |
| MOV | PCM 16、24、32 位整数和 32 位浮点，ALAC，均为立体声 | 4,263,560 / 4,268,409 |
| MP4 | AAC、ALAC 立体声，AC-3、E-AC-3 5.1 | 893,026 / 905,580 |

桌面版指定大小时也可选择自动音频策略。需要保留全部录音分轨时，请选择原样复制并留够空间。iOS 0.2.10 的原格式压缩只提供原样复制。

## 真机对照测试

使用已配对的单台设备和 Python 3.11 以上版本，需要 pymobiledevice3 11.77.5、FFmpeg 和 ffprobe。脚本校验 180 秒、1080p60 样片的大小及 SHA-256。自动生成样片需要与原测试一致的 FFmpeg 7.1.1 和 NVENC 环境，也可用 `--sample` 指定相同的原片。默认构建号 212，旧版加 `--build 211`、 `--build 208`、`--build 209` 或 `--build 210`。USB 连接时去掉 `--wifi`。

```powershell
$py = "$env:LOCALAPPDATA\Programs\Sidelight-CLI\device-tools\Scripts\python.exe"
& $py -B -X utf8 tools/iphone_trial.py --wifi
# 中途断线后继续传输或读取手机上已有的结果
& $py -B -X utf8 tools/iphone_trial.py --wifi --resume
```

在应用中点击「开始亮屏与锁屏对照」。首次保持前台，第二次出现「请锁屏」后再按侧键。脚本会分别记录独立硬编探测、实际导出会话、后台进度和受保护数据状态。两次成品会完整解码，核对每帧播放时间、音频包内容和时间戳，成功回收后仅在终端打印验收记录。若锁屏时 Wi-Fi 断开，可在解锁后继续读取。文件名、大小或完成记录有变时会保留现场。

## 自行构建

在装有 Xcode、XcodeGen、Python 3.12、pkg-config 和 CMake 3.31.6 的 Mac 上，从仓库根目录运行 `python3 -B mobile-local/ios/package.py`。也可手动运行 [iOS device IPA](https://github.com/BCSDL/FrameShrink/actions/workflows/ios-device.yml) 并下载该次运行的构建产物。手动运行只生成构建产物。发布新版本时，工作流会向版本匹配的 Release 附加 IPA 和校验文件，保留已有同名附件。GitHub 构建无需 Apple 账户或个人证书。

## 0.2.10 HDR10 锁屏验收

2026-12-16，通过 Wi-Fi 使用 Sidelight CLI 1.0.2 覆盖安装到 iPhone18,2，系统 iOS 27.0.1。在一段 PQ 录屏的基础上制作 600 秒、1920×1200、60 fps、HEVC Main 10、BT.2020/PQ、有限范围的测试片，添加已知的 HDR10 静态元数据，保留 48 kHz 立体声 AAC。以下比较以制成的测试片为准。

开始约 2.24 秒后确认锁屏。手机锁屏后继续工作约 167.50 秒，写出成品和完成记录。实际编码会话确认硬件加速，首轮耗时 169.74 秒，平均 212.09 fps。输入 879,766,327 字节，在 384 MiB 上限下输出 396,803,593 字节（378.42 MiB，98.55%）。计时不含传输和电脑复核。

电脑完整解码，核对 36,000 帧的显示时刻和时长，28,125 个 AAC 包的内容、大小、时间戳和时长一致。片头以及 120、240、360、480 秒和片尾附近核对了母版显示信息及 MaxCLL/MaxFALL（1000/400）。这次覆盖了一条静态 HDR10 样片。其他设备、数小时长片、HDR10+ 和杜比视界不在本轮结论内。

[验收摘要](iphone-0.2.10-hdr-test.json) · [实测包构建](https://github.com/BCSDL/FrameShrink/actions/runs/49927289007) · [iOS 模拟器与浏览器](https://github.com/BCSDL/FrameShrink/actions/runs/49927289187)

## 0.2.9 真机验收

2026-12-16，iPhone18,2，iOS 27.0.1。同一段 180 秒、1080p60、H.264 Main 4.2、48 kHz 双声道 AAC 样片，输入 363,097,953 字节，目标严格小于 128 MiB。0.2.9 用 Wi-Fi 传片和测试，0.2.8 用 USB。计时包括手机端编码、重新封装和应用内校验，不包括传输和电脑端复核。

| 版本与场景 | 用时 | 平均帧率 | 成品 | 上限利用率 |
|---|---:|---:|---:|---:|
| 0.2.8 亮屏 | 39.54 秒 | 273.1 fps | 120.46 MiB | 94.11% |
| 0.2.8 锁屏 | 锁屏约 26.64 秒后中断 | — | — | — |
| 0.2.9 第一组亮屏 | 37.82 秒 | 285.6 fps | 126.58 MiB | 98.89% |
| 0.2.9 第一组锁屏 | 38.23 秒 | 282.5 fps | 126.59 MiB | 98.90% |
| 0.2.9 第二组亮屏 | 37.78 秒 | 285.9 fps | 126.58 MiB | 98.89% |
| 0.2.9 第二组锁屏 | 38.20 秒 | 282.7 fps | 126.58 MiB | 98.89% |

第二组在开始后约 1.15 秒确认锁屏，约 37.05 秒后成品写完。两次锁屏导出结束时应用均在后台，受保护数据不可用。第二组写出了完整的成品完成记录，随后测试程序的汇总事件未在回收前出现。四次实际导出会话均确认使用硬件编码，第一轮就达标。电脑端全片解码验证了每份成品的 10,800 帧和 8,439 个 AAC 包。分辨率、帧时间、像素格式、色彩标签以及音频包内容与时间戳一致。旧版输出音频曾变为 44.1 kHz。此结论仅适用于本次素材和设备，长片、HDR、其他设备和资源紧张状态仍需另测。

[0.2.9 两组原始测量与校验摘要](iphone-0.2.9-test.json) · [0.2.8 对照数据](iphone-0.2.8-test.json) · [真机包构建](https://github.com/BCSDL/FrameShrink/actions/runs/49919397639) · [模拟器和浏览器回归](https://github.com/BCSDL/FrameShrink/actions/runs/49920496418)

## 0.2.7 验证范围

[真机包构建](https://github.com/BCSDL/FrameShrink/actions/runs/49903313759)生成 ARM64、iPhoneOS、构建号 207 的未签名 IPA。[模拟器 9 项测试和网页测试](https://github.com/BCSDL/FrameShrink/actions/runs/49903313678)通过。Windows 从公开发布链接下载的 IPA 为 281140 字节，SHA-256 为 `0d80260b132177564887f1f4287e134fe1878e2d0ee63ac7b995bf33ccb4c690`。Sidelight 1.0.2 通过 Wi-Fi 在一台 iPhone 上完成安装，Auto Refresh 关闭。此轮未验证真机启动、视频导出、自动续签和 iPad 安装。
