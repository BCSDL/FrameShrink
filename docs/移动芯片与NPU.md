# 移动视频编码与 NPU

## 麒麟 980 真机结果

华为 Mate 20 Pro（LYA-AL10）报告 `ro.board.platform=kirin980`、Android API 29，系统构建号为 `10.1.0.163(C00E160R1P8)`。我们在手机上用卷积计算一张 16×16 合成亮度图的水平边缘，共得到 14×14 个结果。这个实验读写内存中的缩略图，导出视频的帧、色彩和音频都不参与计算。

| 检查 | 观察结果 |
| --- | --- |
| NNAPI 枚举 | 厂商驱动 `ipuadaptor` 报告设备类型 `UNKNOWN`、特性级别 28。另一个设备 `nnapi-reference` 报告类型 `CPU` |
| 系统服务 | NN HAL 注册了 `android.hardware.neuralnetworks@1.1::IDevice/ipuadaptor` |
| 严格 FP32 | 该驱动在图编译前报告不支持这组卷积参数 |
| 允许 FP16 | 同一组输入、权重和步长下，厂商驱动接受整张图。限定唯一设备执行，196 个输出与参考算法逐项相符 |
| 普通应用权限 | 将同一段 C 代码置于独立的无权限 APK，应用进程 UID 10238，返回 `probe_status=0`。临时 APK 已卸载 |

