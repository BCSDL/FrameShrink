import AVFoundation
import CryptoKit
import UIKit

/// Local developer fixture only. Never process user documents or arbitrary URLs
/// by looking at launch arguments. The test fixture lives in the app's private cache.
@MainActor
final class DeviceTrial: ObservableObject {
    static let cap: Int64 = 128 * 1024 * 1024
    static let digest = "52017d6d418bb74004d27639a094e5ece9af249af852709541e201720fa49912"
    static let inputBytes = 363_097_953
    @Published private(set) var ready = false
    @Published private(set) var running = false
    @Published private(set) var message = "同一段 3 分钟样片压缩两次，第二次开始后请锁屏。"
    private let worker = Exporter()
    private struct Plan: Decodable {
        let sha256: String
        let bytes: Int
        let cap: Int64
        var nativeCPU: Bool? = nil
        var splitBytes: Int64? = nil
        var splitMicros: Int64? = nil
    }
    private let arguments = ProcessInfo.processInfo.arguments
    private var testNativeCPU: Bool {
        arguments.contains("--frameshrink-obs-trial") && arguments.contains("--frameshrink-native-cpu")
    }
    @Published private(set) var obs = false
    private var lockOnly: Bool { obs || arguments.contains("--frameshrink-hdr-trial") }
    private var cache: URL { FileManager.default.urls(for: .cachesDirectory, in: .userDomainMask)[0] }
    var startTitle: String { obs ? "开始 OBS 六轨锁屏测试" : "开始亮屏与锁屏对照" }
    var sectionTitle: String { lockOnly ? "真机测试 · HDR 锁屏" : "真机测试 · 1080p60 · 128 MiB" }
    private var root: URL {
        cache
            .appendingPathComponent(obs ? "FrameShrink-OBS-211" : (lockOnly ? "FrameShrink-HDR-210" : "FrameShrink-Trial-209"), isDirectory: true)
    }
    private var clip: URL { root.appendingPathComponent(obs ? "input.mkv" : "input.mp4") }
    private var job: Task<Void, Never>?
    private var attempted = false
    private var began = ContinuousClock.now
    private var report: FileHandle?
    private var phase = "prepare"

    func refresh() {
        guard !running else { return }
        // A paired host can stage this one fixture without mounting a developer
        // image. Merely opening the app must never start the export.
        let explicitOBS = arguments.contains("--frameshrink-obs-trial")
        let explicitOther = arguments.contains("--frameshrink-hdr-trial") || arguments.contains("--frameshrink-trial")
        let staged = cache.appendingPathComponent("FrameShrink-OBS-211/plan.json")
        let useOBS = explicitOBS || (!explicitOther && FileManager.default.fileExists(atPath: staged.path))
        if obs != useOBS {
            obs = useOBS
            message = useOBS ? "开始后，看到压缩进度再锁屏。完成前请保持帧度在后台。" :
                "同一段 3 分钟样片压缩两次，第二次开始后请锁屏。"
        }
        let hasInput = lockOnly ? FileManager.default.fileExists(atPath: root.appendingPathComponent("plan.json").path)
            : (try? clip.resourceValues(forKeys: [.fileSizeKey]).fileSize) == Self.inputBytes
        let present = hasInput &&
            !FileManager.default.fileExists(atPath: root.appendingPathComponent("events.jsonl").path)
        if ready != present { ready = present }
        if ready, !attempted, explicitOBS || explicitOther {
            attempted = true
            Task { await run() }
        }
    }

    func stop() {
        job?.cancel()
        worker.cancel()
    }

    func run() async {
        guard ready, !running, !IOSUpgrade.shared.paused else { return }
        running = true
        attempted = true
        let task = Task { await self.perform() }
        job = task
        await task.value
        job = nil
        running = false
    }

    private func seconds() -> Double {
        let time = began.duration(to: .now).components
        return Double(time.seconds) + Double(time.attoseconds) / 1e18
    }

