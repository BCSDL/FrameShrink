# 手机本地处理

## Android 和手机浏览器

Android 10+ 还可安装单独的系统编码版 APK，使用 Media3 调用本机 MediaCodec。它适用于需要手机硬件加速的常规 H.264 短片，显示实际编码器名称及硬件标记，可与下面的离线 WebAssembly 版同时安装。具体输入条件及两种签名包见 [Android 系统编码版](android-native/README.md)。

Android 安装包包含本机处理引擎，可通过系统文件选择器选原片、压缩并另存。调试签名 APK 用于本地试用，正式发布需要发行方签名。[Android 构建和安装](android/README.md)

网页版本使用同一套单线程 WebAssembly 引擎。准备 Node.js，然后在本目录执行以下命令，再把生成的 `dist/mobile-local` 作为静态站点从 HTTPS 提供。在电脑上自测可以直接使用回环地址。

```sh
npm ci --ignore-scripts
npm run build
python -m http.server 8080 --bind 127.0.0.1 --directory ../dist/mobile-local
```

打开站点，等页顶出现“可离线使用”。引擎随站点缓存，文件留在当前设备。在 iPhone 或 iPad 的 Safari 分享菜单选择“添加到主屏幕”。实际导出受浏览器内存限制，切换应用或锁屏可能中断任务。[Apple 的安装说明](https://support.apple.com/en-az/guide/iphone/iphea86e5236/26/ios/26)

手机本地网页版适用于 96 MiB、10 分钟以内、最多 1080p 的 H.264 8 位 SDR，支持一个视频轨和最多四个 AAC 音轨，封装为普通 MP4 或 MKV。给出 MiB 上限后，先保留原音轨体积，给视频分配码率，首次达标即验收。成品通过字节上限、规格、轨道标记、时间戳、音频哈希和完整解码检查后出现保存按钮。目标已高于原片时能逐字节保留原文件。WebAssembly 使用 CPU，大文件、多显卡、拆分和桌面级 HDR 校验使用桌面版。[ffmpeg.wasm 性能与限制](https://ffmpegwasm.netlify.app/docs/faq/)

## 原生鸿蒙

`harmony/` 为 ArkTS Stage 工程，系统文件选择器负责授权媒体文件，系统 AVTranscoder 执行转码。默认只允许保留已达标原片。勾选“允许系统兼容导出”后，较大素材会以 MP4、H.264 和 AAC 导出，最多尝试三轮，检查实际体积、尺寸、轨道数和时长。兼容导出可能改变音频和元数据。

可在 DevEco Studio 打开工程，或在 Windows 安装 DevEco Studio 26、SDK 后运行 `python mobile-local/build_harmony.py`。构建脚本使用临时英文路径，适配 SDK 对工程路径的要求。输出 `dist/mobile/FrameShrink-HarmonyOS-unsigned.hap`，需发行者自己的签名及对应设备配置才能安装。此构建通过了 ArkTS 编译和 HAP 打包检查，真机安装和媒体转码仍待验证。[HarmonyOS AVTranscoder](https://developer.huawei.com/consumer/en/doc/harmonyos-guides/using-avtranscoder-for-transcoding)

## iPhone 和 iPad 原生工程

`ios/` 为 iOS 16+ SwiftUI 工程，使用系统文件选择器和 AVFoundation。已达标时复制原片；用户明确开启兼容导出后用系统最高画质预设、硬字节上限，成功后再测成品大小、尺寸、时长和轨道数。iOS 系统选择实际编码路径。[AVFoundation 文件上限](https://developer.apple.com/documentation/avfoundation/avassetexportsession/filelengthlimit)

在有 Xcode 的 Mac 上安装 XcodeGen 后，在 `ios` 目录运行 `xcodegen generate` 并打开 `FrameShrink.xcodeproj`。发布到设备需选择自己的开发者团队；仓库的 mobile 工作流也可在 macOS 运行模拟器构建。本机缺少 Xcode 及 Apple 设备，原生工程未在这里构建或实测，尚无 IPA。

## 手机控制电脑

手机上也可以选择电脑预先共享的媒体，调用电脑显卡和完整的压缩、拆分、校验功能，支持查看进度、暂停和下载结果。[连接和使用方法](../mobile/README.md)
