# 本机验收记录

## 0.2.1 Windows 长片控率与 4090 实测（2026-12-11）

- 完整桌面/移动控制端回归运行 `python -m pytest -q -rs tests` 得到 159 项通过、4 个子测通过、7 项因缺少第二张可用 GPU 或 Intel QSV 而跳过。
- Windows 独立 EXE 和 Setup ZIP 安装后的桌面入口均通过无损视频、原音轨包校验、原码流拆分与交付。独立 EXE 还处理了 3 小时 30 分钟、双 PCM 音轨的可控样本。320 MiB 上限，首轮交付 318,122,568 字节，50,400 个视频包及六个解码窗口通过。安装 wheel 内的 19 个 Python 模块逐字节匹配工作区源码。
- 速度对照使用真实 305 秒 BT.2020/PQ 录屏。HandBrake 两次、回放 FFmpeg 命令、进一步对齐 GOP 和初始 QP、帧度完整任务及独立成品检查均运行在本机。详细参数、首轮大小和分阶段耗时见[长片实测](docs/0.2.1-长片实测.md)。
- 最终版对完整 826 秒录屏及同一片另取的 675 秒片段分别设 256 / 512 MiB 上限，首轮成品为 260,874,039 / 516,590,497 字节。独立逐包比较，两份成品视频呈现时间戳偏差为零，AAC 音轨的包内容、PTS 与时长逐一一致。根目录双击启动脚本也已实跑无损任务，成品和固定日志均通过检查。

## 0.2.0 跨平台候选版（2026-12-11）

Windows 整套回归运行 15 分 22 秒，126 项通过、4 个子测试通过、7 项依硬件条件跳过。跳过项为 4 个显式 QSV 和 3 个双 GPU 场景。GPU＋CPU 单视频并行、单 RTX 4090 的实际压缩和合并后的解码仍有覆盖。短片解码窗口的最后一次变更另行复测，新增边界用例与已安装成品的真实 7.999 秒样片均通过。

- **Windows**。中文启动器、独立 EXE 和 PowerShell 5.1 安装后的桌面入口分别验收。合成素材无损压缩、四段原码流拆分、严格上限与报告通过。安装后的 8 秒样片走省时校验，记录一个从 0 到 7.999 秒的解码窗口。最终安装包和独立程序的 18 个桌面模块与源码一致。实测 Windows 当前仅暴露 RTX 4090 Laptop 视频硬件，无法在本次验证 Intel QSV 或双 GPU。
- **Linux**。Debian 13 干净容器实际安装 .deb，图形入口在离屏会话完成无损压缩与拆分。WSL2 Ubuntu 中验证了 GPU 视频通路 NVDEC → NVENC，264,334 字节上限的 H.264 成品实测 252,192 字节，时间轴和复制音频通过。物理 Linux 桌面和 AMD VA-API 仍待验证。
- **Android 和网页**。Android 36 x86_64 模拟器中安装离线 APK，通过系统选择器读取 780,313 字节的 H.264/AAC 视频，0.3 MiB 上限下保存 282,052 字节。独立解码 144 帧，音轨哈希一致。Chromium 和 WebKit 手机尺寸下均在源站停止提供内容后重新载入，压缩 6 秒样片得到 214,625 字节，取消、按字节复制及无法满足上限时拒绝输出均通过。WebKit 此处运行在 Windows。桌面共享控制台另测了配对、原码流拆分、暂停、下载和失败处理。
- **Android 系统编码版**。另一个独立 APK 使用系统 MediaCodec。Android 36 模拟器报告 `c2.android.avc.encoder` 为软件编码器。相同 780,313 字节素材在 0.68 MiB 上限下生成 597,860 字节，应用内到校验完成用时 8.9 秒，系统保存、宿主独立完整解码和原 AAC 哈希均通过。同素材设 0.3 MiB 时该系统编码器连续三次超限，应用拒绝交付。手机芯片硬件编码速度尚待真机实测。
- **macOS／iOS**。macOS 的 .app 安装 ZIP 已检查格式、执行位和启动脚本；iOS 已提供 SwiftUI、XcodeGen 工程及模拟器导出用例。此机器没有 Xcode 或 Apple 设备，两个原生端仍待运行。
- **原生鸿蒙**。DevEco Studio 26 编译 ArkTS 和 HAP，34 个构建任务成功。归档中有编译后的代码和 MIT 文本。HDC 未连接原生鸿蒙设备，现有模拟器配置缺少可启动基础镜像。尚未实测转码、取消、保存或签名安装。