    private func log(_ event: String, _ values: [String: Any] = [:]) {
        var row = values
        row["event"] = event
        row["phase"] = phase
        row["time"] = Date().timeIntervalSince1970
        row["seconds"] = seconds()
        row["background"] = UIApplication.shared.applicationState == .background
        row["protectedUnavailable"] = !UIApplication.shared.isProtectedDataAvailable
        row["thermal"] = ProcessInfo.processInfo.thermalState.rawValue
        guard var data = try? JSONSerialization.data(withJSONObject: row) else { return }
        data.append(10)
        do { try report?.write(contentsOf: data) }
        catch { message = "测试记录写入失败"; stop() }
    }

    private func perform() async {
        let file = root.appendingPathComponent("events.jsonl")
        let fm = FileManager.default
        let oldIdle = UIApplication.shared.isIdleTimerDisabled
        defer {
            UIApplication.shared.isIdleTimerDisabled = oldIdle
            try? report?.close()
            report = nil
            worker.onExportProgress = nil
            worker.backgroundProgressScale = 1
            worker.discard()
            // Keep the final locked export alive through the move and log close.
            worker.finishBackground(success: phase == "done" && !Task.isCancelled)
        }
        do {
            guard !fm.fileExists(atPath: file.path), fm.createFile(atPath: file.path, contents: nil) else {
                throw ExportError.message("已有测试记录，请先由测试端回收")
            }
            report = try FileHandle(forWritingTo: file)
            began = .now
            phase = "prepare"
            message = "正在核对测试样片"
            let input = clip
            var plan = Plan(sha256: Self.digest, bytes: Self.inputBytes, cap: Self.cap)
            if lockOnly {
                let manifest = root.appendingPathComponent("plan.json")
                let keys: Set<URLResourceKey> = [.fileSizeKey, .isRegularFileKey, .isSymbolicLinkKey]
                let fileInfo = try manifest.resourceValues(forKeys: keys)
                let mediaInfo = try input.resourceValues(forKeys: keys)
                guard fileInfo.isRegularFile == true, fileInfo.isSymbolicLink != true,
                      (fileInfo.fileSize ?? 4097) <= 4096, mediaInfo.isRegularFile == true,
                      mediaInfo.isSymbolicLink != true else { throw ExportError.message("测试目录无效") }
                plan = try JSONDecoder().decode(Plan.self, from: Data(contentsOf: manifest))
                guard plan.bytes == mediaInfo.fileSize, plan.cap > 0, plan.cap < plan.bytes,
                      plan.sha256.count == 64 else { throw ExportError.message("HDR 测试参数无效") }
            }
            let checksum = try await Task.detached {
                let file = try FileHandle(forReadingFrom: input)
                defer { try? file.close() }
                var hash = SHA256()
                while let data = try file.read(upToCount: 1_048_576), !data.isEmpty { hash.update(data: data) }
                return hash.finalize().map { String(format: "%02x", $0) }.joined()
            }.value
            guard checksum == plan.sha256 else { throw ExportError.message("样片 SHA-256 不匹配") }
            log("verified", ["sha256": checksum, "bytes": plan.bytes, "cap": plan.cap])
            try Task.checkCancellation()
            if lockOnly {
                let split = obs && (plan.splitBytes != nil || plan.splitMicros != nil)
                if split { worker.backgroundProgressScale = 0.75 }
                let result = try await export("lock", cap: plan.cap,
                                              nativeCPU: obs && (plan.nativeCPU ?? testNativeCPU))
                if split {
                    try Task.checkCancellation()
                    try worker.checkCancellation()
                    phase = "split"
                    let bytes = plan.splitBytes ?? 0, micros = plan.splitMicros ?? 0
                    let directory = root.appendingPathComponent("parts", isDirectory: true)
                    log("splitStarted", ["cap": bytes, "micros": micros])
                    let start = seconds()
                    let progress: @Sendable (Int) -> Void = { [weak self] value in
                        Task { @MainActor [weak self] in
                            guard let self, self.phase == "split" else { return }
                            self.message = "正在拆分与校验 · \(value)%"
                            ContinuedExport.shared.update(0.75 + Double(value) / 400, attempt: max(1, self.worker.attempt))
                        }
                    }
                    let task = Task.detached {
                        try NativeSplit.run(input, into: directory, bytes: bytes, micros: micros, progress: progress)
                    }
                    worker.cancelTimeline = { task.cancel() }
                    defer { worker.cancelTimeline = nil }
                    let count = try await withTaskCancellationHandler(operation: { try await task.value },
                                                                      onCancel: { task.cancel() })
                    try Task.checkCancellation()
                    log("splitCompleted", ["count": count, "elapsed": seconds() - start])
                }
                phase = "done"
                log("finished")
                message = "锁屏压缩测试 · " + result
                return
            }
            UIApplication.shared.isIdleTimerDisabled = true
            phase = "videotoolbox"
            message = "正在验证独立 H.264 硬编会话"
            do {
                let test = try await HardwareTrial.run(input, bps: 5_750_000)
                log("encoded", ["frames": test.frames, "bytes": test.bytes, "elapsed": test.seconds,
                                "hardware": test.hardware == true, "required": test.required])
            } catch {
                log("hardwareError", ["error": error.localizedDescription])
            }
            try Task.checkCancellation()
            let first = try await export("foreground", cap: Self.cap)
            try Task.checkCancellation()
            phase = "wait"
            log("wait")
            message = "亮屏测试 \(first)。5 秒后开始第二次，看到「请锁屏」再按电源键。"
            try await Task.sleep(nanoseconds: 5_000_000_000)
            UIApplication.shared.isIdleTimerDisabled = oldIdle
            let second = try await export("lock", cap: Self.cap)
            phase = "done"
            log("finished")
            message = "亮屏 \(first) · 第二次 \(second)。锁屏状态以记录为准。"
        } catch {
            log("stopped", ["error": error.localizedDescription])
            message = Task.isCancelled ? "测试已停止" : error.localizedDescription
        }
    }

