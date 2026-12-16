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
    private let root = FileManager.default.urls(for: .cachesDirectory, in: .userDomainMask)[0]
        .appendingPathComponent("FrameShrink-Trial-209", isDirectory: true)
    private var clip: URL { root.appendingPathComponent("input.mp4") }
    private var job: Task<Void, Never>?
    private var attempted = false
    private var began = ContinuousClock.now
    private var report: FileHandle?
    private var phase = "prepare"

    func refresh() {
        guard !running else { return }
        let present = (try? clip.resourceValues(forKeys: [.fileSizeKey]).fileSize) == Self.inputBytes &&
            !FileManager.default.fileExists(atPath: root.appendingPathComponent("events.jsonl").path)
        if ready != present { ready = present }
        if ready, !attempted, ProcessInfo.processInfo.arguments.contains("--frameshrink-trial") {
            attempted = true
            Task { await run() }
        }
    }

    func stop() {
        job?.cancel()
        worker.cancel()
    }

    func run() async {
        guard ready, !running else { return }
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
            worker.discard()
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
            let checksum = try await Task.detached {
                let file = try FileHandle(forReadingFrom: input)
                defer { try? file.close() }
                var hash = SHA256()
                while let data = try file.read(upToCount: 1_048_576), !data.isEmpty { hash.update(data: data) }
                return hash.finalize().map { String(format: "%02x", $0) }.joined()
            }.value
            guard checksum == Self.digest else { throw ExportError.message("样片 SHA-256 不匹配") }
            log("verified", ["sha256": checksum, "bytes": Self.inputBytes, "cap": Self.cap])
            try Task.checkCancellation()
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
            let first = try await export("foreground")
            try Task.checkCancellation()
            phase = "wait"
            log("wait")
            message = "亮屏测试 \(first)。5 秒后开始第二次，看到「请锁屏」再按电源键。"
            try await Task.sleep(nanoseconds: 5_000_000_000)
            UIApplication.shared.isIdleTimerDisabled = oldIdle
            let second = try await export("lock")
            phase = "done"
            log("finished")
            message = "亮屏 \(first) · 第二次 \(second)。锁屏状态以记录为准。"
        } catch {
            log("stopped", ["error": error.localizedDescription])
            message = Task.isCancelled ? "测试已停止" : error.localizedDescription
        }
    }

    private func export(_ name: String) async throws -> String {
        phase = name
        let prefix = name == "lock" ? "第二次 · 请锁屏" : "第一次 · 请保持亮屏"
        let output = root.appendingPathComponent(name + ".mp4")
        guard !FileManager.default.fileExists(atPath: output.path) else {
            throw ExportError.message("本次测试输出已存在")
        }
        worker.onExportProgress = { [weak self] p in
            guard let self else { return }
            self.message = "\(prefix) · \(Int(p * 100))%"
            self.log("progress", ["progress": p, "attempt": self.worker.attempt,
                                   "backgroundMode": self.worker.backgroundMode])
        }
        defer { worker.onExportProgress = nil; worker.discard() }
        message = prefix
        began = .now
        log("start")
        await worker.process(clip, cap: Self.cap, allowConversion: false)
        let elapsed = seconds()
        try Task.checkCancellation()
        guard let product = worker.product, let result = worker.encoding else {
            log("failed", ["error": worker.status, "elapsed": elapsed, "backgroundMode": worker.backgroundMode])
            return worker.status
        }
        let bytes = try product.url.resourceValues(forKeys: [.fileSizeKey]).fileSize ?? 0
        try FileManager.default.moveItem(at: product.url, to: output)
        log("completed", ["bytes": bytes, "elapsed": elapsed, "hardware": result.hardware, "encoder": result.encoder,
                          "attempts": result.attempts, "codedFrames": result.frames, "backgroundMode": worker.backgroundMode])
        return String(format: "%.2f 秒，%.2f MiB", elapsed, Double(bytes) / 1048576)
    }
}