长片扫描与短片的固定条件对照见 [性能与开源项目](docs/性能与开源项目.md)。发行候选测量使用合成素材和本地已有短样片，未重新编码此前数百 GB 的长片。

日期：2026-09-30。Windows 11；NVIDIA RTX 4090 Laptop GPU、Intel UHD、CPU。

## 0.1.5 长视频省时校验

- 完整回归 80 passed，4 subtests passed，354.53 秒，记录 test-output/v015-full-tests.txt。最后的预览说明与完成计数修正另跑规划／界面／校验共 25 项、4 子测试，全部通过，记录 test-output/v015-final-targeted.txt；这些项目与完整回归重叠，不累加为 105。
- 默认自动模式：普通压缩 ≥10 分钟用省时校验；短片、默认无损和改帧率仍完整校验。手动省时不做全片逐帧解码／像素哈希，界面和报告明确显示该范围；没有拿包数冒充解码帧数。
- 省时真实 CPU/NVENC VFR＋音频复制通过；改变时间戳、复制音频数据，或解码抽检失败都拒绝交付。包扫描同时检查时间轴和保留轨道，避免重复整片解码；附件继续验证 extradata。
- 完整校验的真实时间轴、像素、完整解码及所有既有 HDR／多卡／保留轨道测试回归通过。校验按秒刷新进度；完整时间轴、像素比较、完整解码和抽检都有阶段统计，省时扫描计量单位为包。
- 打包完整模式通过 48 帧无损／轨道／时间轴／解码校验，记录 test-output/v015-bundle-full.txt。打包省时 GPU 模式处理本地 480 包 HDR 短片，通过属性、全包时间轴、NVDEC 抽检；full_decode=false、frames_verified=null，记录 test-output/v015-bundle-fast-gpu.txt。最终界面计数版本再次验证见 test-output/v015-bundle-fast-gpu-final.txt。
- 这些测试是微型素材及本地 HDR 短片，没有重新编码或全片校验用户的三个半小时原视频，也没有宣称测得该整片的具体提速倍数。省时模式仍完整读取源和成品，耗时受体积、存储与哈希速度影响。
- 最终打包省时 GPU 复测通过，完成行显示 480 包与“省时校验”，截图 test-output/bundle-preview.png 已查看；启动帧度.bat 已指向 dist/0.1.5/FrameShrink/FrameShrink.exe。旧进程不自动切换校验模式。

## 0.1.4 更新验收

- 完整回归：73 passed，4 subtests passed，573.77 秒；记录 test-output/v014-release-tests.txt。
- 回归启动后补充的 HDR 两层坐标／亮度独立保留：NVENC、QSV、x265 共 3 项通过，60.59 秒；含实际音轨数据哈希、附件、色度位置、时间轴与索引跳转验证，记录 test-output/v014-hdr-scopes-final.txt。临时文件竞争保护和高级设置默认值另有 2 项通过，记录 test-output/v014-final-safety-ui.txt。重复测试不累加为完整回归数量。
- NVDEC→NVENC 和 QSV→QSV、GPU-only 分段、真实 VFR、关键帧定位分段、硬解失败保留硬编、完整范围 10 位无损像素验证通过。HEVC 分段与 QSV 分段禁用 B 帧，避免重排边界或 VFR 非单调 DTS；其他格式限制继续保留。
- 用户实际素材的本地 8 秒、480 帧、2560×1600、10 位 HDR HEVC 短片，P7／恒定质量 20：CPU 解码 62.35 fps，同卡硬解硬编 63.41 fps，多 NVENC 引擎强制分帧 102.17 fps。三份结果均通过完整解码、帧时间轴和媒体规格校验；记录 test-output/v014-pipeline-benchmark.json。短片包含启动成本，可能有其他任务共享硬件，不是整片加速保证，也不是同码率画质比较。
- 打包界面先通过真实 48 帧软件无损编码及帧统计、音轨复制、像素、时间轴、解码和日志验证；记录 test-output/v014-bundle-check.txt。最终打包程序又用用户本地 HDR 短片完成 480 帧 NVDEC→NVENC 编码并通过媒体规格、时间轴及完整解码；记录 test-output/v014-gpu-bundle-check.txt，截图 test-output/bundle-preview.png 已查看。
- 源码版本 0.1.4，打包目录 dist/0.1.4/FrameShrink；启动帧度.bat 已切换到该版本，不覆盖旧版本；正在运行的程序不会自动升级。

