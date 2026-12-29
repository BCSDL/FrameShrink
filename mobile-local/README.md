# 手机本地处理

## 监视文件夹

Android 系统版 0.2.7 可在主界面保存当前操作为自动预设。经系统面板授权后，应用在前台补扫新增 MP4，可限制新任务启动时段。麒麟 980 已实测自动处理、重启去重、指定目录及在源目录创建成品子目录。[Android 使用方法](android-native/README.md)

iOS 0.2.7 原生工程提供前台监视 MP4、MOV、M4V。可指定新任务的启动时段（支持跨午夜），将成品存到监视目录的子目录、应用文稿或另选的授权目录。手机网页、Android 增强编辑版及原生鸿蒙版目前使用手动选片。系统录屏相册和普通文档目录在鸿蒙上使用不同的授权机制，当前没有原生鸿蒙真机可核对其访问范围。[华为文件授权说明](https://developer.huawei.com/consumer/cn/doc/harmonyOS-faqs/faqs-local-file-manager-71/)

## Android 和手机浏览器

Android 10+ 还可安装单独的系统编码版 APK。0.2.11 支持用本机编解码器处理常规 H.264 或 HEVC 的 MP4、MKV，显示编解码能力，可强制选用系统软件编解码器。可以与离线 WebAssembly 版同时安装。具体输入条件及签名见 [Android 系统编码版](android-native/README.md)。

Android 完整短片编辑版首次打开时下载并校验约 31 MiB 的引擎，以后可离线处理。可通过系统文件选择器选原片、编辑并另存。另提供完全内置引擎的开发构建。[Android 构建和安装](android/README.md)

手机浏览器可直接[打开本地短片编辑器](https://bcsdl.github.io/FrameShrink/)。首次打开时，浏览器从上游下载引擎并核对 SHA-256，视频留在设备内。要在自己的设备上托管，准备 Node.js，然后在本目录执行以下命令，把生成的 `dist/mobile-local` 从 HTTPS 提供。在电脑上自测可以直接使用回环地址。

```sh
npm ci --ignore-scripts
npm run build
python -m http.server 8080 --bind 127.0.0.1 --directory ../dist/mobile-local
```

打开站点，等页顶出现“可离线使用”。引擎随站点缓存，文件留在当前设备。在 iPhone 或 iPad 的 Safari 分享菜单选择“添加到主屏幕”。实际导出受浏览器内存限制，切换应用或锁屏可能中断任务。[Apple 的安装说明](https://support.apple.com/en-az/guide/iphone/iphea86e5236/26/ios/26)

手机本地网页版使用 FFmpeg 在手机 CPU 上处理。文件上限 96 MiB，重编和时间轴处理面向 10 分钟内的短片。画面重编限 1080p 以内的 8 位逐行 SDR，默认保持 H.264。仅在指定大小模式下，可在高级设置允许将 HEVC 转为 H.264，换片或切换模式会重置此选项。已安装的旧版客户端不一定包含这些更新。[ffmpeg.wasm 性能与限制](https://ffmpegwasm.netlify.app/docs/faq/)

仅压缩视频时，音轨原样复制。视频、音频和字幕合计最多十二轨。浏览器实测可保留 MKV 中的六条浮点 PCM，或混合的 PCM、FLAC、AC-3、MP3、AAC 和 E-AC-3。程序逐包比较音频内容、时刻、时长和附带信息，封装或校验不通过会停止。复制成功不代表支持将此格式变速或重新编码。

| 操作 | 导出行为 |
| --- | --- |
| 指定大小 / 最高画质 | 大小上限按 1024 换算。保留原音频，首轮达标即可导出。最高画质用无损 H.264，并核对解码像素；原文件更小时直接保留。 |
| 仅变速 / 压缩并变速 | 可填写正小数或分数，例如 0.5、2、3/2。默认复制视频包、按播放时间轴缩放，AAC 默认保音高。合并压缩和限帧时会重编画面。高级设置可选随速变调和帧率上限。 |
| 旋转与镜像 | 按视频原有显示方向旋转，再做左右或上下镜像。无损像素方式可改变实际宽高，核对解码像素及各轨道的播放时间。MP4 / MOV / M4V 的方向标记方式只替换视频轨道的 36 字节显示矩阵，原码流、HDR、字幕、音轨和章节均可保留。 |
| 原码流拆分 | 支持大小、时长或两者先到为准，按可独立播放的关键帧切分并打包 ZIP。原包校验和上限检查通过后才能保存。 |

变速可处理最多四条 AAC 音轨、普通文本字幕（MP4 mov_text、MKV SubRip）及章节。对 HDR 的时间轴编辑、含卡拉 OK 或独立动画时间的字幕、未知附加轨道和精度不足的时间轴，程序会说明原因。手机受内存限制，无损变换成品最大 128 MiB。各导出方式的浏览器测试可运行 `python mobile-local/verify_browser.py`。

## 原生鸿蒙

0.2.16 在系统压缩页底部提供「查看最新正式版」。勾选「包括预发布版」可以查看全部发布记录。选择文件、处理视频或保存成品时无法打开更新入口。帧度只调用系统浏览器打开 GitHub，不会自动安装。直接覆盖时需沿用相同的应用标识与签名，不要先卸载。大小上限、CPU 选项、兼容导出和发布渠道会保留，视频文件需重新选择。

从系统压缩页的「打开本地编辑器」进入短片处理。页面、Worker 和编辑引擎随 HAP 一起打包，支持系统文件选择和分块另存。工程可编译为未签名 HAP。没有原生鸿蒙设备时，浏览器引擎验收和 HAP 编译都不能代替 ArkWeb 的真机导出验证。

`harmony/` 为 ArkTS Stage 工程，系统文件选择器负责授权媒体文件，系统 AVTranscoder 执行转码。默认只允许保留已达标原片。勾选“允许系统兼容导出”后，较大素材会以 MP4、H.264 和 AAC 导出，最多尝试三轮，检查实际体积、尺寸、轨道数和时长。兼容导出可能改变音频和元数据。

可在 DevEco Studio 打开工程，或在 Windows 安装 DevEco Studio 26、SDK 后运行 `python mobile-local/build_harmony.py`。构建脚本使用临时英文路径，适配 SDK 对工程路径的要求。输出 `dist/<版本>/HarmonyOS/FrameShrink-HarmonyOS-unsigned.hap` 和相邻的 SHA-256 文件。未签名的 Release HAP 需发行者自己的签名及对应设备配置才能安装。此构建通过了 ArkTS 编译和 HAP 打包检查，真机安装和媒体转码仍待验证。[HarmonyOS AVTranscoder](https://developer.huawei.com/consumer/en/doc/harmonyos-guides/using-avtranscoder-for-transcoding)

## iPhone 和 iPad 原生工程

`ios/` 是 iOS 16 及以上的 SwiftUI 工程。0.2.16 在「版本更新」里可查看正式版、选择预发布版并为无线升级暂停新任务。应用不会静默安装。覆盖升级需原签名团队和应用标识，旧版升级及队列暂停步骤见 [Sidelight 安装说明](../docs/IOS.md)。

在指定大小模式下，原片小于上限时直接复制，否则对支持的 MP4、M4V、MOV 和 MKV 使用 VideoToolbox 重编 H.264 或 HEVC 视频，默认保留各条音轨。可以查看本机编解码能力，手动选择强制 CPU 软解软编。兼容导出可能改变音频和元数据，需要手动开启。iOS 26 及以上设备显示「可锁屏」后可锁屏继续，文件夹监视仍需前台运行。[音频格式、锁屏条件与六轨 MKV 真机数据](../docs/IOS.md)

0.2.6 新增仅变速、压缩并变速和旋转镜像。仅变速保留原视频包并改写轨道时间，带 AAC 时使用系统处理音频，默认保持音高。旋转镜像直接更新 MP4、MOV、M4V 的显示矩阵。需要实际改变像素方向、限制帧率或拆分时，可从应用打开本地短片编辑器。

在有 Xcode、XcodeGen 和原生引擎构建依赖的 Mac 上，从仓库根目录运行 `python3 mobile-local/ios/package.py`，脚本会在临时目录中构建原生引擎和真机包。GitHub Actions 在 Mac 上运行封装检查和 iPhone 模拟器测试。在 Windows 上可[下载未签名的真机包](https://github.com/BCSDL/FrameShrink/releases/latest)，按[安装说明](../docs/IOS.md)在本机签名。也可以用 Safari 打开网页版。

## 手机控制电脑

手机上也可以选择电脑预先共享的媒体，调用电脑显卡和完整的压缩、拆分、校验功能，支持查看进度、暂停和下载结果。[连接和使用方法](../mobile/README.md)
