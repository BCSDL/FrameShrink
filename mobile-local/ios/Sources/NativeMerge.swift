import Foundation

/// Synchronous native packet copy. Only a fresh file inside a private staging directory is accepted.
enum NativeMerge {
    private final class Listener {
        let notify: @Sendable (Int) -> Void
        var last = -1
        init(_ notify: @escaping @Sendable (Int) -> Void) { self.notify = notify }
    }

    static func run(_ sources: [URL], into output: URL, progress: @escaping @Sendable (Int) -> Void) throws {
        #if FSR_NATIVE_ENGINE
        let files = FileManager.default
        let ext = output.pathExtension.lowercased()
        guard sources.count >= 2, let count = Int32(exactly: sources.count),
              ["mp4", "mov", "m4v", "mkv", "webm"].contains(ext),
              output.isFileURL, !files.fileExists(atPath: output.path) else {
            throw ExportError.message("请添加至少两段相同封装的视频")
        }
        var access = [URL]()
        var paths = [UnsafePointer<CChar>?]()
        defer {
            for url in access { url.stopAccessingSecurityScopedResource() }
            for path in paths { if let path { free(UnsafeMutablePointer(mutating: path)) } }
        }
        for (index, url) in sources.enumerated() {
            try Task.checkCancellation()
            guard url.isFileURL, url.pathExtension.lowercased() == ext else {
                throw ExportError.message("第 \(index + 1) 段的封装扩展名与第一段不同")
            }
            if url.startAccessingSecurityScopedResource() { access.append(url) }
            let info = try url.resourceValues(forKeys: [.fileSizeKey, .isRegularFileKey])
            guard info.isRegularFile == true, (info.fileSize ?? 0) > 0,
                  let path = strdup(url.path) else {
                throw ExportError.message("无法读取第 \(index + 1) 段，请先将原片下载到本机")
            }
            paths.append(UnsafePointer(path))
        }
        var success = false
        defer { if !success { try? files.removeItem(at: output) } }
        var message = [CChar](repeating: 0, count: 1024)
        let result = withExtendedLifetime(Listener(progress)) { listener in
            let callback: FSSplitProgress = { context, percent in
                guard let context, !Task.isCancelled else { return 1 }
                let target = Unmanaged<Listener>.fromOpaque(context).takeUnretainedValue()
                if Int(percent) > target.last {
                    target.last = Int(percent)
                    target.notify(target.last)
                }
                return 0
            }
            return paths.withUnsafeBufferPointer { inputs in
                message.withUnsafeMutableBufferPointer { buffer in
                    fs_merge(inputs.baseAddress, count, output.path, callback,
                             Unmanaged.passUnretained(listener).toOpaque(), buffer.baseAddress, Int32(buffer.count))
                }
            }
        }
        try Task.checkCancellation()
        guard result == 0 else {
            let reason = String(cString: message)
            throw ExportError.message(reason.isEmpty ? "规格不一致或无法安全合并" : reason)
        }
        let info = try output.resourceValues(forKeys: [.fileSizeKey, .isRegularFileKey])
        guard info.isRegularFile == true, (info.fileSize ?? 0) > 0 else {
            throw ExportError.message("合并成品不完整")
        }
        success = true
        #else
        throw ExportError.message("当前安装包缺少合并引擎")
        #endif
    }
}