## 0.1.3 更新验收

- 整体回归：63 passed，4 subtests passed，528.03 秒；记录 test-output/v013-final-tests.txt。
- 最终控制／界面／引擎复测：23 passed，24.55 秒；记录 test-output/v013-controls-final-tests.txt，包含整体回归开始后补充的真实界面暂停按钮与媒体分析取消日志测试。两份结果有重复项目，不将测试数相加为 86。
- 真实子进程暂停后计数停止、继续后恢复、暂停中取消无死锁；真实 GUI 点击暂停、切换 25%、继续、再次暂停并取消，进程停止且临时视频清理。暂停期间 ETA 使用的时钟保持不变。
- 省时模式首轮低于目标即进入验证，明显低于 99.8% 也不重复编码。逼近模式在第二轮请求提前交付，停止当前编码并保留第一轮候选，最终解码与帧数验证通过；低磁盘空间在整片编码前拒绝并记录日志。
- 队列未完成作业和设置恢复后重新分析，不自动编码。1020×780、1270×930、1600×1000 尺寸验证标题列宽、按钮边界、表格与说明不重叠；最小窗口与默认窗口截图在 test-output/v013-layout-1020.png 和 v013-layout-1270.png。
- 9 个 HDR10 输出组合全部完成媒体属性、时间轴、完整解码和保留轨道校验；原有 VFR、字幕、章节、附件及文件竞争保护回归通过。
- 最终 0.1.3 打包 GUI 通过真实 48 帧编码、帧统计、音轨复制、无损像素、时间轴、解码及持久日志检查。结果 test-output/v013-bundle-check.txt；截图 test-output/bundle-preview.png 已查看。
- 新版 dist/0.1.3/FrameShrink/FrameShrink.exe；启动帧度.bat 指向新版。暂停继续保留同一进程，关闭程序后的队列恢复仍须重新编码；硬件利用率不是百分比精确限额。未实施的源码对照建议继续见 HANDBRAKE_REVIEW.md。

## 0.1.2 更新验收

- 最终完整回归：56 passed，4 subtests passed，313.75 秒；记录在 test-output/v012-final-tests.txt。
- 真实 FFmpeg 保留时间轴测试验证 96 帧计数及热身后的正数预计剩余时间；模拟时钟另验证节流耗时、遍次重置、无效统计和零时间进度回退。
- CPU+GPU 单视频并行验证分段帧数累计为 24 帧，不重复计算；真实桌面界面完成作业后显示 24 帧及日志路径。
- 成功、编码过程中取消、校验失败都有持久日志；取消和失败没有成品。输出文件竞争继续保留 FileExistsError 类型及用户文件内容。
- 最终打包 GUI 通过 48 帧真实视频编码及媒体校验，检查了帧统计、持久成功日志；截图人工查看，队列六列和说明均可见。
- 读取并保存用户旧窗口的实际取消日志：test-output/observed-user-task-0.1.1.log。第二轮约 97.88%，第三轮取消；拟合阈值、最大次数及取消清理行为保持不变。
- 新版路径：dist/0.1.2/FrameShrink/FrameShrink.exe；启动帧度.bat 指向新版。源码对照建议见 HANDBRAKE_REVIEW.md。

