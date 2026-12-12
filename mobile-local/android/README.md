# Android 离线安装包

公开编辑版 0.2.6 首次打开时可点「下载并打开」，安装约 31 MiB 的固定版本引擎。应用校验组件的 SHA-256 后将其保存在专用目录，此后不需要网络。下载只请求这两个引擎文件。可从系统文件选择器导入和保存成品，拆分结果会保存为 ZIP。实体旋转、变速、画质和格式范围见[各个操作](../README.md)。此包可与支持海思硬编的系统编码版同时安装。

构建此版本使用 `python mobile-local/android/package.py --download-engine`。生成的 `android-editor-local.apk` 采用 release 配置并用本机调试密钥签名。省略该选项生成包含引擎的本机开发版。

以下说明适用于完全内置引擎的版本。在系统文件选择器中选视频，处理后点“保存成品”选择位置。该 APK 包含与手机网页版相同的页面和单线程 FFmpeg WebAssembly 引擎。处理和校验都在设备内完成。应用只读取用户选择的文档、写入用户选定的目标，权限清单无需网络权限。手机 WebView 负责运行页面、Worker 和 WebAssembly，需要能运行当前网页语法的系统 WebView。安装包最低 Android 版本为 8.0，实际宿主验证见顶层验证记录。

## 构建

项目用 JDK 17 或 21、Gradle 9.1、Android SDK Platform 36、Build Tools 36、Node/npm 和 Python 3.11+。在项目根目录执行以下命令。SDK 使用 `ANDROID_HOME` 或 Android Studio 项目设置。

```sh
python mobile-local/android/package.py
```

Gradle 未加入 PATH 时，加上 `--gradle /path/to/gradle`。脚本根据 npm 锁文件重建本地页面，编译 APK，将安装包和 SHA-256 写入 `dist/<版本>/Android/`。默认得到本机调试密钥签名的可安装 APK。不同密钥之间无法覆盖更新。

计划对外发行时，构建 `python mobile-local/android/package.py --release`，再由发布者用自己的长期 Android 签名密钥签署输出的 unsigned APK 并核验签名。保管好密钥，后续更新需要相同签名身份。[Android 应用签名](https://developer.android.com/studio/publish/app-signing)

## 本次验证

在 Android 36 的 x86_64 模拟器与 WebView 133 中，使用系统文件面板打开了一段 6 秒 H.264／AAC 视频。输入为 780,313 字节，0.3 MiB 的上限向下取整为 314,572 字节。设备内压缩和校验后，系统保存面板写出了 282,052 字节的 MP4。从模拟器下载成品后又独立检查了 144 帧视频、全片解码和音轨 SHA-256，音轨与原片匹配。手机芯片上的速度和内存仍需真机测量。