    private func export(_ name: String, cap: Int64, nativeCPU: Bool = false) async throws -> String {
        phase = name
        let prefix = lockOnly ? "HDR · 有进度后请锁屏" : (name == "lock" ? "第二次 · 请锁屏" : "第一次 · 请保持亮屏")
        let output = root.appendingPathComponent(name + "." + clip.pathExtension)
        guard !FileManager.default.fileExists(atPath: output.path) else {
            throw ExportError.message("本次测试输出已存在")
        }
        worker.onExportProgress = { [weak self] p in
            guard let self else { return }
            let state = self.worker.backgroundMode == "continued" ? "可锁屏" : "建议保持前台"
            self.message = "\(prefix) · \(Int(p * 100))% · \(self.worker.processedFrames) 帧 · \(state)"
            self.log("progress", ["progress": p, "attempt": self.worker.attempt,
                                   "frames": self.worker.processedFrames,
                                   "backgroundMode": self.worker.backgroundMode])
        }
        defer { worker.onExportProgress = nil; worker.discard() }
        message = prefix
        began = .now
        if nativeCPU && !NativeEngine.available {
            throw ExportError.message("当前安装包未包含原生 CPU 引擎")
        }
        log("start", ["nativeCPU": nativeCPU])
        await worker.process(clip, cap: cap, allowConversion: false, cpu: nativeCPU,
                             deferBackgroundFinish: name == "lock")
        let elapsed = seconds()
        try Task.checkCancellation()
        guard let product = worker.product, let result = worker.encoding else {
            log("failed", ["error": worker.status, "elapsed": elapsed, "backgroundMode": worker.backgroundMode])
            throw ExportError.message(worker.status)
        }
        if nativeCPU && (result.hardware || result.encoder != VideoCompression.nativeEncoder) {
            throw ExportError.message("测试未使用指定的原生 CPU 编解码器")
        }
        let bytes = try product.url.resourceValues(forKeys: [.fileSizeKey]).fileSize ?? 0
        try FileManager.default.moveItem(at: product.url, to: output)
        let passes: [[String: Any]] = result.history.map {
            ["videoBudget": $0.videoBudget, "bytes": $0.bytes, "seconds": $0.seconds]
        }
        log("completed", ["passes": passes, "bytes": bytes, "elapsed": elapsed, "hardware": result.hardware, "encoder": result.encoder,
                          "attempts": result.attempts, "codedFrames": result.frames, "backgroundMode": worker.backgroundMode])
        return String(format: "%.2f 秒，%.2f MiB", elapsed, Double(bytes) / 1048576)
    }
}