## 0.1.1 更新验收

- 完整回归：50 passed，4 subtests passed，324.07 秒；记录在 test-output/revision-full-tests.txt。箭头图标打包后又单独重跑 4 项界面测试，全部通过。
- 默认 100 MiB = 104,857,600 字节；切换最高画质隐藏大小行，切回恢复填写值。主界面与高级设置的上下箭头通过真实鼠标事件检查。
- HDR10 HEVC 在 NVENC、QSV 的 MKV/MP4 输出中保留 mastering-display、MaxCLL/MaxFALL、位深和色彩标签；指定大小与 NVENC 无损模式也通过校验。
- HDR10 CPU+NVENC 无损混合、NVENC+QSV 恒定质量混合通过元数据、完整解码及逐帧时间轴校验。CPU+NVENC 无损输出还通过逐帧像素哈希一致检查。
- 最终 0.1.1 打包程序通过真实界面编码、48 帧像素/时间轴/属性/音频/解码检查；截图已人工查看，大小行隐藏且上下箭头清晰可见。
- 新版路径：dist/0.1.1/FrameShrink/FrameShrink.exe；启动帧度.bat 指向新版。

## 0.1.0 初始验收

- 最终源码完整测试：41 passed，4 subtests passed，236.13 秒。原始记录：test-output/final-tests.txt。
- 最终打包程序通过真实桌面界面添加测试视频、分析、编码和完成状态检查。48 帧逐帧无损像素一致；时间轴、媒体规格、原音频数据包和完整解码全部校验通过。输出 348,967 字节，无大小限制。
- 指定大小、NVENC、QSV、AV1、10 位 HEVC、静态 HDR10、可变帧率、六音轨紧急策略、实际音频比例、字幕／章节／附件、CPU+GPU 单视频并行均有真实编码测试。
- 65,000 字节上限的单视频 CPU+GPU 混合试验输出 64,952 字节，低于上限。
- 原文件变动检测、取消任务清理、输出文件竞争和已有文件保护已测试。

这些结果来自合成小型素材和本机硬件，不表示已覆盖所有视频、驱动或多块独立显卡组合。其他设备在执行前进行真实编码能力检测；严格模式对不支持的媒体属性阻止执行。具体默认规则与限制见 README.md。

启动任意版本时须保留对应整个 FrameShrink 文件夹。
# 0.1.6 性能与长视频并行验收（2026-10-03）

