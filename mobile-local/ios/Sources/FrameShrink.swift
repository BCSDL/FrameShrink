import SwiftUI
import UniformTypeIdentifiers
import AVFoundation
import UIKit

@main
struct FrameShrinkApp: App {
    @StateObject private var watch = FolderWatch()
    init() { ContinuedExport.shared.register() }
    var body: some Scene {
        WindowGroup { ExportView().environmentObject(watch) }
    }
}

struct ExportFile: Identifiable {
    let id = UUID()
    let url: URL
}

private struct SaveDocument: UIViewControllerRepresentable {
    let url: URL
    let completion: (Bool) -> Void
    func makeCoordinator() -> Coordinator { Coordinator(completion) }
    func makeUIViewController(context: Context) -> UIDocumentPickerViewController {
        let picker = UIDocumentPickerViewController(forExporting: [url], asCopy: true)
        picker.delegate = context.coordinator
        return picker
    }
    func updateUIViewController(_ controller: UIDocumentPickerViewController, context: Context) {}
    final class Coordinator: NSObject, UIDocumentPickerDelegate {
        let completion: (Bool) -> Void
        init(_ completion: @escaping (Bool) -> Void) { self.completion = completion }
        func documentPicker(_ controller: UIDocumentPickerViewController, didPickDocumentsAt urls: [URL]) { completion(!urls.isEmpty) }
        func documentPickerWasCancelled(_ controller: UIDocumentPickerViewController) { completion(false) }
    }
}

enum ExportError: LocalizedError {
    case message(String)
    var errorDescription: String? {
        switch self { case .message(let value): return value }
    }
}

@MainActor
final class Exporter: ObservableObject {
    @Published var busy = false
    @Published var status = "请选择原视频"
    @Published var product: ExportFile?
    var session: AVAssetExportSession?
    var cancelTimeline: (() -> Void)?
    private var cancelled = false
    private var pending: URL?
    var onExportProgress: ((Float) -> Void)?
    private(set) var encoding: VideoCompression.Result?
    private(set) var backgroundMode = "idle"
    private(set) var attempt = 0
    private(set) var processedFrames = 0
    private var continued = false

    private func report(_ fraction: Double, _ pass: Int, _ frames: Int) {
        guard busy && !cancelled && pass >= attempt else { return }
        attempt = pass
        processedFrames = frames
        if continued { ContinuedExport.shared.update(fraction, attempt: pass) }
        let mode = backgroundMode == "continued" ? "可锁屏" : "建议保持前台"
        let label = pass > 1 ? "第 \(pass) 次 · " : ""
        status = "\(label)\(Int(fraction * 100))% · 已处理 \(frames) 帧 · \(mode)"
        onExportProgress?(Float(fraction))
    }

    func cancel() {
        cancelled = true
        session?.cancelExport()
        cancelTimeline?()
    }

    func checkCancellation() throws {
        if cancelled || Task.isCancelled { throw CancellationError() }
    }

    func discard() {
        if let pending { try? FileManager.default.removeItem(at: pending) }
        pending = nil
    }

    func finishBackground(success: Bool) {
        guard continued else { return }
        continued = false
        ContinuedExport.shared.finish(success: success)
    }

