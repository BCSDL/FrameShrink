import SwiftUI
import UniformTypeIdentifiers
import CryptoKit
import AVFoundation

enum QueuePolicy {
    static func evaluate(powerOnly: Bool, protect: Bool, plugged: Bool, level: Float,
                         lowPower: Bool, thermal: ProcessInfo.ThermalState) -> String? {
        if powerOnly && !plugged { return "等待连接电源" }
        guard protect else { return nil }
        if thermal == .serious || thermal == .critical { return "等待设备降温" }
        if lowPower { return "等待退出低电量模式" }
        if !plugged && level >= 0 && level < 0.2 { return "等待电量恢复到 20%" }
        return nil
    }
    @MainActor static func waitReason() -> String? {
        let device = UIDevice.current
        let monitoring = device.isBatteryMonitoringEnabled
        device.isBatteryMonitoringEnabled = true
        defer { device.isBatteryMonitoringEnabled = monitoring }
        let info = ProcessInfo.processInfo
        return evaluate(powerOnly: UserDefaults.standard.bool(forKey:"queue.onPower"),
                        protect: UserDefaults.standard.object(forKey:"queue.protect") as? Bool ?? true,
                        plugged: device.batteryState == .charging || device.batteryState == .full,
                        level: device.batteryLevel, lowPower: info.isLowPowerModeEnabled, thermal: info.thermalState)
    }
}

struct FolderPreset: Codable, Equatable {
    var operation: String
    var cap: Int64
    var conversion: Bool
    var speed: Double
    var pitch: Bool
    var degrees: Int
    var mirror: String
    var audioPolicy: String? = nil
    var cpu: Bool? = nil
    var mkvAudio: String? = nil
    var resume: Bool? = nil
    var movieAudio: String? = nil

    var edit: MovieEdit {
        switch operation {
        case "speed", "combined": return .speed(speed, changePitch: pitch, compress: operation == "combined")
        case "orient": return .orientation(degrees, MirrorAxis(rawValue: mirror) ?? .none)
        default: return .none
        }
    }
    var label: String {
        switch operation {
        case "orient": return "旋转 " + String(degrees) + "° · 镜像 " + mirror
        case "speed": return String(speed) + "× 变速"
        case "combined": return String(speed) + "× · " + String(Double(cap)/1048576) + " MiB"
        default: return String(Double(cap)/1048576) + " MiB"
        }
    }
}

enum FolderOutput: String, Codable, CaseIterable {
    case child = "监视目录内的 FrameShrink", documents = "应用文稿中的 FrameShrink", custom = "指定文件夹"
}

private struct FileStamp: Codable, Equatable {
    let size: Int
    let modified: Date
    let created: Date?
}

private struct QueueEntry: Codable {
    var stamp: FileStamp
    var state: String
    var since: Date
    var outputName: String?
    var checksum: Data?
    var resultBytes: Int?
    var failure: String?
    var deliveryID: UUID?
}

private struct WatchedRule: Codable {
    var source: Data
    var custom: Data?
    var output: FolderOutput
    var preset: FolderPreset
    var enabled: Bool
    var paused: Bool
    var entries: [String: QueueEntry]
    var startMinute: Int?
    var endMinute: Int?
}

private func scope<T>(_ url: URL, _ body: () throws -> T) rethrows -> T {
    let opened = url.startAccessingSecurityScopedResource()
    defer { if opened { url.stopAccessingSecurityScopedResource() } }
    return try body()
}

private func bookmark(_ url: URL) throws -> Data {
    try scope(url) { try url.bookmarkData(options: .minimalBookmark, includingResourceValuesForKeys: nil, relativeTo: nil) }
}

private func resolve(_ data: Data) throws -> URL {
    var stale = false
    let url = try URL(resolvingBookmarkData: data, bookmarkDataIsStale: &stale)
    guard !stale else { throw ExportError.message("文件夹授权已过期，请重新选择文件夹") }
    return url
}

private let movieExtensions: Set<String> = ["mp4","mov","m4v","mkv"]
private let mediaKeys: Set<URLResourceKey> = [.fileSizeKey,.contentModificationDateKey,.creationDateKey,.isRegularFileKey,.isSymbolicLinkKey]