- 最终整体回归：92 passed，4 subtests passed，675.44 秒；记录 `test-output/v016-final-regression.txt`。初轮发现长 VFR 的 QSV DTS、非零源起点和暂停测试等待问题，修复／隔离复测后整体通过。
- 回归结束后补充抽检窗口必须实际解码出视频帧的保护；校验与调度最终复测 16 passed，41.24 秒，记录 `test-output/v016-final-guards.txt`。不与整体回归测试数相加。
- 真实 630 秒 VFR 素材：NVDEC→NVENC 与 QSV→QSV，至少 10 段动态队列，复用初次索引；默认自动省时校验通过包数、PTS、复制音轨哈希，并额外独立全片解码检查每个接缝。非零起点和真实暂停／25%／继续／取消复测 3 passed，91.71 秒，`test-output/v016-long-controls-final.txt`。
- HEVC 10 位 HDR10、开放 GOP、4 个源 B 帧、至少 6 个分段接缝，192 帧全部通过时间轴、媒体属性和完整解码；`test-output/v016-open-gop-hdr.txt`，1 passed，36.31 秒。
- 用户原素材的现有 8 秒 HDR 短片：同为 HEVC 10 位、P7、CQ20，自动模式 66.80 fps，强制多 NVENC 103.51 fps，双设备 90.11 fps（编码阶段）。总作业耗时分别 19.37／17.06／46.68 秒，并行含首次后端能力检测和源通路预检；不能据此承诺三小时整片速度。分帧有同码率画质代价，未降低 P7 预设。详见 `test-output/v016-pipeline-benchmark.json`。
- 同一 HDR 短片的双设备指定大小试验：上限 12,582,912 字节，首轮实际 3,240,942 字节，480 帧、HDR 属性、全片解码通过，硬链接交付；无需接近 99.8% 才交付。`test-output/v016-parallel-size-summary.json`。这次容易压缩的样本未触发动态降码率，超预算后降低后续分段的调度逻辑另有测试覆盖。
- 最终构建 `test-output/v016-build-final.txt`；逐模块比较打包代码与源码（parallel／media／timeline／engine／validation／planner／ui／main），全部一致，记录 `test-output/v016-bundle-source-match.json`。
- 打包版 CPU：48 帧真实 GUI 编码、逐帧无损像素、时间轴、复制音轨与完整解码通过，`test-output/v016-bundle-full-final.txt`。打包版单 GPU HDR：NVDEC→NVENC、480 包、媒体属性与省时校验通过，`test-output/v016-bundle-fast-gpu.txt`。
- 最终打包双设备：NVDEC→NVENC 与 QSV→QSV 动态队列，480 包、HDR 属性、时间轴与省时解码抽检全部通过，成品 5,444,080 字节，`test-output/v016-bundle-parallel.txt`。完成界面截图 `test-output/bundle-preview.png` 已查看。
- 修正分析线程结束而结果尚未送达界面时的提前完成判断；新增延迟信号测试，界面最终 8 passed，21.87 秒，`test-output/v016-ui-final.txt`。调度最终复测 8 passed，0.31 秒，`test-output/v016-scheduler-final.txt`。这些与整体回归有重叠，不累加数量。
- 启动入口 `启动帧度.bat` 已切换至 `dist/0.1.6/FrameShrink/FrameShrink.exe`，旧版目录保留。
- 没有重编码用户 617 GB 的完整原片。物理多独显／AMD 未在本机验证；本机双设备是 RTX 4090 Laptop 与 Intel UHD。初次包分析仍受磁盘速度影响。

## 0.1.7 固定日志目录与用户成品复查（2026-10-03）

- 任务日志统一写入 `%LOCALAPPDATA%\FrameShrink\logs`，不随程序版本或视频输出位置变化；主界面“打开目录”提供输出目录／任务日志目录入口。成品 `.report.json` 继续紧邻视频并记录 `log_path`。
- 日志、引擎、界面、真实取消清理及 CPU/NVENC 严格大小上限复测 25 passed，52.98 秒，`test-output/v017-targeted-tests.txt`。测试日志独立放入临时用户数据目录。
- 实际打包 GUI：CPU 48 帧无损像素／完整解码／音轨／时间轴通过；NVDEC→NVENC HDR 480 包省时流程通过。两份任务日志均验证位于固定目录，报告路径和成功记录匹配；记录 `test-output/v017-bundle-cpu.txt`、`test-output/v017-bundle-gpu.txt`。
- 打包与源码九项（含 journal/main）代码比较一致：`test-output/v017-bundle-source-match.json`。构建记录 `test-output/v017-build.txt`；启动入口切换到独立的 `dist/0.1.7`，旧版保留。
- 用户 0.1.6 整片成品实际为 16,815,498,195 字节，小于 16 GiB，目标使用率 97.8791%；首轮超限后第二轮合格直接交付。源／成品重新探测属性、HDR 数值和计划比对无异常；日志记录全包时间轴检查约 40 秒、六处解码抽检累计约 21 秒。六条 PCM 音轨触发应急自动策略，保留第一条为 AAC；本次实际单 4090 驱动自动，不是双设备并行。
- 本次复查没有再次逐帧解码整部原片；具体范围和完整记录见 `test-output/成品检查-20261003.md`、`test-output/v016-user-finished-audit.json`。九份旧日志已校验一致并复制到固定目录，原件保留，记录 `test-output/v017-log-consolidation.json`。

