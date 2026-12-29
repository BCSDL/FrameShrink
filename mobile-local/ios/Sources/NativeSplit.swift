import Foundation

enum NativeSplit {
    private final class Listener {
        private let notify: @Sendable (Int) -> Void
        private var last = -1
        // The native callback is synchronous and serial, including cancellation polls.
        func update(_ value: Int) {
            guard value > last else { return }
            last = value
            notify(value)
        }
        init(_ update: @escaping @Sendable (Int) -> Void) { self.notify = update }
    }

    /// Creates only a new, private directory. The caller publishes it after verification.
    static func run(_ source: URL, into directory: URL, bytes: Int64, micros: Int64, checkpoint: URL? = nil,
                    progress: @escaping @Sendable (Int) -> Void) throws -> Int {
        #if FSR_NATIVE_ENGINE
        let ext = source.pathExtension.lowercased()
        let meta = try source.resourceValues(forKeys: [.fileSizeKey, .isRegularFileKey])
        guard source.isFileURL, directory.isFileURL, meta.isRegularFile == true,
              ["mp4","m4v","mov","webm","mkv"].contains(ext), let size = meta.fileSize, size > 0,
              bytes >= 0, micros >= 0, bytes > 0 || micros > 0, bytes < Int64(size) else {
            throw ExportError.message("请指定有效的时长或小于原片的单段大小，并选择受支持的视频")
        }
        try Task.checkCancellation()
        let files = FileManager.default
        try files.createDirectory(at: directory, withIntermediateDirectories: false)
        var success = false
        defer { if !success { try? files.removeItem(at: directory) } }
        var message = [CChar](repeating: 0, count: 768)
        if let checkpoint {
            try files.createDirectory(at: checkpoint, withIntermediateDirectories: true)
        }
        let count = withExtendedLifetime(Listener(progress)) { listener in
            message.withUnsafeMutableBufferPointer { buffer -> Int32 in
                let callback: FSSplitProgress = { context, percent in
                    guard let context, !Task.isCancelled else { return 1 }
                    Unmanaged<Listener>.fromOpaque(context).takeUnretainedValue().update(Int(percent))
                    return 0
                }
                let pointer = Unmanaged.passUnretained(listener).toOpaque()
                if let checkpoint {
                    return fs_split_resume(source.path, directory.path, checkpoint.path, bytes, micros,
                                           callback, pointer, buffer.baseAddress, Int32(buffer.count))
                }
                return fs_split(source.path, directory.path, bytes, micros, callback, pointer, buffer.baseAddress, Int32(buffer.count))
            }
        }
        try Task.checkCancellation()
        guard count > 0 else {
            let text = String(cString: message)
            throw ExportError.message(text.isEmpty ? "无法按给定上限安全拆分" : text)
        }
        guard try files.contentsOfDirectory(atPath: directory.path).count == Int(count) else {
            throw ExportError.message("拆分数量不符")
        }
        for i in 1...Int(count) {
            try Task.checkCancellation()
            let name = String(format: "part-%05d.", Int32(i)) + ext
            let part = directory.appendingPathComponent(name)
            let info = try part.resourceValues(forKeys: [.fileSizeKey, .isRegularFileKey])
            guard info.isRegularFile == true, let n = info.fileSize, n > 0, bytes == 0 || Int64(n) < bytes else {
                throw ExportError.message("分段缺失或超过指定大小")
            }
        }
        success = true
        return Int(count)
        #else
        throw ExportError.message("当前安装包缺少拆分引擎")
        #endif
    }
}
