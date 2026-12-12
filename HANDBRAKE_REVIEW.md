# HandBrake 源码对照评审

评审日期：2026-09-30。查看了进度/同步、作业阶段、硬件通路、编码参数、封装元数据和 Windows 队列代码；这是针对本项目需求的核心模块评审，不声称逐行审查了整个仓库。

参考快照：`dc3832bf0efc8ed6d38536c23e33caae4ded8fed`。借鉴设计，不直接复制 GPL 源码。以下改进优先级是本项目的判断，不是 HandBrake 的官方建议。

| 优先级 | 对照发现 | 本项目行动与验收要求 |
|---|---|---|
| 本次已补 | [sync.c](https://github.com/HandBrake/HandBrake/blob/dc3832bf0efc8ed6d38536c23e33caae4ded8fed/libhb/sync.c#L3087) 区分帧计数、速度、预估时间，并经过热身才估时；[work.c](https://github.com/HandBrake/HandBrake/blob/dc3832bf0efc8ed6d38536c23e33caae4ded8fed/libhb/work.c#L61) 单独记录编码遍次 | 从 FFmpeg 真实进度取得帧数，显示当前轮/遍次和 fps；预计剩余只对应当前阶段，不把不确定的下一轮拟合当成已知工作量。需验证慢速/节流、并行合计和遍次重置。 |
| 本次已补 | [QueueService.cs](https://github.com/HandBrake/HandBrake/blob/dc3832bf0efc8ed6d38536c23e33caae4ded8fed/win/CS/HandBrakeWPF/Services/Queue/QueueService.cs#L360) 维护任务活动日志路径 | 原先只有成功后 JSON 报告，取消/失败后没有磁盘记录；现在任务开始就创建持久日志，记录阶段、实测体积、取消/失败/成功及路径。仍应补充扫描和启动前拒绝阶段的统一日志。 |
| 高 | [work.c](https://github.com/HandBrake/HandBrake/blob/dc3832bf0efc8ed6d38536c23e33caae4ded8fed/libhb/work.c#L1701) 与 [hwaccel.c](https://github.com/HandBrake/HandBrake/blob/dc3832bf0efc8ed6d38536c23e33caae4ded8fed/libhb/hwaccel.c#L155) 先验证过滤、旋转、色彩范围和编码器是否能使用完整硬件通路 | 当前主要加速编码，常用路径仍由 CPU 解码并上传帧。值得实现按素材检测的 NVDEC/QSV 解码→同设备编码，减少 CPU 与 GPU 间传输；保留 CPU 回退，逐帧验证 10 位、HDR、VFR、旋转及字幕/附件。不能为了快而改变默认媒体规格。 |
| 高 | [QueueService.cs](https://github.com/HandBrake/HandBrake/blob/dc3832bf0efc8ed6d38536c23e33caae4ded8fed/win/CS/HandBrakeWPF/Services/Queue/QueueService.cs#L159) 保存队列备份；其 ImportJson 路径将导入的运行中/暂停任务重置为等待 | 本项目还没有持久队列、暂停后恢复/崩溃恢复。建议保存源指纹、设置、任务阶段和产物归属；重启后不自动运行，先验证源未变、输出未被其他进程占用。恢复作业不等于任意编码器能从某一帧无缝续写。 |
| 高 | [QueueService.cs 的磁盘空间检查](https://github.com/HandBrake/HandBrake/blob/dc3832bf0efc8ed6d38536c23e33caae4ded8fed/win/CS/HandBrakeWPF/Services/Queue/QueueService.cs#L800) 在空间不足时暂停 | 本项目尚缺临时空间预算及运行中低空间处理。目标 16 GiB 的任务可能同时保留候选、当前尝试和最终复制，不能只预留 16 GiB。值得按流水线估算峰值并监测剩余空间；这次实际日志没有磁盘错误，不能把空间问题当成本次取消的原因。 |
| 高 | [encavcodec.c](https://github.com/HandBrake/HandBrake/blob/dc3832bf0efc8ed6d38536c23e33caae4ded8fed/libhb/encavcodec.c#L634) 按后端能力配置码率控制；硬件通路也有独立能力判断 | 当前启动探测是 8 位 NV12，10 位/4:4:4/HDR/无损在源预检才判断。建议保存设备+驱动+编码格式+像素格式+码控的能力矩阵，避免“能编码 8 位”等同于支持该源；每个高级参数只在确实可用时显示。 |
| 中 | HandBrake 将解码、同步、滤镜、编码、封装工作分阶段组织，参见 [work.c](https://github.com/HandBrake/HandBrake/blob/dc3832bf0efc8ed6d38536c23e33caae4ded8fed/libhb/work.c) | 本项目同视频并行重复解码，且平均帧数切分可能让 CPU 段拖慢全部 GPU。建议按设备实测速度分配工作、使用场景/封闭 GOP 边界；必须继续验证参数集、时间轴和元数据。不能假定异构设备拼接自然正确。 |
| 中 | [muxavformat.c](https://github.com/HandBrake/HandBrake/blob/dc3832bf0efc8ed6d38536c23e33caae4ded8fed/libhb/muxavformat.c#L524) 分别处理静态 HDR、动态 HDR、色彩和其他附加数据 | 当前 HEVC 静态 HDR10 已验证，动态 HDR、部分其他编码/附加元数据严格拒绝。建议逐格式扩展 HEVC/AV1、HDR10+/Dolby Vision 支持，并区分码流与封装位置；没验证的属性继续明确拒绝，不默认丢掉。 |

## 这次用户任务的实际日志结论

已从正在运行的 0.1.1 窗口读到：目标 17,179,869,184 字节（16 GiB），第一轮 17,360,495,158 字节，第二轮 16,815,371,314 字节（约 97.88%），随后第三轮编码，最后“任务已取消，原文件未改动”。

代码在未达到约 99.8% 的情况下，会尝试提高码率接近目标。它保存较好的候选临时文件，但直到全部拟合和校验结束才发布；取消会清理这些临时视频。这同时解释再次编码和目标目录没有成品。0.1.2 保持拟合次数、停止阈值及取消清理规则不变。

0.1.2 按当时要求没有修改拟合规则。2026-10-01 用户授权后，0.1.3 已改为默认首次低于目标就校验交付；逼近目标移入高级设置，可限制轮数、容差，并通过“交付已有候选”停止后续拟合。取消保持原清理语义。

## 0.1.3 落地进展

- 已实现暂停／继续、运行中调整执行时间预算、25%／全速快捷切换；进程继续时不从头编码，暂停时间不计入 ETA。
- 未完成队列和设置持久备份，重启后手动恢复、重新分析源文件；已完成任务不进入恢复队列。进程中断后重新编码，尚未实现跨进程逐帧续写或崩溃后恢复临时候选。
- 每轮开始及成品复制前检查剩余磁盘空间，预算包括临时视频、并行分段和最终复制。有旧候选且不足以继续拟合时直接校验旧候选。尚未实现运行途中自动因低空间暂停。
- 修正 01 缩放布局、表格与说明重叠，队列改为全窗口宽度；长文件名省略显示并可悬停查看完整路径。
- 上表的完整硬件解码通路、能力矩阵、按设备速度分段与动态 HDR 扩展仍需独立实现和媒体验证；没有把这些建议宣称为已经支持。

## 0.1.4 硬件优先改进（2026-10-02）

- 对照同一 HandBrake 快照的 `hwaccel.c`，按源编码及滤镜判断完整硬件通路；新增 NVDEC→NVENC、QSV→QSV，硬解失败先保留硬编。NVDEC 解码提交线程设为 1，避免 FFmpeg 自动按 CPU 核数创建过多解码表面；这不限制硬件解码器的实际并行能力。
- 单视频和多文件并行默认排除 CPU 编码，CPU 可明确勾选；核显属于 GPU。分段按 128 帧真实源样本的速度估计分配，利用扫描中记录的关键帧跳过前面大段视频，保持时间轴校验。
- 根据 [NVIDIA 编程指南](https://docs.nvidia.com/video-technologies/video-codec-sdk/13.1/nvenc-video-encoder-api-prog-guide/index.html) 补充 HEVC／AV1 的多 NVENC 引擎分帧控制。有损默认优先吞吐量，预检不支持恢复自动；最高画质的真无损不启用此项。P7 仍保留，但分帧可能降低同码率压缩效率，界面和文档明确提示。
- 实际源短片发现封装与 HEVC 码流的 HDR 主色坐标不一致；分别保留两个作用域，并保留各自的内容亮度值。硬件重编码后补写码流 SEI，重建 Matroska Cues／SeekHead／CRC，恢复封装 HDR 数值；同时通过 HEVC/H.264 码流过滤器保留色度位置标记。参考 [Matroska 规范](https://github.com/ietf-wg-cellar/matroska-specification/blob/master/ebml_matroska.xml)，不默默归一化源数据。
- 保持本项目已有的严格字节上限、首次低于目标即交付、轨道复制哈希、逐帧时间轴和无损像素验证，不照搬其他工具的默认规格转换。
- 仍待改进：GPU 精确时间轴扫描、AMD 完整通路、动态 HDR、驱动能力矩阵持久缓存。全速表示不节流并优先使用可用视频引擎，不能保证所有设备或 3D 核心恒定 100%。

## 0.1.6 长视频并行改进（2026-10-03）

再次查看上述 HandBrake 快照的 `work.c` 与 `hwaccel.c`。借鉴有界任务队列、独立工作阶段和完整硬件通路的检查方式；下述跨设备分段调度是本项目实现，不声称 HandBrake 使用同样方式。

- 原来在单视频并行前用 FFprobe `-show_frames` CPU 解码整片；现在初次精确包统计同时建立 PTS／关键帧索引，直接复用。时间戳最多缓存 200 万个（约 16 MB 数值），关键帧最多 20 万项；索引不可用时明确单设备回退。
- 用约 60 秒关键帧分段队列代替每台设备一块固定大段。设备从两端领取，完成后继续领取；暂停／取消沿用任务控制，不预先复制几百 GB 原片。进度按实际帧数加权，记录每段设备、实测速度、码率与实际命令。
- 分段保留 PTS；合并清单明确写入每段 inpoint，不能依赖某些 Matroska 分段缺失的 start_time。H.264／HEVC 异构接缝禁用 B 帧重排；独立参数集、HDR10 和帧时间轴继续校验。此项会影响同码率压缩效率。
- 未开始段的码率可参考已完成段实测体积向下调整，减少超限整片重试；最终上限检查及首次低于目标即交付保持。
- 省时校验复用源 PTS 缓存，并以 FFmpeg framehash stream copy 只对保留流计算逐包 SHA-256，避免给重新编码的几百 GB 主视频计算无用哈希。完整校验不削减。
- 同盘硬链接／Windows 无覆盖重命名交付优先，避免再复制完整成品。日志从任务开始记录全部设置、预检／编码／合并命令和 NVENC 实际策略；保留失败／取消证据。
- 不保证恢复某个固定 fps 或超过 HandBrake。需固定素材、编码预设、码控、位深和驱动对照；GPU 3D 利用率不是视频引擎利用率。AMD 通路、动态 HDR、能力缓存和跨进程断点续写仍未实施。
