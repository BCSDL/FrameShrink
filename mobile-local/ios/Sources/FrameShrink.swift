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
    var delivery: UUID? = nil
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
    var backgroundProgressScale = 1.0
    var onExportProgress: ((Float) -> Void)?
    private(set) var encoding: VideoCompression.Result?
    private(set) var backgroundMode = "idle"
    private(set) var attempt = 0
    private(set) var processedFrames = 0
    private var continued = false
    private var mergingNow = false
    private var completedFraction = 0.0

    private func updateBackground(_ fraction: Double, pass: Int = 1) {
        guard continued else { return }
        let progress = pass == 1 ? completedFraction + fraction * (1 - completedFraction) : fraction
        ContinuedExport.shared.update(progress * backgroundProgressScale, attempt: pass)
    }

    private func report(_ fraction: Double, _ pass: Int, _ frames: Int) {
        guard busy && !cancelled && pass >= attempt else { return }
        attempt = pass
        processedFrames = frames
        updateBackground(fraction, pass: pass)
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

    private func publish(_ file: URL, source: URL, store: DeliveryStore?) {
        guard let store else { product = ExportFile(url:file); return }
        let id = UUID()
        var name = file.lastPathComponent
        if name.hasPrefix("FrameShrink.") {
            name = String(source.deletingPathExtension().lastPathComponent.prefix(48)) + "_processed." + file.pathExtension
        }
        do {
            let saved = try store.retain(file, id:id, name:name, automatic:false)
            discard()
            product = ExportFile(url:saved, delivery:id)
        } catch {
            status = "无法保留副本，请立即保存 · " + error.localizedDescription
            product = ExportFile(url:file)
        }
    }

    /// Keep one OS background task and one cancellation path across both phases.
    private func prepareMerge(_ inputs: [URL], in directory: URL, standalone: Bool) async throws -> URL {
        guard let first = inputs.first, inputs.count >= 2 else { throw ExportError.message("至少需要两段视频") }
        let name = String(first.deletingPathExtension().lastPathComponent.prefix(40)) + "_merged"
        let file = directory.appendingPathComponent(name).appendingPathExtension(first.pathExtension.lowercased())
        let share = standalone ? 1.0 : 0.25
        status = "正在核对 \(inputs.count) 段视频的规格"
        mergingNow = true
        defer { mergingNow = false; cancelTimeline = nil }
        let job = Task.detached(priority: .userInitiated) { [weak self] in
            try NativeMerge.run(inputs, into: file) { [weak self] percent in
                Task { @MainActor [weak self] in
                    guard let self, self.mergingNow, self.pending == directory, !self.cancelled else { return }
                    self.updateBackground(Double(percent) / 100 * share)
                    let mode = self.backgroundMode == "continued" ? "可锁屏" : "建议保持前台"
                    self.status = "校验与合并 · \(percent)% · \(mode)"
                }
            }
        }
        cancelTimeline = { job.cancel() }
        try await withTaskCancellationHandler(operation: { try await job.value }, onCancel: { job.cancel() })
        try checkCancellation()
        if !standalone { completedFraction = share }
        return file
    }

    func merge(_ inputs: [URL], store: DeliveryStore? = nil) async {
        guard !busy, !continued, !IOSUpgrade.shared.paused else { return }
        busy = true
        product = nil
        cancelled = false
        encoding = nil
        discard()
        defer {
            finishBackground(success: product != nil)
            busy = false
        }
        do {
            status = "正在准备合并"
            backgroundMode = await ContinuedExport.shared.begin { [weak self] in self?.cancel() }
            guard backgroundMode != "busy" else { throw ExportError.message("请等待当前导出结束") }
            continued = true
            try checkCancellation()
            let directory = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
            try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: false)
            pending = directory
            let output = try await prepareMerge(inputs, in: directory, standalone: true)
            status = "已按顺序无损合并 \(inputs.count) 段 · 请选择保存位置"
            publish(output, source:output, store:store)
        } catch {
            discard()
            status = cancelled || error is CancellationError ? "合并已停止" : error.localizedDescription
        }
    }

    func split(_ original: URL, bytes: Int64, micros: Int64, resume: Bool = false,
               store: DeliveryStore? = nil, merging: [URL]? = nil) async {
        guard !busy, !continued, !IOSUpgrade.shared.paused else { return }
        busy = true
        cancelled = false
        product = nil
        encoding = nil
        discard()
        defer {
            finishBackground(success: product != nil)
            cancelTimeline = nil
            completedFraction = 0
            busy = false
        }
        let scoped = merging == nil && original.startAccessingSecurityScopedResource()
        defer { if scoped { original.stopAccessingSecurityScopedResource() } }
        do {
            status = "正在检查关键帧"
            backgroundMode = await ContinuedExport.shared.begin { [weak self] in self?.cancel() }
            guard backgroundMode != "busy" else { throw ExportError.message("请等待当前导出结束") }
            continued = true
            try checkCancellation()
            let directory = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
            try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: false)
            pending = directory
            let input: URL
            if let merging { input = try await prepareMerge(merging, in: directory, standalone: false) }
            else { input = original }
            status = "正在检查关键帧"
            let name = String(input.deletingPathExtension().lastPathComponent.prefix(48)) + "_parts"
            let output = directory.appendingPathComponent(name, isDirectory: true)
            let checkpoint = resume && merging == nil ? try ResumeStore.directory(input, settings:"split-\(bytes)-\(micros)") : nil
            let job = Task.detached(priority: .userInitiated) { [weak self] in
                try NativeSplit.run(input, into: output, bytes: bytes, micros: micros, checkpoint: checkpoint) { [weak self] percent in
                    Task { @MainActor [weak self] in
                        guard let self, self.busy, !self.cancelled, self.pending == directory else { return }
                        self.updateBackground(Double(percent) / 100)
                        let mode = self.backgroundMode == "continued" ? "可锁屏" : "建议保持前台"
                        self.status = "正在拆分 · \(percent)% · \(mode)"
                    }
                }
            }
            cancelTimeline = { job.cancel() }
            let count = try await withTaskCancellationHandler(operation: { try await job.value },
                                                              onCancel: { job.cancel() })
            try checkCancellation()
            status = "拆分完成 · \(count) 段 · 请选择保存位置"
            publish(output, source:input, store:store)
            if let checkpoint { try? FileManager.default.removeItem(at:checkpoint) }
        } catch {
            discard()
            status = cancelled || error is CancellationError ? "拆分已停止" : error.localizedDescription
        }
    }

    func process(_ originalSource: URL, cap: Int64, allowConversion: Bool, edit: MovieEdit = .none,
                 manual: Bool = true, audio: AudioPolicy = .copy, cpu: Bool = false,
                 mkvAudio: MKVAudioEncoder = .aac, movieAudio: MovieAudioEncoder = .aac, deferBackgroundFinish: Bool = false, resume: Bool = false, store: DeliveryStore? = nil, merging: [URL]? = nil) async {
        guard !busy, !continued, !IOSUpgrade.shared.paused else { return }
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
            completedFraction = 0
            session = nil
        }
        let scoped = merging == nil && originalSource.startAccessingSecurityScopedResource()
        defer { if scoped { originalSource.stopAccessingSecurityScopedResource() } }
        let files = FileManager.default
        do {
            let dir = files.temporaryDirectory.appendingPathComponent(UUID().uuidString, isDirectory: true)
            try files.createDirectory(at: dir, withIntermediateDirectories: false)
            pending = dir
            let source: URL
            if let merging {
                status = "正在准备合并"
                backgroundMode = await ContinuedExport.shared.begin { [weak self] in self?.cancel() }
                guard backgroundMode != "busy" else { throw ExportError.message("请等待当前导出结束") }
                continued = true
                try checkCancellation()
                source = try await prepareMerge(merging, in: dir, standalone: false)
            } else { source = originalSource }
            let raw = try source.resourceValues(forKeys: [.fileSizeKey, .isRegularFileKey])
            guard raw.isRegularFile == true, (raw.fileSize ?? 0) > 0 else { throw ExportError.message("无法读取原视频") }
            if manual, !continued, cap > 1, Int64(raw.fileSize ?? 0) >= cap {
                status = "正在请求后台导出"
                backgroundMode = await ContinuedExport.shared.begin { [weak self] in self?.cancel() }
                guard backgroundMode != "busy" else { throw ExportError.message("请等待当前导出结束") }
                continued = true
                try checkCancellation()
            }
            let ext = source.pathExtension.lowercased()
            let sameFormat = dir.appendingPathComponent("FrameShrink").appendingPathExtension(ext)
            var output = sameFormat, input = source, compress = true
            func outputSize(_ url: URL) throws -> Int {
                let n = try url.resourceValues(forKeys: [.fileSizeKey]).fileSize ?? 0
                guard n > 0 else { throw ExportError.message("未能生成完整文件") }
                return n
            }
            var expectedBytes: Int?
            var journal: URL?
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
                    let settings = "video2-\(cap)-\(cpu)-\(audio.rawValue)-\(mkvAudio.rawValue)-\(movieAudio.rawValue)-\(edit)"
                    let checkpoint = resume && merging == nil && NativeEngine.available ? try ResumeStore.directory(source, settings:settings) : nil
                    journal = checkpoint
                    let destination = output
                    let progress: VideoCompression.Progress = { [weak self] fraction, pass, frames in
                        Task { @MainActor [weak self] in self?.report(fraction, pass, frames) }
                    }
                    let job = Task.detached(priority: .userInitiated) {
                        if ext == "mkv" {
                            return try await MKVBridge.run(original, output: destination, cap: cap,
                                                           policy: audio, cpu: cpu, audioEncoder: mkvAudio, checkpoint: checkpoint, progress: progress)
                        }
                        let working = try await AudioStrategy.prepareMovie(source: original, folder: dir, cap: cap,
                                                                          policy: audio, allowSystemAudio: !cpu, encoder: movieAudio)
                        defer { if working != original { try? FileManager.default.removeItem(at: working) } }
                        let result = try await VideoCompression.run(working, output: destination,
                                                                     cap: cap, cpu: cpu, checkpoint: checkpoint, progress: progress)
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
            publish(output, source:source, store:store)
            if let journal { try? files.removeItem(at:journal) }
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
                self?.updateBackground(Double(encoder.progress))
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

@MainActor
private struct ExportView: View {
    @StateObject private var model = Exporter()
    @ObservedObject private var upgrade = IOSUpgrade.shared
    @AppStorage("update.automatic") private var checkAtStartup = false
    @AppStorage("update.previews") private var previews = false
    @EnvironmentObject private var watch: FolderWatch
    @Environment(\.scenePhase) private var scene
    @State private var source: URL?
    @State private var mergeEnabled = false
    @State private var continueAfterMerge = false
    @State private var parts: [URL] = []
    private var selected: URL? { mergeEnabled ? parts.first : source }
    private var onlyMerge: Bool { mergeEnabled && !continueAfterMerge }
    @AppStorage("resume.enabled") private var resume = false
    @State private var clearResume = false
    @State private var deleteReceipt: DeliveryStore.Item?
    @State private var picking = false
    @AppStorage("export.cap") private var cap = "8"
    @AppStorage("export.allowConversion") private var allowConversion = false
    @AppStorage("export.audio") private var audio = AudioPolicy.copy
    @AppStorage("export.cpu") private var cpu = false
    @State private var codecSummary = ""
    @AppStorage("export.operation") private var operation = Operation.compress
    @AppStorage("export.rate") private var rate = "2"
    @AppStorage("export.pitch") private var pitch = false
    @AppStorage("export.rotation") private var rotation = 90
    @AppStorage("export.mirror") private var mirror = MirrorAxis.none
    @StateObject private var trial = DeviceTrial()
    @AppStorage("export.movieAudio") private var movieAudio: MovieAudioEncoder = .aac
    @AppStorage("export.mkvAudio") private var mkvAudio: MKVAudioEncoder = .aac
    @AppStorage("export.splitMode") private var splitMode = SplitMode.size
    @AppStorage("export.segmentSize") private var segmentSize = "512"
    @AppStorage("export.segmentSeconds") private var segmentSeconds = "60"
    private enum SplitMode: String, CaseIterable {
        case size = "按大小", duration = "按时长", either = "先到为准"
    }
    private enum Input: Hashable { case rate, cap, segmentSize, seconds
        var label: String {
            switch self {
            case .rate: return "播放倍数，例如 0.5 或 3/2"
            case .cap: return "最终大小上限（MiB）"
            case .segmentSize: return "单段大小上限（MiB）"
            case .seconds: return "单段时长上限（秒）"
            }
        }
    }
    @FocusState private var editing: Input?

    private func numberField(_ input: Input, text: Binding<String>) -> some View {
        HStack {
            TextField(input == .cap ? "8" : input.label, text: text)
                .keyboardType(input == .rate ? .default : .decimalPad)
                .focused($editing, equals: input)
                .submitLabel(.done)
                .onSubmit { editing = nil }
                .accessibilityLabel(input == .rate ? "播放倍数" : input.label)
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
        case compress = "指定大小", speed = "仅变速", combined = "压缩并变速", orient = "旋转与镜像", split = "原码流拆分"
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
        case .split: return nil
        }
        return FolderPreset(operation:kind, cap:needsCap ? Int64(capValue * 1048576) : 0,
                            conversion:allowConversion && !cpu && audio == .copy, speed:factor ?? 1, pitch:pitch,
                            degrees:rotation, mirror:mirror.rawValue, audioPolicy:audio.rawValue, cpu:cpu, mkvAudio:cpu && audio != .copy ? mkvAudio.rawValue : nil, resume:resume,
                            movieAudio:cpu && audio != .copy ? movieAudio.rawValue : nil)
    }

    private var splitFields: some View {
        Section("原码流拆分") {
            Picker("拆分方式", selection: $splitMode) {
                ForEach(SplitMode.allCases, id: \.self) { Text($0.rawValue).tag($0) }
            }.pickerStyle(.segmented)
            if splitMode != .duration {
                Text(Input.segmentSize.label)
                numberField(.segmentSize, text: $segmentSize)
            }
            if splitMode != .size {
                Text(Input.seconds.label)
                numberField(.seconds, text: $segmentSeconds)
            }
            Text("支持 MKV、MP4、MOV、M4V 和 WebM。只在可独立播放的关键帧处分段，不重编码。双上限以先达到的条件为准。完成后一次保存整个文件夹。").font(.footnote)
        }.disabled(model.busy || trial.running)
    }

    private func startSplit(_ input: URL, merging: [URL]?) {
        func read(_ text: String, scale: Double) -> Int64? {
            guard let n = Double(text.replacingOccurrences(of: ",", with: ".")),
                  n.isFinite, n >= 0.001, n < 1_000_000_000 else { return nil }
            return Int64(n * scale)
        }
        guard let size = splitMode == .duration ? 0 : read(segmentSize, scale: 1_048_576),
              let time = splitMode == .size ? 0 : read(segmentSeconds, scale: 1_000_000) else {
            model.status = "请输入有效的正数上限"; return
        }
        Task { await model.split(input, bytes: size, micros: time, resume:resume, store: watch.store, merging:merging) }
    }

    private var deliveries: some View {
        let items = watch.retained
        return Group {
            if !items.isEmpty {
                Section("已校验，等待保存") {
                    Text("点文件名另存为，或分享、继续编辑。分享不会删除副本。队列成品可在监视设置中重试保存。").font(.footnote)
                    ForEach(items) { item in
                        HStack {
                            Button(item.name) {
                                do {
                                    let url = try watch.store.resolve(item.id).1
                                    model.product = ExportFile(url:url, delivery:item.id)
                                } catch { model.status = error.localizedDescription }
                            }
                            Spacer()
                            if let url = try? watch.store.resolve(item.id).1,
                               ["mp4","mov","m4v","mkv","webm"].contains(url.pathExtension.lowercased()) {
                                ShareLink(item:url) {
                                    Image(systemName:"square.and.arrow.up")
                                }.accessibilityLabel("分享成品")
                                if !item.automatic {
                                    Button {
                                        mergeEnabled = false
                                        source = url
                                        if url.pathExtension.lowercased() == "webm" { operation = .split }
                                        model.status = "已选为下一步的原片，处理完成前请保留副本"
                                    } label: {
                                        Image(systemName:"pencil")
                                    }.accessibilityLabel("继续编辑成品")
                                }
                            }
                            Button(role: .destructive) { deleteReceipt = item } label: {
                                Image(systemName: "trash")
                            }.accessibilityLabel("删除待保存副本")
                        }.buttonStyle(.borderless)
                    }
                }.disabled(model.busy || trial.running || watch.working)
            }
        }
    }

    private var inputSection: some View {
        Section("原视频") {
            if NativeEngine.available {
                Toggle("合并视频", isOn: $mergeEnabled)
                    .onChange(of: mergeEnabled) { enabled in
                        editing = nil
                        if enabled, parts.isEmpty, let source { parts = [source] }
                        model.status = enabled ? "请添加至少两段同规格视频" : source == nil ? "请选择原视频" : "已选择原片"
                    }
            }
            if mergeEnabled {
                Text("按列表顺序复制原码流。逐段核对封装、画面、HDR、方向、音轨和编码参数，不一致即停止。部分播放器可能在 AAC 接缝播放少量填充音频。").font(.footnote)
                ForEach(Array(parts.enumerated()), id: \.offset) { index, url in
                    HStack {
                        Text("\(index + 1). \(url.lastPathComponent)").lineLimit(2)
                        Spacer()
                        Button { parts.swapAt(index, index - 1) } label: {
                            Image(systemName:"arrow.up").frame(minWidth:32,minHeight:44)
                        }.disabled(index == 0).accessibilityLabel("上移")
                        Button { parts.swapAt(index, index + 1) } label: {
                            Image(systemName:"arrow.down").frame(minWidth:32,minHeight:44)
                        }.disabled(index + 1 >= parts.count).accessibilityLabel("下移")
                        Button(role:.destructive) { parts.remove(at:index) } label: {
                            Image(systemName:"minus.circle").frame(minWidth:32,minHeight:44)
                        }.accessibilityLabel("移出列表")
                    }.buttonStyle(.borderless)
                }
                Button("添加视频（可多选）") { editing = nil; picking = true }
                Toggle("合并后继续处理", isOn: $continueAfterMerge)
                if continueAfterMerge {
                    Text("合并通过后对整片执行下方操作。请预留中间文件空间，组合任务不保留断点。").font(.footnote)
                }
            } else {
                Button(source?.lastPathComponent ?? "选择视频文件") { editing = nil; picking = true }
            }
        }.disabled(model.busy || trial.running)
    }

    private func start() {
        editing = nil
        guard let source = selected else { return }
        let merging = mergeEnabled ? parts : nil
        if let merging {
            guard merging.count >= 2 else { model.status = "请添加至少两段视频"; return }
            if onlyMerge {
                Task { await model.merge(merging, store:watch.store) }
                return
            }
            let ext = source.pathExtension.lowercased()
            if operation != .split && (ext == "webm" || (ext == "mkv" && operation != .compress)) {
                model.status = "WebM 合并后支持拆分，MKV 合并后支持压缩或拆分"
                return
            }
        }
        if operation == .split { startSplit(source, merging:merging); return }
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
                                   audio: audio, cpu: cpu, mkvAudio: mkvAudio, movieAudio:movieAudio, resume:resume, store: watch.store, merging:merging) }
    }

    @ViewBuilder
    private var settings: some View {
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
        if operation == .split { splitFields } else if !mergeEnabled {
            Section {
                NavigationLink("监视文件夹 · 自动队列") {
                    FolderWatchView(model:watch, preset:folderPreset)
                }
                Link("打开完整本地短片编辑器", destination: URL(string: "https://bcsdl.github.io/FrameShrink/")!)
                Text("可在此设备的浏览器中选择短片并进行像素旋转或限制帧率。").font(.footnote)
            }.disabled(model.busy || trial.running)
        }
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
                        if cpu && selected?.pathExtension.lowercased() == "mkv" {
                            Picker("MKV 降码率时使用", selection: $mkvAudio) {
                                ForEach(MKVAudioEncoder.allCases, id: \.self) { Text($0.rawValue).tag($0) }
                            }
                            Text("只在策略需要降低码率时转码，不主动混合声道。超出编码器声道限制时请选择原样复制。").font(.footnote)
                        } else if cpu && NativeEngine.available {
                            Picker("转换音轨时使用",selection:$movieAudio) {
                                ForEach(MovieAudioEncoder.allCases, id:\.self) { Text($0.rawValue).tag($0) }
                            }
                            if movieAudio.lossless {
                                Text("仅转换 16 或 24 位整数音频。FLAC 限 MP4，播放器兼容性有限。超预算时停止，不自动降为有损。").font(.footnote)
                            }
                        } else {
                            Text("需要降码率时使用 AAC。MKV 多声道转码可选强制 CPU。").font(.footnote)
                        }
                    }
                    if !cpu && audio == .copy && selected?.pathExtension.lowercased() != "mkv" {
                        Toggle("使用系统兼容导出", isOn: $allowConversion)
                        Text("兼容导出由系统选择编解码器，可能改变音频、色彩和其他元数据。").font(.footnote)
                    }
                }
                if operation == .compress { Text("音频 · " + audio.title).font(.footnote) }
            }.disabled(model.busy || trial.running)
        }
        if operation != .orient && operation != .split {
            Section("编解码") {
                Toggle("强制 CPU 软解软编", isOn: $cpu)
                Text(cpu ? CodecSupport.cpuHint : "缺少视频硬解或硬编时会提示，可手动选择 CPU。原样复制的轨道无需编解码。").font(.footnote)
                DisclosureGroup("本机音视频能力") {
                    Text(codecSummary.isEmpty ? "正在检测…" : codecSummary).font(.footnote)
                }
            }.disabled(model.busy || trial.running)
        }
        if !mergeEnabled && NativeEngine.available && (needsCap || operation == .split) {
            Section("断点续作") {
                Toggle("保留已完成分段", isOn:$resume)
                Text("中断后用同一文件和设置重新开始。长片压缩按约 90 秒后的独立关键帧分段，会额外占用空间。仅支持原格式压缩或原码流拆分。").font(.footnote)
                Button("清除未完成任务的分段", role:.destructive) { clearResume = true }
                    .confirmationDialog("清除全部续作分段？待保存成品不会删除。", isPresented:$clearResume, titleVisibility:.visible) {
                        Button("清除分段",role:.destructive) {
                            guard !model.busy && !watch.working else { return }
                            do { try ResumeStore.clear(); model.status = "已清除续作分段" }
                            catch { model.status = error.localizedDescription }
                        }
                    }
            }.disabled(model.busy || trial.running || watch.working)
        }
    }

    private var updateButton: some View {
        NavigationLink {
            IOSUpgradeView(upgrade:upgrade,watch:watch,model:model,trial:trial)
        } label: {
            let found = upgrade.latest.map { previews || !$0.preview } ?? false
            Label(upgrade.paused ? "恢复处理" : found ? "发现新版本" : "版本更新",
                  systemImage: found || upgrade.paused ? "arrow.down.circle.fill" : "arrow.down.circle")
        }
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
                deliveries
                inputSection
                if !onlyMerge { settings }
                Section {
                    if model.busy {
                        ProgressView()
                        Button("取消") { model.cancel() }
                    } else {
                        Button(onlyMerge ? "开始合并" : mergeEnabled ? "合并并处理" : "开始处理") { start() }
                            .disabled(selected == nil || (mergeEnabled && parts.count < 2) || trial.running || watch.working)
                    }
                    Text(model.status)
                }
            }
            .allowsHitTesting(!upgrade.paused)
            .scrollDismissesKeyboard(.immediately)
            .toolbar { ToolbarItem(placement:.navigationBarTrailing) { updateButton } }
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
                if !model.busy && model.product == nil && deleteReceipt == nil && !upgrade.paused {
                    trial.refresh()
                    if !trial.running && !trial.ready {
                        await watch.tick()
                        if checkAtStartup && !watch.upgradeBusy && !model.busy && model.product == nil {
                            Task { await upgrade.check(previews:previews,automatic:true) }
                        }
                    }
                }
                do { try await Task.sleep(nanoseconds:3_000_000_000) } catch { return }
            }
        }
        .onOpenURL { url in
            guard url.isFileURL, !upgrade.paused, !model.busy, !trial.running, model.product == nil,
                  ["mov","mp4","m4v","mkv","webm"].contains(url.pathExtension.lowercased()) else { return }
            mergeEnabled = false
            source = url
            if url.pathExtension.lowercased() == "webm" { operation = .split }
            model.status = "已从其他应用打开，请选择处理目标"
        }
        .onChange(of:scene) { if $0 != .active { watch.stopCurrent() } }
        .onChange(of:trial.running) { if $0 { watch.stopCurrent() } }
        .onChange(of:model.busy) { if $0 { watch.stopCurrent() } }
        .fileImporter(isPresented: $picking, allowedContentTypes: [.movie, .mpeg4Movie, .quickTimeMovie,
                        UTType(filenameExtension: "mkv") ?? .data, UTType(filenameExtension: "webm") ?? .data],
                      allowsMultipleSelection: mergeEnabled) { result in
            switch result {
            case .success(let urls):
                guard let first = urls.first, !model.busy, !trial.running else { return }
                if mergeEnabled {
                    parts.append(contentsOf: urls)
                    model.status = "已选择 \(parts.count) 段，可调整顺序"
                } else {
                    source = first
                    if first.pathExtension.lowercased() == "webm" { operation = .split }
                    model.status = "已选择原片"
                }
            case .failure(let error): model.status = error.localizedDescription
            }
        }
        .alert(item:$deleteReceipt) { item in
            Alert(title:Text("删除待保存副本？"), message:Text(item.name + " 将被移除，原片不受影响。"),
                  primaryButton:.destructive(Text("删除副本")) {
                      do {
                          let file = try watch.store.resolve(item.id).1
                          try watch.finishManualSave(item.id, discarded:true)
                          if source == file { source = nil }
                          parts.removeAll { $0 == file }
                      }
                      catch { model.status = error.localizedDescription }
                  }, secondaryButton:.cancel(Text("保留")))
        }
        .sheet(item: $model.product) { product in
            SaveDocument(url: product.url) { saved in
                if saved {
                    do {
                        if let id = product.delivery { try watch.finishManualSave(id) }
                        if source == product.url { source = nil }
                        parts.removeAll { $0 == product.url }
                        model.discard()
                        model.status = "已保存到所选位置"
                    } catch { model.status = "已导出，待保存副本仍保留 · " + error.localizedDescription }
                } else {
                    model.status = product.delivery != nil ? "已保留成品，可再次保存" : "未保存，临时成品将在下次处理前清理"
                }
                model.product = nil
            }
        }
    }
}
