import Foundation
import CryptoKit

/// Keys only group related runs. Reuse is conditional on both the entire
/// source slice and the entire encoded result matching their saved hashes.
enum ResumeStore {
    static var root: URL {
        FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask)[0]
            .appendingPathComponent("FrameShrinkResume", isDirectory:true)
    }

    static func directory(_ source: URL, settings: String, base: URL = root) throws -> URL {
        let info = try source.resourceValues(forKeys:[.fileSizeKey, .contentModificationDateKey])
        // Changing the app version does not change this checkpoint schema.
        // The 214/215 development builds used the app build as a namespace.
        func location(_ namespace: String) throws -> URL {
            let key = [source.lastPathComponent, String(info.fileSize ?? 0),
                       String(info.contentModificationDate?.timeIntervalSince1970 ?? 0), namespace, settings]
            let hash = SHA256.hash(data:try JSONEncoder().encode(key)).map { String(format:"%02x",$0) }.joined()
            return base.appendingPathComponent(hash, isDirectory:true)
        }
        var folder = try location("media-v1")
        let fs = FileManager.default
        if !fs.fileExists(atPath:folder.path) {
            for build in ["215", "214"] {
                let prior = try location(build)
                guard fs.fileExists(atPath:prior.path) else { continue }
                let props = try prior.resourceValues(forKeys:[.isSymbolicLinkKey,.isDirectoryKey])
                guard props.isSymbolicLink != true, props.isDirectory == true else {
                    throw ExportError.message("无法确认旧版续作目录")
                }
                // Keep the previous directory in place until final delivery.
                folder = prior
                break
            }
        }
        try FileManager.default.createDirectory(at:folder, withIntermediateDirectories:true)
        var flags = URLResourceValues()
        flags.isExcludedFromBackup = true
        try folder.setResourceValues(flags)
        return folder
    }

    static func clear() throws {
        let fs = FileManager.default
        guard fs.fileExists(atPath:root.path) else { return }
        guard try root.resourceValues(forKeys:[.isSymbolicLinkKey]).isSymbolicLink != true else {
            throw ExportError.message("无法确认续作目录")
        }
        for folder in try fs.contentsOfDirectory(at:root,includingPropertiesForKeys:nil) {
            let key = folder.lastPathComponent
            guard key.count == 64, key.allSatisfy({ $0.isHexDigit }) else { continue }
            try fs.removeItem(at:folder)
        }
    }

    static func digest(_ file: URL) throws -> Data {
        let handle = try FileHandle(forReadingFrom:file)
        defer { try? handle.close() }
        var hash = SHA256()
        while let block = try handle.read(upToCount:1_048_576), !block.isEmpty {
            try Task.checkCancellation()
            hash.update(data:block)
        }
        return Data(hash.finalize())
    }

    struct Record: Codable {
        let source: Data
        let encoded: Data
        let frames: Int
        let hardware: Bool
        let hdr: [String:Data]
    }

    struct Segment {
        let url: URL
        private let receipt: URL
        private let fingerprint: Data
        private let frames: Int

        init(folder: URL, input: URL, budget: Int64, start: Int64, frames: Int) throws {
            let name = String(budget) + "-" + String(start)
            url = folder.appendingPathComponent(name + ".mp4")
            receipt = folder.appendingPathComponent(name + ".json")
            fingerprint = try digest(input)
            self.frames = frames
        }

        func resume() throws -> Record? {
            guard let data = try? Data(contentsOf:receipt), let record = try? JSONDecoder().decode(Record.self,from:data),
                  record.frames == frames, record.source == fingerprint,
                  FileManager.default.fileExists(atPath:url.path), try digest(url) == record.encoded else { return nil }
            return record
        }

        func save(_ file: URL, hardware: Bool, hdr: StaticHDR) throws -> Record {
            let record = Record(source:fingerprint, encoded:try digest(file), frames:frames, hardware:hardware, hdr:hdr.values)
            let fs = FileManager.default
            if fs.fileExists(atPath:receipt.path) { try fs.removeItem(at:receipt) }
            if fs.fileExists(atPath:url.path) { try fs.removeItem(at:url) }
            try fs.moveItem(at:file,to:url)
            try JSONEncoder().encode(record).write(to:receipt,options:.atomic)
            return record
        }
    }
}
