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

    static func renderAudio(input: URL, track: Int, mkv: Bool, output: URL, encoder: MKVAudioEncoder,
                            sampleRate: Int, channels: Int, bitrate: Int, movie: MovieAudioEncoder? = nil) throws -> (samples: Int64, skip: Int) {
        try Task.checkCancellation()
        #if FSR_NATIVE_ENGINE
        guard !mkv || movie == nil, input.isFileURL, output.isFileURL, input != output, output.pathExtension == "m4a",
              let index = Int32(exactly: track), let rate = Int32(exactly: sampleRate),
              let count = Int32(exactly: channels), let bps = Int32(exactly: bitrate),
              !FileManager.default.fileExists(atPath: output.path) else {
            throw ExportError.message("无效的音轨参数或临时文件已存在")
        }
        var committed = false
        defer { if !committed { try? FileManager.default.removeItem(at: output) } }
        var samples: Int64 = 0, skip: Int32 = 0
        var message = [CChar](repeating: 0, count: 768)
        let result = message.withUnsafeMutableBufferPointer { buffer in
            fs_native_audio(input.path, mkv ? 1 : 0, index, output.path, movie?.name ?? encoder.name, rate, count, bps,
                            &samples, &skip, { Task.isCancelled ? 1 : 0 }, buffer.baseAddress!, Int32(buffer.count))
        }
        try Task.checkCancellation()
        guard result == 0, samples > 0, (movie?.lossless == true ? skip == 0 : skip > 0), skip <= 8192 else {
            let detail = String(cString: message)
            throw ExportError.message(detail.isEmpty ? "原生 CPU 音频编码失败" : detail)
        }
        committed = true
        return (samples, Int(skip))
        #else
        throw ExportError.message("此版本未内置原生 FFmpeg 引擎")
        #endif
    }

    @discardableResult
    static func encode(input: URL, output: URL, rate: Int, tenBit: Bool, hevc: Bool, movie: Bool = false,
                       movieFPS: Double = 0, movieSeconds: Double = 0, progress: @escaping @Sendable (Int, Double) -> Void) async throws -> StaticHDR {
        try Task.checkCancellation()
        #if FSR_NATIVE_ENGINE
        let staged = input.lastPathComponent == "video.mp4" &&
            input.deletingLastPathComponent() == output.deletingLastPathComponent()
        guard !tenBit || hevc, let bps = Int32(exactly: rate), bps > 0,
              input.isFileURL, output.isFileURL, input != output,
              movie ? ["mp4", "m4v", "mov"].contains(input.pathExtension.lowercased()) : staged,
              output.lastPathComponent == "native.mp4",
              !FileManager.default.fileExists(atPath: output.path) else {
            throw ExportError.message("原生 CPU 引擎需要本地 H.264 或 HEVC 视频和新的临时输出文件")
        }
        var committed = false
        defer { if !committed { try? FileManager.default.removeItem(at: output) } }
        var message = [CChar](repeating: 0, count: 768)
        var hdr = [UInt8](repeating: 0, count: 29)
        // No detached task. The C callback runs synchronously on this task and
        // observes cancellation during decode, encode and encoder draining.
        let result = withExtendedLifetime(Reporter(progress)) { reporter in
            message.withUnsafeMutableBufferPointer { buffer in
                fs_native_encode_part(input.path, output.path, bps, { context, frames, seconds in
                    guard let context, !Task.isCancelled else { return 1 }
                    let object = Unmanaged<Reporter>.fromOpaque(context).takeUnretainedValue()
                    object.update(Int(frames), seconds: seconds)
                    return 0
                }, Unmanaged.passUnretained(reporter).toOpaque(), &hdr, buffer.baseAddress!, Int32(buffer.count), movieFPS, movieSeconds)
            }
        }
        try Task.checkCancellation()
        guard result == 0 else {
            let detail = String(cString: message)
            throw ExportError.message(detail.isEmpty ? "原生 CPU 编码失败" : detail)
        }
        var metadata = StaticHDR()
        if hdr[0] & 1 != 0 { try metadata.add("mdcv", Data(hdr[1..<25])) }
        if hdr[0] & 2 != 0 { try metadata.add("clli", Data(hdr[25..<29])) }
        committed = true
        return metadata
        #else
        throw ExportError.message("此版本未内置原生 FFmpeg 引擎")
        #endif
    }
}
