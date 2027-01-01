# 桌面音频变速、画面缩放与媒体检查

## 保持原音高

选择「仅变速」或勾选压缩时变速，在「高级设置 → 变速 → 保音高引擎」选择 Rubber Band。默认仍使用 atempo。选择 Rubber Band 会对每条音轨分别处理，保留原采样率并按目标时长对齐。实际速度为 1 时原样复制音轨。勾选「允许音高随倍速变化」会停用保音高引擎。

Rubber Band 需要 FFmpeg 的 [rubberband 滤镜](https://ffmpeg.org/ffmpeg-filters.html#rubberband)，耗时和音质取决于素材。若当前 FFmpeg 缺少所选滤镜，任务停止并提示。

## 缩放 SDR 视频

压缩任务中，在「高级设置 → 视频规格」指定宽或高，再选择 libplacebo。两项都跟随源时不启用缩放。默认缩放方式仍为 Lanczos。

可选的 [libplacebo 滤镜](https://ffmpeg.org/ffmpeg-filters.html#libplacebo)使用 Vulkan 和 EWA Lanczos。帧度目前仅对已标明色彩原色、传递函数、矩阵与范围的部分 SDR 素材开放，要求保留 4:2:0 的 8 位或 10 位像素格式。HDR、强制 CPU 模式及修改像素格式时请使用默认缩放方式。滤镜使用的 Vulkan 设备由驱动选择，可能不同于编码设备。该选项会改变画面像素，缩放时需要重编码。

## 合并前交叉检查

打开「工具 → 同规格无损合并」，按顺序添加至少两段视频，勾选「用 MediaInfo 追加核对各段轨道」。点击「对照规格」或「开始合并」。

- 需要 [MediaInfo CLI](https://mediaarea.net/MediaInfo/Download) 的 `mediainfo` 命令。每段都对照 FFprobe 的音视频轨道数、分辨率、采样率、声道数及可读取的 PCM 位深。
- 另以第一段为基准，核对 MediaInfo 提供的封装及各视频、音频、文本轨的技术字段，包括编码档次、色彩、HDR、音频布局等。实际码率、时长、录制时间及每段独有的标识不参与此项比较。此检查不替代帧度原有的完整校验。
- 选择后若工具不可用、轨道无法确认或规格有冲突，整组停止。查看报告定位差异。

## 单独读取动态 HDR

在合并窗口选中一段视频，点「分析所选片段的 HDR…」，只需添加一个文件。支持 MKV、MOV、MP4、M4V 的 HEVC 主视频轨。此操作不执行合并或重编码。

- HDR10+ 调用 [hdr10plus_tool](https://github.com/quietvoid/hdr10plus_tool) 提取元数据，显示档次、帧记录数及场景数。
- Dolby Vision 调用 [dovi_tool](https://github.com/quietvoid/dovi_tool) 读取 RPU，显示其档次和实测摘要。

FFmpeg 把视频码流送入工具，临时目录只保存提取结果和诊断信息。长片请为元数据留出空间。支持暂停和取消，结束后清理。显示的 SHA-256 对应本次提取出的元数据文件，可能受工具版本影响。成功读取摘要不代表转码时能完整保留这些数据，原有的兼容性限制仍然生效。

在 Windows 上测试过 MediaInfo CLI 26.12、hdr10plus_tool 1.7.2 和 dovi_tool 2.3.5。其他版本如更改输出结构，可能无法读取摘要。