    func process(_ source: URL, cap: Int64, allowConversion: Bool, edit: MovieEdit = .none,
                 manual: Bool = true, audio: AudioPolicy = .copy, cpu: Bool = false,
                 deferBackgroundFinish: Bool = false) async {
        guard !busy, !continued else { return }
        busy = true
        product = nil
        cancelled = false
        encoding = nil
        attempt = 0
        processedFrames = 0
        backgroundMode = "foreground"
        discard()
        defer {
            if continued {
                backgroundMode = ContinuedExport.shared.mode
                if !deferBackgroundFinish { finishBackground(success: product != nil) }
            }
            busy = false
            session = nil
        }
        let scoped = source.startAccessingSecurityScopedResource()
        defer { if scoped { source.stopAccessingSecurityScopedResource() } }
        let files = FileManager.default
        do {
            let raw = try source.resourceValues(forKeys: [.fileSizeKey, .isRegularFileKey])
            guard raw.isRegularFile == true, (raw.fileSize ?? 0) > 0 else { throw ExportError.message("无法读取原视频") }
            if manual, cap > 1, Int64(raw.fileSize ?? 0) >= cap {
                status = "正在请求后台导出"
                backgroundMode = await ContinuedExport.shared.begin { [weak self] in self?.cancel() }
                guard backgroundMode != "busy" else { throw ExportError.message("请等待当前导出结束") }
                continued = true
                try checkCancellation()
            }
            let dir = files.temporaryDirectory.appendingPathComponent(UUID().uuidString, isDirectory: true)
            try files.createDirectory(at: dir, withIntermediateDirectories: false)
            pending = dir
            let ext = source.pathExtension.lowercased()
            let sameFormat = dir.appendingPathComponent("FrameShrink").appendingPathExtension(ext)
            var output = sameFormat, input = source, compress = true
            func outputSize(_ url: URL) throws -> Int {
                let n = try url.resourceValues(forKeys: [.fileSizeKey]).fileSize ?? 0
                guard n > 0 else { throw ExportError.message("未能生成完整文件") }
                return n
            }
            var expectedBytes: Int?
            switch edit {
            case .none: break
            case .orientation(let degrees, let mirror):
                compress = false
                expectedBytes = raw.fileSize
                guard ["mp4","mov","m4v"].contains(ext) else { throw ExportError.message("方向标记支持 MP4、MOV 和 M4V") }
                let tracks = try await AVURLAsset(url: source).loadTracks(withMediaType: .video)
                guard tracks.count == 1 else { throw ExportError.message("方向操作需要恰好一条视频轨") }
                let trackID = tracks[0].trackID
                status = "正在复制原片并写入显示方向"
                try await Task.detached {
                    try FileManager.default.copyItem(at: source, to: sameFormat)
                    try DisplayMatrix.rotate(sameFormat, trackID: trackID, degrees: degrees, mirror: mirror)
                }.value
            case .speed(let rate, let changePitch, let withCap):
                compress = withCap
                guard ["mp4","mov","m4v"].contains(ext) else { throw ExportError.message("本机变速支持 MP4、MOV 和 M4V") }
                let staged = withCap ? dir.appendingPathComponent("retimed").appendingPathExtension(ext) : sameFormat
                try await retime(source, to: staged, rate: rate, changePitch: changePitch, cpu: cpu)
                input = staged
            }
            if compress {
                guard cap > 1 else { throw ExportError.message("大小上限太小") }
                let size = try outputSize(input)
                if Int64(size) < cap {
                    expectedBytes = size
                    if input == source {
                        status = "正在复制原片"
                        try await Task.detached { try FileManager.default.copyItem(at: source, to: sameFormat) }.value
                    } else { try files.moveItem(at: input, to: sameFormat) }
                } else if allowConversion && ext != "mkv" && !cpu && audio == .copy {
                    output = dir.appendingPathComponent("FrameShrink.mp4")
                    try await compressCompatible(input, to: output, cap: cap)
                } else {
                    let original = input
                    let destination = output
                    let progress: VideoCompression.Progress = { [weak self] fraction, pass, frames in
                        Task { @MainActor [weak self] in self?.report(fraction, pass, frames) }
                    }
                    let job = Task.detached(priority: .userInitiated) {
                        if ext == "mkv" {
                            return try await MKVBridge.run(original, output: destination, cap: cap,
                                                           policy: audio, cpu: cpu, progress: progress)
                        }
                        let working = try await AudioStrategy.prepareMovie(source: original, folder: dir, cap: cap,
                                                                          policy: audio, allowSystemAudio: !cpu)
                        defer { if working != original { try? FileManager.default.removeItem(at: working) } }
                        let result = try await VideoCompression.run(working, output: destination,
                                                                     cap: cap, cpu: cpu, progress: progress)
                        try AudioStrategy.verifyMovie(destination, source: original, cap: cap, policy: audio)
                        return result
                    }
                    cancelTimeline = { job.cancel() }
                    defer { cancelTimeline = nil }
                    encoding = try await withTaskCancellationHandler(operation: { try await job.value },
                                                                     onCancel: { job.cancel() })
                }
            }
            try checkCancellation()
            let actual = try outputSize(output)
            guard expectedBytes.map({ $0 == actual }) ?? true, !compress || Int64(actual) < cap else {
                throw ExportError.message("成品大小校验失败，请提高上限")
            }
            status = "成品共 " + String(actual) + " 字节"
            if let encoding {
                let method = encoding.hardware ? "硬件" : cpu ? "CPU" : "系统"
                status += "\n\(method) · \(encoding.encoder) · \(encoding.frames) 帧 · \(encoding.attempts) 轮"
            }
            product = ExportFile(url: output)
        } catch {
            discard()
            let expired = continued && ContinuedExport.shared.mode.hasPrefix("expired:")
            status = expired ? "系统已结束后台任务，请返回前台重试" : (cancelled ? "已取消" : error.localizedDescription)
        }
    }