private func stamp(_ url: URL) throws -> FileStamp? {
    // A reused URL may carry cached metadata even after a recording grows.
    var path = url
    path.removeAllCachedResourceValues()
    let values = try path.resourceValues(forKeys: mediaKeys)
    guard values.isRegularFile == true, values.isSymbolicLink != true,
          let size = values.fileSize, let date = values.contentModificationDate else { return nil }
    return FileStamp(size: size, modified: date, created: values.creationDate)
}

private func readCoordinated<T>(_ url: URL, body: (URL) throws -> T) throws -> T {
    var error: NSError?
    var result: Result<T, Error>?
    NSFileCoordinator().coordinate(readingItemAt: url, options: [], error: &error) { file in
        result = Result { try body(file) }
    }
    if let error { throw error }
    guard let result else { throw ExportError.message("文件提供方未返回可读取的内容") }
    return try result.get()
}

private func writeCoordinated<T>(_ url: URL, body: (URL) throws -> T) throws -> T {
    var error: NSError?
    var result: Result<T, Error>?
    NSFileCoordinator().coordinate(writingItemAt: url, options: [], error: &error) { dest in
        result = Result { try body(dest) }
    }
    if let error { throw error }
    guard let result else { throw ExportError.message("文件提供方未返回可写入的位置") }
    return try result.get()
}

private func inventory(_ url: URL) throws -> [String: FileStamp] {
    try scope(url) {
        try readCoordinated(url) { root in
            var result = [String: FileStamp]()
            let files = try FileManager.default.contentsOfDirectory(at: root, includingPropertiesForKeys: Array(mediaKeys),
                                                                    options: [.skipsHiddenFiles,.skipsSubdirectoryDescendants])
            for file in files where movieExtensions.contains(file.pathExtension.lowercased()) {
                let name = file.lastPathComponent
                let stem = file.deletingPathExtension().lastPathComponent.lowercased()
                guard !name.hasPrefix("~"), ![".tmp",".part",".partial",".download"].contains(where: { stem.hasSuffix($0) }) else { continue }
                if let value = try stamp(file) { result[name] = value }
            }
            return result
        }
    }
}

private func checksum(_ url: URL) throws -> Data {
    let file = try FileHandle(forReadingFrom: url)
    defer { try? file.close() }
    var digest = SHA256()
    while let bytes = try file.read(upToCount: 1024*1024), !bytes.isEmpty {
        try Task.checkCancellation()
        digest.update(data: bytes)
    }
    return Data(digest.finalize())
}

@MainActor
final class FolderWatch: ObservableObject {
    @Published private(set) var status = "尚未启用"
    @Published private(set) var working = false
    @Published private(set) var revision = 0
    private var config: WatchedRule?
    private let stateFile: URL
    let store: DeliveryStore
    private let settle: TimeInterval
    private let encoder = Exporter()
    private var epoch = 0
    private var ticking = false
    private var savingRule = false

