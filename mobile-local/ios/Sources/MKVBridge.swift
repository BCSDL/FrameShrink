import Foundation

enum MKVBridge {
    private static func check(_ action: (UnsafeMutablePointer<CChar>, Int32) -> Int32) throws {
        try Task.checkCancellation()
        var message = [CChar](repeating: 0, count: 768)
        let result = message.withUnsafeMutableBufferPointer { action($0.baseAddress!, Int32($0.count)) }
        try Task.checkCancellation()
        guard result == 0 else {
            let text = String(cString: message)
            throw ExportError.message(text.isEmpty ? "该 MKV 格式不支持，无法安全保留原轨道" : text)
        }
    }

    static func pcm(_ source: URL, _ folder: URL, _ index: Int) throws {
        try check { fs_pcm(source.path, folder.path, Int32(index), $0, $1) }
    }

    static func extract(_ source: URL, folder: URL) throws {
        try check { fs_extract(source.path, folder.path, $0, $1) }
    }

    static func run(_ source: URL, output: URL, cap: Int64, policy: AudioPolicy, cpu: Bool, audioEncoder: MKVAudioEncoder = .aac,
                    checkpoint: URL? = nil, progress: @escaping VideoCompression.Progress) async throws -> VideoCompression.Result {
        let files = FileManager.default
        let work = output.deletingLastPathComponent().appendingPathComponent(UUID().uuidString, isDirectory: true)
        try files.createDirectory(at: work, withIntermediateDirectories: false)
        defer { try? files.removeItem(at: work) }
        let movie = work.appendingPathComponent("video.mp4")
        let encoded = work.appendingPathComponent("encoded.mp4")
        progress(0, 1, 0)
        try extract(source, folder: work)
        let retained = try await AudioStrategy.prepareMKV(source: source, folder: work, cap: cap, policy: policy,
                                                          allowSystemAudio: !cpu, encoder: cpu ? audioEncoder : .aac)
        let table = try MovieTimeline.retainedBytes(movie)
        guard retained < cap - 4096, table < Int64.max - cap else {
            throw ExportError.message("大小上限无法容纳保留的音轨和视频，请提高上限或更改音频策略")
        }
        // The encoder works on the isolated video, so give it back its own
        // table cost. Only the finished Matroska file decides acceptance.
        let space = cap - retained
        var videoCap = space + table
        var history: [VideoCompression.Attempt] = []
        for _ in 0..<3 {
            try Task.checkCancellation()
            let started = ContinuousClock.now
            let previous = history.count
            let result = try await VideoCompression.run(movie, output: encoded, cap: videoCap, cpu: cpu,
                                                        mkvVideo: true, maxAttempts: 1, checkpoint: checkpoint) { p, pass, frames in
                progress(0.04 + 0.90 * p, previous + pass, frames)
            }
            guard let video = result.history.first else { throw ExportError.message("未能确认视频编码结果") }
            let attempts = previous + 1
            progress(0.94, attempts, result.frames)
            try check { fs_remux(source.path, work.path, encoded.path, output.path, $0, $1) }
            var fresh = output
            fresh.removeAllCachedResourceValues()
            guard let bytes = try fresh.resourceValues(forKeys: [.fileSizeKey]).fileSize, bytes > 0 else {
                throw ExportError.message("MKV 成品写入失败")
            }
            history.append(.init(videoBudget: video.videoBudget, bytes: bytes, since: started))
            if Int64(bytes) < cap {
                try AudioStrategy.verifyMKV(output, source: source, folder: work, cap: cap, policy: policy)
                progress(1, attempts, result.frames)
                return .init(hardware: result.hardware, encoder: result.encoder, frames: result.frames, history: history)
            }
            try files.removeItem(at: output)
            try files.removeItem(at: encoded)
            // Correct the measured overshoot relative to the video payload.
            // Subtracting it directly can exhaust the remaining budget when
            // a very short clip overshoots by more than its own allocation.
            let ratio = Double(space - 1) / Double(Int64(bytes) - retained)
            let reduced = Int64(Double(videoCap - table) * min(0.98, ratio * 0.98))
            videoCap = table + reduced
            guard attempts < 3, videoCap > table + 4096 else { break }
        }
        throw ExportError.message("在当前音轨和画面规格下无法满足上限，未交付超限文件")
    }
}