    private func compressCompatible(_ source: URL, to output: URL, cap: Int64) async throws {
        let input = AVURLAsset(url: source)
        let video = try await input.loadTracks(withMediaType: .video)
        let tracks = try await input.load(.tracks)
        let audio = try await input.loadTracks(withMediaType: .audio)
        let chapters = try await input.loadChapterMetadataGroups(bestMatchingPreferredLanguages: Locale.preferredLanguages)
        guard video.count == 1, audio.count <= 1, tracks.count == 1 + audio.count, chapters.isEmpty else {
            throw ExportError.message("大小兼容导出支持一条视频和最多一条音轨，带字幕或章节时请单独变速")
        }
        let duration = try await input.load(.duration).seconds
        let dimensions = try await video[0].load(.naturalSize)
        guard duration.isFinite, duration > 0,
              let encoder = AVAssetExportSession(asset: input, presetName: AVAssetExportPresetHighestQuality) else {
            throw ExportError.message("该素材不支持系统 MP4 导出")
        }
        encoder.fileLengthLimit = cap - 1
        status = "系统正在本机导出"
        let observer = Task { @MainActor [weak self] in
            while !Task.isCancelled {
                self?.onExportProgress?(encoder.progress)
                if self?.continued == true { ContinuedExport.shared.update(Double(encoder.progress)) }
                self?.status = "系统正在本机导出 · \(Int(encoder.progress * 100))%"
                do { try await Task.sleep(nanoseconds: 500_000_000) } catch { return }
            }
        }
        defer { observer.cancel() }
        try await runSession(encoder, to: output, type: .mp4)
        let result = AVURLAsset(url: output)
        let outVideo = try await result.loadTracks(withMediaType: .video)
        let outAudio = try await result.loadTracks(withMediaType: .audio)
        let outDuration = try await result.load(.duration).seconds
        guard outVideo.count == 1, outAudio.count == audio.count,
              abs(duration - outDuration) <= 0.12, try await outVideo[0].load(.naturalSize) == dimensions else {
            throw ExportError.message("成品时长、画面尺寸或轨道数校验失败")
        }
    }
}

private struct ExportView: View {
    @StateObject private var model = Exporter()
    @EnvironmentObject private var watch: FolderWatch
    @Environment(\.scenePhase) private var scene
    @State private var source: URL?
    @State private var picking = false
    @State private var cap = "8"
    @State private var allowConversion = false
    @State private var audio = AudioPolicy.copy
    @State private var cpu = false
    @State private var codecSummary = ""
    @State private var operation = Operation.compress
    @State private var rate = "2"
    @State private var pitch = false
    @State private var rotation = 90
    @State private var mirror = MirrorAxis.none
    @StateObject private var trial = DeviceTrial()
    private enum Input: Hashable { case rate, cap }
    @FocusState private var editing: Input?