    init(stateFile: URL? = nil, settle: TimeInterval = 30) {
        let base = FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask)[0]
        let queue = stateFile ?? base.appendingPathComponent("watch-folder.json")
        self.stateFile = queue
        self.store = DeliveryStore(base: queue.deletingLastPathComponent())
        self.settle = settle
        do {
            if FileManager.default.fileExists(atPath: self.stateFile.path) {
                config = try JSONDecoder().decode(WatchedRule.self, from: Data(contentsOf: self.stateFile))
                status = enabled ? "等待检查监视文件夹" : "监视已关闭"
            }
        } catch { status = error.localizedDescription }
    }
    var retained: [DeliveryStore.Item] { store.available() }
    func finishManualSave(_ id: UUID, discarded: Bool = false) throws {
        guard !working else { throw ExportError.message("自动队列正在使用文件，请稍后重试") }
        if var rule = config, let name = rule.entries.first(where: { $0.value.deliveryID == id })?.key {
            rule.entries[name]?.deliveryID = nil
            rule.entries[name]?.state = discarded ? "failed" : "done"
            if discarded {
                rule.entries[name]?.outputName = nil
                rule.entries[name]?.checksum = nil
                rule.entries[name]?.failure = "已清除待保存成品，可重新处理"
            }
            try persist(rule)
        }
        try store.release(id)
        revision += 1
    }
    var enabled: Bool { config?.enabled == true }
    var upgradeBusy: Bool {
        working || ticking || savingRule || (enabled && !paused && !waiting.isEmpty)
    }
    var paused: Bool { config?.paused == true }
    var presetLabel: String { config?.preset.label ?? "" }
    var sourceURL: URL? { config.flatMap { try? resolve($0.source) } }
    var customURL: URL? { config?.custom.flatMap { try? resolve($0) } }
    var savedOutput: FolderOutput { config?.output ?? .child }
    var startMinute: Int? { config?.startMinute }
    var endMinute: Int? { config?.endMinute }
    var failures: [String] {
        (config?.entries ?? [:]).filter { $0.value.state == "failed" }.map { $0.key + " · " + ($0.value.failure ?? "") }.sorted()
    }
    var waiting: [String] {
        (config?.entries ?? [:]).filter { $0.value.state == "pending" }.map { $0.key }.sorted()
    }
    func notice(_ text: String) { status = text }
    private func persist(_ rule: WatchedRule) throws {
        try FileManager.default.createDirectory(at: stateFile.deletingLastPathComponent(), withIntermediateDirectories: true)
        try JSONEncoder().encode(rule).write(to: stateFile, options: .atomic)
        config = rule
        revision += 1
    }
    func stopCurrent() {
        epoch += 1
        encoder.cancel()
    }
    func configure(source: URL, output: FolderOutput, custom: URL?, preset: FolderPreset,
                   startMinute: Int? = nil, endMinute: Int? = nil) async throws {
        guard !working && !savingRule else { throw ExportError.message("请先暂停自动队列并等待当前操作结束") }
        if startMinute != nil || endMinute != nil {
            guard let startMinute, let endMinute, (0..<1440).contains(startMinute), (0..<1440).contains(endMinute),
                  startMinute != endMinute else { throw ExportError.message("请选择不同的时段起止时间") }
        }
        stopCurrent()
        savingRule = true
        defer { savingRule = false }
        let token = epoch
        let fs = FileManager.default
        let desktop = fs.urls(for: .documentDirectory, in: .userDomainMask)[0]
        let target = output == .child ? source.appendingPathComponent("FrameShrink") :
            output == .documents ? desktop.appendingPathComponent("FrameShrink") : custom
        guard let target, canon(source) != canon(target) else { throw ExportError.message("请指定与监视目录不同的成品目录") }
        var entries = config?.entries ?? [:]
        if !enabled || sourceURL.map(canon) != canon(source) {
            let list = try await Task.detached { try inventory(source) }.value
            entries = list.mapValues { QueueEntry(stamp:$0, state:"baseline", since:Date()) }
        } else if let old = config, old.output != output || (output == .custom && customURL.map(canon) != custom.map(canon)) {
            guard !entries.values.contains(where: { $0.state == "pending" && $0.checksum != nil && $0.deliveryID == nil }) else {
                throw ExportError.message("有待核对的成品，请先完成当前队列再更换输出目录")
            }
        }
        try valid(token)
        let rule = try WatchedRule(source:bookmark(source), custom:output == .custom ? custom.map(bookmark) : nil, output:output,
                                   preset:preset, enabled:true, paused:false, entries:entries,
                                   startMinute:startMinute, endMinute:endMinute)
        stopCurrent()
        try persist(rule)
        status = "正在监视 " + source.lastPathComponent
    }
    func togglePause() throws {
        guard var rule = config else { return }
        rule.paused.toggle()
        stopCurrent()
        try persist(rule)
        status = rule.paused ? "自动队列已暂停" : "等待新视频"
    }
    func disable() throws {
        guard var rule = config else { return }
        rule.enabled = false
        stopCurrent()
        try persist(rule)
        status = "监视已关闭"
    }
    func retry() throws {
        guard !working else { return }
        guard var rule = config else { return }
        for name in Array(rule.entries.keys) where rule.entries[name]?.state == "failed" {
            rule.entries[name]?.state = "pending"
            rule.entries[name]?.failure = nil
        }
        try persist(rule)
    }
    private func canon(_ url: URL) -> String { url.resolvingSymlinksInPath().standardizedFileURL.path }
    private func valid(_ token: Int) throws {
        if token != epoch || Task.isCancelled { throw CancellationError() }
    }

    func tick(now: Date = Date()) async {
        guard !IOSUpgrade.shared.paused, !ticking, !savingRule, var rule = config, rule.enabled, !rule.paused else { return }
        ticking = true
        defer { ticking = false; working = false }
        let token = epoch
        var processing: String?
        do {
            let root = try resolve(rule.source)
            let list = try await Task.detached { try inventory(root) }.value
            try valid(token)
            var changed = false, ready = [String]()
            for (name, signature) in list {
                if let old = rule.entries[name], old.stamp == signature {
                    if old.state == "pending", now < old.since {
                        rule.entries[name]?.since = now; changed = true
                    } else if old.state == "pending", signature.size > 0, now.timeIntervalSince(old.since) >= settle {
                        ready.append(name)
                    }
                } else {
                    let prior = rule.entries[name]
                    let existing = prior?.state == "baseline" && prior?.stamp.created == signature.created
                    rule.entries[name] = QueueEntry(stamp:signature, state:existing ? "baseline" : "pending", since:now)
                    changed = true
                }
            }
            if changed { try persist(rule) }
            guard let name = ready.sorted().first, var entry = rule.entries[name] else {
                if status == "等待检查监视文件夹" { status = "等待新视频" }
                return
            }
            if let begin = rule.startMinute, let end = rule.endMinute {
                let clock = Calendar.current.dateComponents([.hour,.minute], from:now)
                let minute = (clock.hour ?? 0) * 60 + (clock.minute ?? 0)
                let inside = begin < end ? minute >= begin && minute < end : minute >= begin || minute < end
                if !inside { status = "等待允许启动的时间段"; return }
            }
            if entry.deliveryID == nil, let reason = QueuePolicy.waitReason() {
                status = reason
                return
            }
            processing = name
            status = "正在处理 " + name
            working = true
            let target: URL
            switch rule.output {
            case .child: target = root.appendingPathComponent("FrameShrink", isDirectory:true)
            case .documents: target = FileManager.default.urls(for:.documentDirectory,in:.userDomainMask)[0].appendingPathComponent("FrameShrink", isDirectory:true)
            case .custom:
                guard let custom = rule.custom else { throw ExportError.message("请重新授权成品目录") }
                target = try resolve(custom)
            }
            let rootScope = root.startAccessingSecurityScopedResource(), outScope = target.startAccessingSecurityScopedResource()
            defer {
                if rootScope { root.stopAccessingSecurityScopedResource() }
                if outScope { target.stopAccessingSecurityScopedResource() }
            }
            guard canon(target) != canon(root) else { throw ExportError.message("成品目录不能与监视目录相同") }
            let src = root.appendingPathComponent(name)
            let fs = FileManager.default
            if let saved = entry.outputName, let digest = entry.checksum {
                let existing = target.appendingPathComponent(saved)
                if fs.fileExists(atPath: existing.path) {
                    let matches = try await Task.detached { try readCoordinated(existing) { try checksum($0) == digest } }.value
                    try valid(token)
                    guard matches else { throw ExportError.message("预留文件名已有其他内容，原文件已保留") }
                    let id = entry.deliveryID
                    entry.deliveryID = nil
                    entry.state = "done"; rule.entries[name] = entry; try persist(rule)
                    if let id { try? store.release(id) }
                    status = "已恢复成品 " + saved
                    return
                }
            }
            let originalStamp = entry.stamp
            let product: URL, filename: String, digest: Data
            if let id = entry.deliveryID, let saved = entry.outputName, let expected = entry.checksum {
                status = "正在核对待保存的成品 " + saved
                let restored = try store.resolve(id)
                let retained = restored.1
                guard restored.0.name == saved, restored.0.automatic,
                      try await Task.detached(operation: { try checksum(retained) }).value == expected else {
                    throw ExportError.message("待保存成品的校验记录不符")
                }
                try valid(token)
                filename = saved
                digest = expected
                product = retained
            } else {
                let scratch = fs.temporaryDirectory.appendingPathComponent(UUID().uuidString)
                try fs.createDirectory(at:scratch,withIntermediateDirectories:true)
                defer { try? fs.removeItem(at:scratch); encoder.discard() }
                let local = scratch.appendingPathComponent(name)
                try await Task.detached {
                    try readCoordinated(src) { input in
                        guard try stamp(input) == originalStamp else { throw CancellationError() }
                        try FileManager.default.copyItem(at: input, to: local)
                        guard try stamp(input) == originalStamp else { throw CancellationError() }
                    }
                }.value
                try valid(token)
                if local.pathExtension.lowercased() != "mkv" {
                    let videoTracks = try await AVURLAsset(url:local).loadTracks(withMediaType:.video)
                    guard !videoTracks.isEmpty else {
                        throw ExportError.message("无法读取完整的视频轨道")
                    }
                }
                await encoder.process(local, cap:rule.preset.cap, allowConversion:rule.preset.conversion,
                                      edit:rule.preset.edit, manual: false,
                                      audio:AudioPolicy(rawValue: rule.preset.audioPolicy ?? "") ?? .copy,
                                      cpu:rule.preset.cpu ?? false,
                                      mkvAudio:MKVAudioEncoder(rawValue: rule.preset.mkvAudio ?? "") ?? .aac,
                                      movieAudio:MovieAudioEncoder(rawValue:rule.preset.movieAudio ?? "") ?? .aac,
                                      resume:rule.preset.resume == true)
                try valid(token)
                guard let encoded = encoder.product?.url else { throw ExportError.message(encoder.status) }
                digest = try await Task.detached { try checksum(encoded) }.value
                try valid(token)
                let basename = src.deletingPathExtension().lastPathComponent + "_processed"
                var candidate = basename + "." + encoded.pathExtension
                var index = 2
                while fs.fileExists(atPath:target.appendingPathComponent(candidate).path) {
                    candidate = basename + "_" + String(index) + "." + encoded.pathExtension
                    index += 1
                }
                filename = candidate
                let id = UUID()
                entry.outputName = filename
                entry.checksum = digest
                entry.resultBytes = try encoded.resourceValues(forKeys:[.fileSizeKey]).fileSize
                product = try store.retain(encoded, id:id, name:filename, automatic:true)
                entry.deliveryID = id
                rule.entries[name] = entry
                try persist(rule)
            }
            status = "已校验，正在保存 " + filename
            let final = target.appendingPathComponent(filename)
            let staging = target.appendingPathComponent(".frameshrink-" + UUID().uuidString + ".tmp")
            defer { try? fs.removeItem(at:staging) }
            try await Task.detached {
                // Coordinate creation through the existing parent. Coordinating a
                // nonexistent directory itself can stall external file providers.
                if !FileManager.default.fileExists(atPath:target.path) {
                    try writeCoordinated(target.deletingLastPathComponent()) { parent in
                        try FileManager.default.createDirectory(at:parent.appendingPathComponent(target.lastPathComponent),
                                                               withIntermediateDirectories:false)
                    }
                }
                try writeCoordinated(target) { dir in
                    let staged = dir.appendingPathComponent(staging.lastPathComponent)
                    try FileManager.default.copyItem(at:product,to:staged)
                    guard try checksum(staged) == digest else { throw ExportError.message("写入后的成品校验失败") }
                }
            }.value
            try valid(token)
            try await Task.detached {
                let unchanged = try readCoordinated(src) { try stamp($0) == originalStamp }
                guard unchanged else { throw CancellationError() }
                try writeCoordinated(target) { dir in
                    try FileManager.default.moveItem(at:dir.appendingPathComponent(staging.lastPathComponent),
                                                     to:dir.appendingPathComponent(final.lastPathComponent))
                }
            }.value
            let retained = entry.deliveryID
            entry.state = "done"
            entry.deliveryID = nil
            rule.entries[name] = entry
            try persist(rule)
            if let retained { try? store.release(retained) }
            status = "已保存 " + filename
        } catch {
            if token == epoch && !Task.isCancelled {
                if let name = processing, !(error is CancellationError) {
                    rule.entries[name]?.state = "failed"
                    let retained = rule.entries[name]?.deliveryID != nil
                    rule.entries[name]?.failure = (retained ? "已校验，等待保存 · " : "") + error.localizedDescription
                    try? persist(rule)
                }
                status = error is CancellationError ? "原视频有变化，等待录制结束" : error.localizedDescription
            }
        }
    }
}

