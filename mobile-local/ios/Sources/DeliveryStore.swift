import Foundation

/// Application Support is private, survives process death and is not evicted as temporary data.
/// A receipt belongs to a single generated directory. The original URL is never deleted.
struct DeliveryStore {
    struct Item: Codable, Identifiable {
        let id: UUID
        let name: String
        let created: Date
        let automatic: Bool
    }

    let root: URL
    private let fs = FileManager.default

    init(base: URL = FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask)[0]) {
        root = base.appendingPathComponent("VerifiedDeliveries", isDirectory: true)
    }
    private func folder(_ id: UUID) -> URL { root.appendingPathComponent(id.uuidString, isDirectory: true) }
    private func receipt(_ id: UUID) -> URL { folder(id).appendingPathComponent("verified.json") }

    func resolve(_ id: UUID) throws -> (Item, URL) {
        let item = try JSONDecoder().decode(Item.self, from: Data(contentsOf: receipt(id)))
        guard item.id == id, !item.name.isEmpty, ![".", "..", "verified.json"].contains(item.name),
              item.name == (item.name as NSString).lastPathComponent else {
            throw ExportError.message("待保存记录不完整")
        }
        let file = folder(id).appendingPathComponent(item.name)
        let values = try file.resourceValues(forKeys: [.isSymbolicLinkKey, .isRegularFileKey, .isDirectoryKey])
        guard values.isSymbolicLink != true, values.isRegularFile == true || values.isDirectory == true else {
            throw ExportError.message("待保存成品不可用")
        }
        return (item, file)
    }

    func available() -> [Item] {
        let children = (try? fs.contentsOfDirectory(at: root, includingPropertiesForKeys: nil)) ?? []
        return children.compactMap { dir -> Item? in
            guard let id = UUID(uuidString: dir.lastPathComponent) else { return nil }
            return try? resolve(id).0
        }.sorted { $0.created < $1.created }
    }

    @discardableResult
    func retain(_ product: URL, id: UUID, name: String, automatic: Bool) throws -> URL {
        guard !name.isEmpty, ![".", "..", "verified.json"].contains(name),
              name == (name as NSString).lastPathComponent else { throw ExportError.message("待保存文件名无效") }
        try fs.createDirectory(at: root, withIntermediateDirectories: true)
        var destination = folder(id)
        try fs.createDirectory(at: destination, withIntermediateDirectories: false)
        let file = destination.appendingPathComponent(name)
        do {
            var values = URLResourceValues()
            values.isExcludedFromBackup = true
            try destination.setResourceValues(values)
            let item = Item(id: id, name: name, created: Date(), automatic: automatic)
            // Publish the receipt first. A process kill after the rename cannot orphan an output.
            try JSONEncoder().encode(item).write(to: receipt(id), options: .atomic)
            try fs.moveItem(at: product, to: file)
            return file
        } catch {
            if !fs.fileExists(atPath: file.path) { try? fs.removeItem(at: destination) }
            throw error
        }
    }

    func release(_ id: UUID) throws {
        _ = try resolve(id)
        try fs.removeItem(at: folder(id))
    }
}