## 0.1.8 原码流视频拆分（2026-10-19）

- 新增大小、时长、大小／时长先到三种模式；大小上限必须严格小于源文件，每段实际字节数严格低于上限、实测时长不超过上限。全音轨复制，不使用压缩的自动音频策略和高级规格修改。仅细分实测超限段；单个 GOP 视频数据就超限时在分析／方案阶段提前拒绝。
- 使用原关键帧，避开跨界字幕；全部媒体包 SHA-256、包顺序、数量与共同时间轴逐包比较（容许 2.1 毫秒封装舍入），附件另验二进制 extradata。检查每段每视频轨开头最多 64 包的实际解码帧时间戳。包检查不表示全片逐帧解码。
- 章节按区间裁切，MP4/MOV 仅重建明确 `tref/chap` 引用的章节元数据轨；其他媒体／数据轨继续原样逐包检查。多视频、多音轨、SRT、附件、非零起点、HDR10 与分段逐帧像素比对均有真实小型素材测试。
- 整体初轮 `110 passed, 4 subtests passed, 6 failed`，516.36 秒，`test-output/v018-full-tests.txt`。四项显式 QSV 路径暴露旧的适配器 0 假设；当前系统 Intel 为 DXGI 1。另两项测试固定使用旧设备编号。已改为实际检测通过的设备选择／断言，相关七项真实 QSV HDR、核显和长 VFR 双设备复测全部通过：`test-output/v018-qsv-final.txt`，7 passed、32 deselected，93.77 秒，覆盖六个初轮失败项。
- 拆分、引擎、界面与校验复测 51 passed，266.43 秒，`test-output/v018-release-targeted.txt`；最后的字幕相邻边界与交付失败只回滚自有文件检查 3 passed，29.01 秒，`test-output/v018-final-subtitle-publication.txt`。这些集合有重叠，不相加为总数。
- 最终界面缩放：实际程序字体、1020／1270／1600 宽度、三种拆分模式无横向滚动溢出；时长标签单独一行。界面 11 passed，12.34 秒，`test-output/v018-ui-layout-final.txt`。
- 真实现有 2560×1600、10 位 HDR 短片，按 5.5 秒时长限制复制为两段，逐包内容、时间轴、视频规格、HDR10 与段首解码检查通过：`test-output/v018-real-hdr-split-summary.json`。同片含约 167 MB 的单个 GOP，75% 源大小上限不可能满足；已确认提前拒绝，并保留原文件，不借助重编码满足限制。
- 打包 GUI 组合拆分实测生成四段，全部大小／时长合规、报告与固定日志目录通过；界面截图 `test-output/v018-split-preview.png` 已查看。另保留 CPU 48 帧真实无损像素、音轨、完整解码与时间轴打包验收。构建目录独立为 `dist/0.1.8/FrameShrink`，旧版保留。
- 最后增加 GOP 体积的提前拒绝后，三模式、超限细分、不可实现上限和字幕边界复测 7 passed，78.53 秒，`test-output/v018-fast-reject-final.txt`；实际 HDR 短片分析得到最大视频 GOP 167,026,844 字节、源文件 168,689,650 字节，75% 大小要求在方案阶段拒绝，`test-output/v018-real-hdr-early-rejection.txt`。
- 最终 EXE 再次通过四段组合拆分验收，`test-output/v018-bundle-split-final.txt`。最终构建 `test-output/v018-build-final.txt`，十一模块源码与包内代码一致，`test-output/v018-bundle-source-match.json`。上述测试与整体回归有重叠，不累加数量；整体初轮的六个失败项已由七项 QSV／并行复测覆盖并通过，未声称重新跑过一套零失败的整体回归。
- 最终 CPU 打包复测通过，48 帧无损像素、完整解码、复制音轨和时间轴全部合格：`test-output/v018-bundle-cpu.txt`。`启动帧度.bat` 已切换至 0.1.8，旧版本不覆盖。