struct FolderWatchView: View {
    @ObservedObject var model: FolderWatch
    let preset: FolderPreset?
    @State private var source: URL?
    @State private var custom: URL?
    @State private var output: FolderOutput = .child
    @State private var picking = false
    @State private var pickOutput = false
    @State private var saving = false
    @AppStorage("queue.onPower") private var onPower = false
    @AppStorage("queue.protect") private var protect = true
    @State private var limitHours = false
    @State private var begin = Date()
    @State private var end = Date()

    private func time(_ minute: Int) -> Date {
        Calendar.current.date(bySettingHour:minute/60,minute:minute%60,second:0,of:Date()) ?? Date()
    }
    private func minute(_ time: Date) -> Int {
        let parts = Calendar.current.dateComponents([.hour,.minute], from:time)
        return (parts.hour ?? 0)*60 + (parts.minute ?? 0)
    }

    var body: some View {
        Form {
            Section("监视目录") {
                Button(source?.lastPathComponent ?? "选择录制文件夹") {
                    pickOutput = false; picking = true
                }
                Picker("成品位置", selection:$output) {
                    ForEach(FolderOutput.allCases, id:\.self) { Text($0.rawValue).tag($0) }
                }
                if output == .custom {
                    Button(custom?.lastPathComponent ?? "选择成品文件夹") { pickOutput = true; picking = true }
                }
                Text("首次启用跳过目录中已有的文件。应用在前台时检查新增的 MKV、MP4、MOV 和 M4V，大小和修改时间稳定 30 秒后逐个处理。MKV 仅支持指定大小。").font(.footnote)
            }
            Section("自动处理预设") {
                if model.enabled { Text("已保存：" + model.presetLabel) }
                Text("主界面当前设置：" + (preset?.label ?? "请先输入有效参数"))
                Toggle("仅在充电或已充满时启动", isOn:$onPower)
                Toggle("发热、低电量或低电量模式下等待", isOn:$protect)
                Text("电量不足 20% 且未充电，或系统报告严重发热时暂缓启动。不会中断已经开始的任务，也不影响待保存成品。").font(.footnote)
                Toggle("限制新任务启动时段", isOn:$limitHours)
                if limitHours {
                    DatePicker("开始", selection:$begin, displayedComponents:.hourAndMinute)
                    DatePicker("结束", selection:$end, displayedComponents:.hourAndMinute)
                }
                Button(model.enabled ? "更新监视和处理预设" : "保存当前预设并启用") {
                    guard let source, let preset else { return }
                    saving = true
                    Task {
                        defer { saving = false }
                        do { try await model.configure(source:source, output:output, custom:custom, preset:preset,
                                                       startMinute:limitHours ? minute(begin) : nil,
                                                       endMinute:limitHours ? minute(end) : nil) }
                        catch { model.notice(error.localizedDescription) }
                    }
                }.disabled(source == nil || preset == nil || (output == .custom && custom == nil) || saving || model.working)
            }
            Section("队列") {
                Text(model.status)
                ForEach(model.waiting, id:\.self) { Text($0).font(.footnote) }
                if model.enabled {
                    Button(model.paused ? "继续自动队列" : "暂停自动队列") {
                        do { try model.togglePause() } catch { model.notice(error.localizedDescription) }
                    }
                    Button("关闭监视") {
                        do { try model.disable() } catch { model.notice(error.localizedDescription) }
                    }
                }
                if !model.failures.isEmpty {
                    ForEach(model.failures, id:\.self) { Text($0).font(.footnote) }
                    Button("重试失败任务（待保存项免重编）") {
                        do { try model.retry() } catch { model.notice(error.localizedDescription) }
                    }.disabled(model.working)
                }
            }
        }.navigationTitle("监视文件夹")
        .onAppear {
            source = model.sourceURL; output = model.savedOutput; custom = model.customURL
            limitHours = model.startMinute != nil; begin = time(model.startMinute ?? 1320); end = time(model.endMinute ?? 420)
        }
        .fileImporter(isPresented:$picking, allowedContentTypes:[.folder]) { result in
            switch result {
            case .success(let url): if pickOutput { custom = url } else { source = url }
            case .failure(let error): model.notice(error.localizedDescription)
            }
        }
    }
}
