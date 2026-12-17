import Foundation

/// Device packages and simulator checks link the GPL-licensed codec stack.
enum NativeEngine {
    #if FSR_NATIVE_ENGINE
    static let available = true

    private final class Reporter {
        let progress: @Sendable (Int, Double) -> Void
        private var lastFrame = 0
        private var deadline = ContinuousClock.now
        init(_ progress: @escaping @Sendable (Int, Double) -> Void) { self.progress = progress }

        func update(_ frames: Int, seconds: Double) {
            let now = ContinuousClock.now
            guard frames > lastFrame, now >= deadline else { return }
            lastFrame = frames
            deadline = now.advanced(by: .milliseconds(200))
            progress(frames, seconds)
        }
    }
    #else
    static let available = false
    #endif

    static func encode(input: URL, output: URL, rate: Int, tenBit: Bool, hevc: Bool,
                       progress: @escaping @Sendable (Int, Double) -> Void) async throws {
        try Task.checkCancellation()
        #if FSR_NATIVE_ENGINE
        guard tenBit, hevc, let bps = Int32(exactly: rate), bps > 0,
              input.isFileURL, output.isFileURL, input.lastPathComponent == "video.mp4",
              output.lastPathComponent == "native.mp4",
              input.deletingLastPathComponent() == output.deletingLastPathComponent(),
              !FileManager.default.fileExists(atPath: output.path) else {
            throw ExportError.message("原生 CPU 引擎仅接受提取出的 HEVC Main 10 视频和新的临时输出文件")
        }
        var committed = false
        defer { if !committed { try? FileManager.default.removeItem(at: output) } }
        var message = [CChar](repeating: 0, count: 768)
        // No detached task. The C callback runs synchronously on this task and
        // observes cancellation during decode, encode and encoder draining.
        let result = withExtendedLifetime(Reporter(progress)) { reporter in
            message.withUnsafeMutableBufferPointer { buffer in
                fs_native_encode(input.path, output.path, bps, { context, frames, seconds in
                    guard let context, !Task.isCancelled else { return 1 }
                    let object = Unmanaged<Reporter>.fromOpaque(context).takeUnretainedValue()
                    object.update(Int(frames), seconds: seconds)
                    return 0
                }, Unmanaged.passUnretained(reporter).toOpaque(), buffer.baseAddress!, Int32(buffer.count))
            }
        }
        try Task.checkCancellation()
        guard result == 0 else {
            let detail = String(cString: message)
            throw ExportError.message(detail.isEmpty ? "原生 CPU 编码失败" : detail)
        }
        committed = true
        #else
        throw ExportError.message("此版本未内置原生 FFmpeg 引擎")
        #endif
    }
}