    private func numberField(_ input: Input, text: Binding<String>) -> some View {
        HStack {
            TextField(input == .cap ? "8" : "播放倍数，例如 0.5 或 3/2", text: text)
                .keyboardType(input == .cap ? .decimalPad : .default)
                .focused($editing, equals: input)
                .submitLabel(.done)
                .onSubmit { editing = nil }
                .accessibilityLabel(input == .cap ? "最终大小上限（MiB）" : "播放倍数")
            // Keep the control next to the field even when the decimal pad has no Return key.
            if editing == input {
                Button { editing = nil } label: {
                    Text("完成")
                        .frame(minWidth: 44, minHeight: 44)
                        .contentShape(Rectangle())
                }
                .buttonStyle(.borderless)
                .accessibilityHint("收起键盘")
            }
        }
    }

    enum Operation: String, CaseIterable {
        case compress = "指定大小", speed = "仅变速", combined = "压缩并变速", orient = "旋转与镜像"
    }
    private var needsCap: Bool { operation == .compress || operation == .combined }
    private var folderPreset: FolderPreset? {
        let capValue = Double(cap.replacingOccurrences(of:",",with:".")) ?? 0
        let factor = MovieEdit.rate(rate)
        if needsCap && (!capValue.isFinite || capValue < 0.001 || capValue > 1048576) { return nil }
        if (operation == .speed || operation == .combined) && factor == nil { return nil }
        let kind: String
        switch operation {
        case .compress: kind = "size"
        case .speed: kind = "speed"
        case .combined: kind = "combined"
        case .orient: kind = "orient"
        }
        return FolderPreset(operation:kind, cap:needsCap ? Int64(capValue * 1048576) : 0,
                            conversion:allowConversion && !cpu && audio == .copy, speed:factor ?? 1, pitch:pitch,
                            degrees:rotation, mirror:mirror.rawValue, audioPolicy:audio.rawValue, cpu:cpu)
    }