调用 `ANeuralNetworksCompilation_createForDevices` 时只传入 `ipuadaptor`，Android 10 会关闭 NNAPI 框架的 CPU 回退。这证明普通应用能把这个运算交给华为驱动。驱动没有报告更细的硬件类型，本次没有采集芯片内部执行单元的计数器。整片编码速度、能耗和首次命中大小上限的概率仍需独立测量。[Android NNAPI 的指定设备与回退语义](https://developer.android.com/ndk/guides/neuralnetworks)

### 复测方法

在已安装 Android NDK 的 Windows 环境下，从项目根目录执行以下 PowerShell 命令。`ANDROID_NDK_HOME` 指向解压的 NDK，ADB 选择一台真机。第二次在其他手机上复测时，先运行探针查看驱动名称，再将最后的 `ipuadaptor` 改成该机列出的厂商驱动。探针拒绝指定系统参考驱动以及标记为 CPU 或 GPU 的设备。退出码 0 表示厂商驱动接受卷积、同步执行完成且全部数值通过校对。[探针源码](../mobile-local/android-native/probes/nnapi_edges.c)

```powershell
$cc = Join-Path $env:ANDROID_NDK_HOME 'toolchains\llvm\prebuilt\windows-x86_64\bin\aarch64-linux-android29-clang.cmd'
$binary = Join-Path $env:TEMP 'frameshrink-nnapi-edges'
$remote = "/data/local/tmp/frameshrink-nnapi-$([guid]::NewGuid().ToString('N'))"
& $cc -O2 -Wall -Wextra -Werror -std=c11 mobile-local/android-native/probes/nnapi_edges.c -lneuralnetworks -lm -o $binary
if ($LASTEXITCODE) { throw '编译失败' }
adb push $binary $remote
if ($LASTEXITCODE) { throw '传输失败' }
try {
    adb shell chmod 700 $remote
    adb shell $remote
    adb shell $remote ipuadaptor --strict-fp32
    adb shell $remote ipuadaptor
    if ($LASTEXITCODE) { throw '指定驱动未通过探针' }
} finally { adb shell rm -f $remote }
```

## 哪个模块处理哪一步

Android 上由 `MediaCodec` 调用视频解码器和编码器。按素材 MIME、profile、尺寸和输入格式查询候选实例，再记录实际启动的组件、API 29 起的 `isHardwareAccelerated()` 标志和最终封装结果。`Surface` 可减少应用将每帧读回 CPU 的开销。章节、附件和音轨属于解封装、复制或封装环节。[Android MediaCodec](https://developer.android.com/reference/android/media/MediaCodec) · [编解码器能力查询](https://developer.android.com/reference/android/media/MediaCodecInfo)

下面列出的 NPU 接口执行推理图。帧度可让视频编码器照常工作，另行从少量抽样帧计算复杂度。是否有收益取决于驱动覆盖的算子、数据搬运和持续运行功耗。Android 15 起 NNAPI 已弃用。新机型应核对 LiteRT 对具体 SoC 和运行库的支持，旧机可保留已在真机测试的 NNAPI 路径。[Android NNAPI 迁移指南](https://developer.android.com/ndk/guides/neuralnetworks/migration-guide) · [LiteRT NPU 支持与部署](https://ai.google.dev/edge/litert/next/npu)

| 芯片或系统 | 普通应用可考察的推理接口及限制 |
| --- | --- |
| 高通 Snapdragon | 通过 LiteRT 的 Qualcomm 后端或 QAIRT/QNN 的 HTP 后端提交推理图，按 SoC、Hexagon 架构、运行库和模型算子验证。记录执行分区以及启用的回退后端。[Qualcomm HTP](https://docs.qualcomm.com/bundle/publicresource/topics/80-63442-10/htp_backend.html) · [LiteRT 与 Qualcomm](https://developers.google.com/edge/litert/next/qualcomm) |
| 联发科 Dimensity | 已列入支持清单的机型可用 LiteRT NeuroPilot。联发科自有指南还列出 Neuron delegate。该指南将直接加载 `.dla` 的 Neuron Runtime API 限于 vendor 分区，普通 APK 要选公开的应用级入口。[LiteRT 与 NeuroPilot](https://developers.google.com/edge/litert/next/mediatek) · [联发科应用部署权限表](https://developer.mediatek.com/ai/6423c916c612745b3a4baa2d.html) |
| 三星 Exynos | LiteRT 的 Exynos AI LiteCore 文档列出 Exynos 2500 和 2600，支持预编译和端侧编译。发布页给出 Samsung dispatch 源码；实际接入时需核对版本、目标 SoC、可分发的库和编译器。[Exynos AI LiteCore](https://developers.google.cn/edge/litert/next/samsung) · [LiteRT 发布与运行库](https://developers.google.cn/edge/litert/next/npu) |
| Google Pixel / Tensor | Google Tensor SDK Beta 向兼容的 TPU 提交已预编译模型，当前列出 G5、G6。按 SDK 的申请条件和版本检查运行时；其他代际需要各自的执行证据。[Google Tensor SDK](https://developers.google.com/edge/litert/next/tensor-sdk) · [LiteRT Tensor 编译方式](https://ai.google.dev/edge/litert/next/npu) |
| 华为麒麟，Android 应用 | LYA-AL10 的可用入口与限制见上方真机记录。另一条路线是 HiAI Foundation，官方模型集成表列有 Kirin 980 与 HiAI DDK V200。DDK、模型版本和设备系统要逐项匹配，本次执行走 NNAPI。[华为 HiAI 模型兼容表](https://developer.huawei.com/consumer/en/doc/Tools-Guides/model-integration-0000001054933838/) |
| 原生 HarmonyOS | 视频使用 AVCodec Kit，能按 `HARDWARE` 类别查询编码器并用 Surface 供帧。模型可从 MindSpore Lite 或 Neural Network Runtime Kit 接入，部分麒麟设备由 CANN Kit 提供后端。需要用对应系统和 SDK 构建原生应用，在该系统上重新验证。[硬件视频编码](https://developer.huawei.com/consumer/en/doc/HarmonyOS-Guides/synchronous-video-encoding/) · [MindSpore Lite](https://developer.huawei.com/consumer/en/doc/HarmonyOS-Guides/mindspore-lite-guidelines/) · [Neural Network Runtime Kit](https://developer.huawei.com/consumer/en/doc/HarmonyOS-Guides/neural-network-runtime-kit-introduction/) |
| 苹果 A/M 系列 | iOS/macOS 视频使用 VideoToolbox，可读取会话的实际硬编属性。Core ML 的 `cpuAndNeuralEngine` 允许 CPU 与 ANE，共同或分别执行算子。开发阶段可用目标真机的 Xcode Core ML 性能报告核对算子和计算单元。[VideoToolbox 硬编状态](https://developer.apple.com/documentation/videotoolbox/kvtcompressionpropertykey_usinghardwareacceleratedvideoencoder) · [Core ML 计算单元](https://developer.apple.com/documentation/coreml/mlcomputeunits/cpuandneuralengine) · [真机性能报告](https://developer.apple.com/documentation/coreml/analyzing-a-core-ml-model-s-performance-in-xcode) |
| 紫光展锐 UNISOC | 厂商公开介绍了端侧 AI 平台和自研 AI SDK。该资料未提供可供普通 APK 复现的 SDK 接入和机型兼容表。应从具体机型的系统接口枚举与指定后端实测开始。[展锐端侧 AI 平台](https://www.unisoc.com/cn/news/2025-06-20) |

## 帧度可尝试的功能

1. **帮助长片首次命中大小上限。** 从现有试编码样本旁路提取小尺寸亮度图，以纹理、运动和场景变化选择更具代表性的样本，或调整各段的视频码率预算。先把 NPU 与现有选样法、同算法 CPU 实现做对照。记录首次成品大小、超限重试次数、总用时和能耗。用户指定的最终字节上限仍由封装后实测保证。
2. **控制取样成本。** 尽量复用已有解码帧和采样时机。仅在编解码、图像和推理三方支持相同缓冲区格式、用途与同步机制时共享硬件缓冲区。否则只传少量已缩小的亮度图，并把缩放、拷贝和首次编译计入总时间。对照启用和停用旁路时的持续编码帧率及温度，避免取样抢占视频吞吐。[Android Surface](https://developer.android.com/reference/android/media/MediaCodec) · [LiteRT 硬件缓冲区](https://ai.google.dev/edge/litert/next/npu)
3. **保持默认交付属性。** 分析结果只能影响选样和码率预算。超分、补帧、降噪、HDR 映射等会改变画面，进入独立的高级功能才有意义。0.2.3 的系统编码版已把代表窗口选择接入实际导出，可在已验证的麒麟 980 机型手动开启，详见[同片开关与 CPU 对照](麒麟980-NPU实测.md)。
