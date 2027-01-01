# Android 真机码率对照

## 0.2.18 合并及组合

在连接一台空闲的 64 位 Android 测试设备后执行 `python -B mobile-local/android-native/benchmark/verify_merge.py`。与 `verify_mkv.py` 使用相同的工具链、随机独立测试包名、私有文件提供商和自动清理流程。三段 H.264/AAC 片段按 1、3、2 顺序合并，覆盖原码流、压缩、倍速、慢放、旋转镜像、压缩并变速和拆分。验证程序不启动系统文件选择器。

实验驱动在手机上操作 FrameShrink 的源片选择、目标大小、规划开关、开始和保存。视频由同一个已安装的系统编码版 APK 导出。驱动和应用必须使用相同签名。实验驱动只用于本地复测。

0.2.6 也可将 `modes` 设为 `rotate,fast,slow,pitch,combined`，依次导出「顺时针 90° 后左右镜像」「2 倍保音高」「0.5 倍保音高」「2 倍变调」和「2 倍加大小压缩」。使用新的会话目录和同一份带音轨的 `source.mp4`。导出的 `out-1.mp4` 至 `out-5.mp4` 可用 ffprobe 比较时间戳、视频包 SHA-256 与帧数，用解码后的 PCM 核对音高。另一次会话可输入带普通内嵌字幕和章节的素材，以 `fast,slow` 验证两种倍速下的时间轴。

## 0.2.16 覆盖升级与续作

在完整 Git 工作树中执行 `python -B mobile-local/android-native/benchmark/verify_mkv.py --upgrade`。使用下文相同工具链和一台已授权的 ARM64 Android 10+ 设备。测试仅在临时随机包名中运行，不访问已安装帧度的数据，结束后自动卸载两份测试应用。临时工程用 `841f4fc` 的 Java 源码、清单及版本号构建旧界面，使用当前原生引擎和相同测试签名。首段后取消，执行 `adb install -r` 升级，检查监视预设、续作选项、继续分段、更新入口、待保存失败恢复、逐包时间戳和音频摘要。测试只解析系统安装器，不启动安装器或更改安装权限。

标准双 ABI 构建完成后可执行 `python -B mobile-local/android-native/benchmark/host/verify_signing.py`，在临时目录生成一天有效的测试密钥，验证正式签名工具与错误证书拦截。此测试不会上传任何文件，也不会把临时签名包发布到安装目录。

## 0.2.14 长视频与拆分验收

连接一部已配对的 ARM64 手机，准备 HEVC Main 10、BT.2020 PQ、HDR10 静态元数据、六条浮点 PCM 的 MKV。手机须有足够的空闲存储。示例命令适用于超过 2250 MiB 的输入。

```sh
python -B mobile-local/android-native/benchmark/verify_long.py --sample input.mkv --mib 2250 --split-mib 512 --split-seconds 54
```

启动后按提示手动锁屏。看到电脑提示后解锁，确认继续拆分原片。脚本用临时包名，关闭测试端的唤醒锁，每秒采集屏幕、锁定状态与帧进度。它将独立解码每段，逐轨核对原包和时间戳。中途解锁、超限、重试或校验失败均不能通过本次连续锁屏验收。拆分测试覆盖应用生成与回读校验，文件提供商的保存对话框需要另行检查。

## 三种条件

| 模式 | 规划方法 |
| --- | --- |
| `off` | 使用原有音频与封装预算，直接开始完整视频编码 |
| `on` | 用麒麟驱动计算抽样帧的边缘，选择一个有代表性的时间窗，试编后校准首轮码率 |
| `cpu` | 在 CPU 上计算相同的边缘，使用相同的选窗、试编和码率规则 |

固定源文件、字节上限、手机、APK、编码器、屏幕和供电状态。用对称顺序 `off,on,cpu,cpu,on,off` 重复测试，中间休整相同的时间。以应用的 `round_result attempt=1` 判断首次**完整编码**是否小于上限，以 `verified.total_ms` 统计从任务启动到完成校验的用时。保存成品到用户选定目录的复制时间另计。在日志中核对每次选用的后端、试编窗口和实际编码器。

## 复测入口

1. 使用 `../package.py` 构建并安装系统编码版 `local` APK。使用 `python build_probe.py <临时构建目录>` 构建同签名的测试驱动并安装。Android SDK、ADB 和 JDK 需要已配置。
2. 在驱动的外部文件目录下新建一个实验专用子目录，将源片放为 `source.mp4`。使用唯一的会话名，将测试输出与个人文件分开。
3. 运行以下仪器测试命令。示例中的会话名为 `ab01`，目标为 55 MiB。需要息屏测试时，核对每轮屏幕和锁屏状态。

```text
adb shell am instrument -w -e session ab01 -e cap 55 -e modes off,on,cpu,cpu,on,off -e rest 25 org.frameshrink.systemcodec.bench/.ExportBench
```

4. `collect.py --help` 给出采集命令。驱动记录电池原始量、温度和单调时钟。电脑默认保存编码日志、指标和校验结果，每轮校验后清理下载的临时视频。手机实验目录里的源片和成品仍可用于复核。采集时加 `--keep-media` 可在电脑保留成品。对相同帧数和像素格式的恒定帧率 AVC 样片，可以用 `python compare_quality.py source.mp4 out-1.mp4 out-2.mp4` 比较每帧 SSIM。

USB 给手机供电时，电池电流可能是零。Android 的电池状态模拟适合测试应用如何响应拔线或低电量；能耗实验需要独立的供电测量，或经过验证的放电计量。报告中以空值表示缺少能耗测量。
