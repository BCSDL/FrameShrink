# Android 系统编码版

这是可与 Android 离线严格短片版并存的小型 APK。选择原视频，输入目标 MiB，点“开始兼容导出”。应用用 Android Media3 Transformer 调用手机系统编解码器，运行时优先选择设备提供的硬件编码器。完成页显示系统实际使用的编码器名称及其硬件或软件标记。已低于上限的原片直接复制。[Media3 Transformer](https://developer.android.com/media/media3/transformer)

转码面向常规 H.264 SDR MP4，允许一条 AAC 原音轨。应用测量封装后的实际字节数，上限按 MiB 换算并向下取整。低于上限的第一份合格成品即可保存。超限会减码率，最多三轮；设备码率下限无法满足目标时结束并说明原因。导出后核对视频尺寸、旋转所对应的画面方向、时长、视频样本数、音频参数以及原 AAC 包边界和 SHA-256。这个兼容模式允许系统重写 H.264 配置、容器标签、色彩标记和时间戳，需要逐轨严格保留的素材可用桌面版。

手机使用系统文件面板读写；运行期间请保持应用开启。点击“选择保存位置”可以将已通过校验的临时成品写入下载目录或其他支持写入的文档提供方。系统编码版面向 Android 10 及以上。

## 安装与构建

本地安装选择 `dist/<版本>/Android/FrameShrink-<版本>-android-system-local.apk`。文件名中的 `local` 表示优化过的 APK 使用本机调试密钥签名。公开发行由发布者为 `android-system-unsigned.apk` 签署长期密钥。

准备 Python 3.11+、JDK 17 或 21、Gradle 9.1 和 Android SDK Platform 36，在项目根目录执行以下命令。Gradle 已配置固定的 Media3 版本，首次构建需要联网解析依赖。

```sh
python mobile-local/android-native/package.py
```

可以用 `--gradle /path/to/gradle` 指定构建程序。脚本将两个 APK 和各自的 SHA-256 写入上述目录。

## 实测

Android 36 x86_64 模拟器实际选用系统标记为软件的 `c2.android.avc.encoder`。6 秒样片从 780,313 字节压到 597,860 字节，小于 0.68 MiB 的 713,031 字节上限。应用计时 8.9 秒，包含选片后的检查、实际编码和输出校验。系统保存面板写出的 MP4 经独立 FFmpeg 解码，144 个视频帧完整，AAC 包内容与原片一致。在相同素材上把上限设为 0.3 MiB，系统编码器三轮后仍超限，程序拒绝交付；浏览器离线版在该上限下成功。真机硬件编码的速度和压缩率取决于机型与编码器。