    var body: some View {
        NavigationStack {
            Form {
                if trial.ready {
                    Section(trial.sectionTitle) {
                        Text(trial.message)
                        if trial.running {
                            Button("停止测试") { trial.stop() }
                        } else {
                            Button(trial.startTitle) {
                                editing = nil
                                Task { await trial.run() }
                            }.disabled(model.busy)
                        }
                    }
                }
                Section("原视频") {
                    Button(source?.lastPathComponent ?? "选择视频文件") {
                        editing = nil
                        picking = true
                    }
                }.disabled(model.busy || trial.running)
                Section("处理目标") {
                    Picker("操作", selection: $operation) {
                        ForEach(Operation.allCases, id: \.self) { Text($0.rawValue).tag($0) }
                    }
                    if operation == .orient {
                        Picker("顺时针旋转", selection: $rotation) {
                            ForEach([0,90,180,270], id: \.self) { Text(String($0) + "°").tag($0) }
                        }
                        Picker("旋转后镜像", selection: $mirror) {
                            ForEach(MirrorAxis.allCases, id: \.self) { Text($0.rawValue).tag($0) }
                        }
                        Text("仅修改 MP4/MOV 的显示方向标记。原始画面、音轨、字幕和章节逐字节保留；播放软件需识别方向标记。").font(.footnote)
                    }
                    if operation == .speed || operation == .combined {
                        numberField(.rate, text: $rate)
                        Text("按源片的播放速度计算。保留全部原始视频帧，AAC 音频跟随变速。").font(.footnote)
                        DisclosureGroup("高级设置") { Toggle("允许音高随倍速变化", isOn: $pitch) }
                    }
                }.disabled(model.busy || trial.running)
                Section {
                    NavigationLink("监视文件夹 · 自动队列") {
                        FolderWatchView(model:watch, preset:folderPreset)
                    }
                    Link("打开完整本地短片编辑器", destination: URL(string: "https://bcsdl.github.io/FrameShrink/")!)
                    Text("可在此设备的浏览器中选择短片并进行像素旋转、限制帧率或拆分。").font(.footnote)
                }.disabled(model.busy || trial.running)
                if needsCap {
                    Section("最终大小上限（MiB）") {
                        numberField(.cap, text: $cap)
                        Text(operation == .combined ? "先按所选倍速处理音轨，再压缩视频。" : "支持 MKV、MP4、MOV 和 M4V。小于上限时直接复制。").font(.footnote)
                        DisclosureGroup("高级 · 音频与兼容性") {
                            Picker("音频策略", selection: $audio) {
                                ForEach(AudioPolicy.allCases) { policy in Text(policy.title).tag(policy) }
                            }
                            if audio == .auto || audio == .emergency {
                                Text("单轨应急会删除其余音轨。自动模式在原音频占可用空间 60% 以上时启用应急，35% 及以下复制，其余按原占比分配。").font(.footnote).foregroundColor(.orange)
                            }
                            if audio != .copy {
                                Text("需要降码率时使用 AAC。MKV 转码支持单声道和立体声浮点 PCM，多声道请选择原样复制。").font(.footnote)
                            }
                            if !cpu && audio == .copy && source?.pathExtension.lowercased() != "mkv" {
                                Toggle("使用系统兼容导出", isOn: $allowConversion)
                                Text("兼容导出由系统选择编解码器，可能改变音频、色彩和其他元数据。").font(.footnote)
                            }
                        }
                        if operation == .compress { Text("音频 · " + audio.title).font(.footnote) }
                    }.disabled(model.busy || trial.running)
                }
                if operation != .orient {
                    Section("编解码") {
                        Toggle("强制 CPU 软解软编", isOn: $cpu)
                        Text(cpu ? CodecSupport.cpuHint : "缺少视频硬解或硬编时会提示，可手动选择 CPU。原样复制的轨道无需编解码。").font(.footnote)
                        DisclosureGroup("本机音视频能力") {
                            Text(codecSummary.isEmpty ? "正在检测…" : codecSummary).font(.footnote)
                        }
                    }.disabled(model.busy || trial.running)
                }
                Section {
                    if model.busy {
                        ProgressView()
                        Button("取消") { model.cancel() }
                    } else {
                        Button("开始处理") {
                            editing = nil
                            guard let source else { return }
                            var bytes: Int64 = 0
                            if needsCap {
                                guard let value = Double(cap.replacingOccurrences(of: ",", with: ".")),
                                      value.isFinite, value >= 0.001, value <= 1048576 else {
                                    model.status = "请输入有效的 MiB 上限"; return
                                }
                                bytes = Int64(value * 1048576)
                            }
                            var edit: MovieEdit = .none
                            if operation == .orient { edit = .orientation(rotation, mirror) }
                            if operation == .speed || operation == .combined {
                                guard let speed = MovieEdit.rate(rate) else { model.status = "请输入正数倍速"; return }
                                edit = .speed(speed, changePitch: pitch, compress: needsCap)
                            }
                            Task { await model.process(source, cap: bytes, allowConversion: allowConversion, edit: edit,
                                                       audio: audio, cpu: cpu) }
                        }.disabled(source == nil || trial.running)
                    }
                    Text(model.status)
                }
            }
            .scrollDismissesKeyboard(.immediately)
            .onChange(of: operation) { _ in editing = nil }
            .onDisappear { editing = nil }
            .navigationTitle("帧度")
            .task {
                if codecSummary.isEmpty { codecSummary = await Task.detached { CodecSupport.summary() }.value }
            }
        }
        .task(id:scene) {
            guard scene == .active else { return }
            while !Task.isCancelled {
                if !model.busy {
                    trial.refresh()
                    if !trial.running && !trial.ready { await watch.tick() }
                }
                do { try await Task.sleep(nanoseconds:3_000_000_000) } catch { return }
            }
        }
        .onChange(of:scene) { if $0 != .active { watch.stopCurrent() } }
        .onChange(of:trial.running) { if $0 { watch.stopCurrent() } }
        .onChange(of:model.busy) { if $0 { watch.stopCurrent() } }
        .fileImporter(isPresented: $picking, allowedContentTypes: [.movie, .mpeg4Movie, .quickTimeMovie,
                        UTType(filenameExtension: "mkv") ?? .data]) { result in
            if case .success(let url) = result { source = url; model.status = "已选择原片" }
        }
        .sheet(item: $model.product, onDismiss: { model.discard() }) { product in
            SaveDocument(url: product.url) { saved in
                model.status = saved ? "已保存到所选位置" : "已取消保存"
                model.product = nil
            }
        }
    }
}
