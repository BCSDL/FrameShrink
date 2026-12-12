import AVFoundation

enum MirrorAxis: String, CaseIterable {
    case none = "无", horizontal = "左右", vertical = "上下"
}

enum MovieEdit {
    case none
    case orientation(Int, MirrorAxis)
    case speed(Double, changePitch: Bool, compress: Bool)

    static func rate(_ text: String) -> Double? {
        let parts = text.trimmingCharacters(in: .whitespacesAndNewlines)
            .replacingOccurrences(of: ",", with: ".").split(separator: "/", omittingEmptySubsequences: false)
        guard (1...2).contains(parts.count), let n = Double(parts[0]),
              let d = Double(parts.count == 2 ? parts[1] : "1"), n > 0, d > 0,
              (n / d).isFinite, n / d > 0 else { return nil }
        return n / d
    }
}

// MP4 / QuickTime stores the display transform in 36 bytes of the video track header.
// Walk only box headers, including 64-bit sizes, so a multi-GB mdat is never loaded.
enum DisplayMatrix {
    private struct Box { let type: String; let start: UInt64; let end: UInt64 }
    private static let invalid = ExportError.message("无法安全读取 MP4/MOV 轨道显示矩阵")
    private static func read(_ f: FileHandle, at offset: UInt64, count: Int) throws -> Data {
        try f.seek(toOffset: offset)
        guard let data = try f.read(upToCount: count), data.count == count else { throw invalid }
        return data
    }
    private static func integer(_ data: Data, _ i: Int) -> UInt32 {
        data[i..<(i+4)].reduce(UInt32(0)) { $0 << 8 | UInt32($1) }
    }
    private static func boxes(_ f: FileHandle, _ range: Range<UInt64>, type: String) throws -> [Box] {
        var pos = range.lowerBound, found: [Box] = []
        while pos < range.upperBound {
            guard range.upperBound - pos >= 8 else { throw invalid }
            let bytes = try read(f, at: pos, count: 8)
            let kind = String(decoding: bytes[4..<8], as: UTF8.self)
            var length = UInt64(integer(bytes, 0)), header: UInt64 = 8
            if length == 1 {
                guard range.upperBound - pos >= 16 else { throw invalid }
                let ext = try read(f, at: pos + 8, count: 8)
                length = UInt64(integer(ext, 0)) << 32 | UInt64(integer(ext, 4))
                header = 16
            } else if length == 0 { length = range.upperBound - pos }
            guard length >= header, length <= range.upperBound - pos else { throw invalid }
            if kind == type { found.append(Box(type: kind, start: pos + header, end: pos + length)) }
            pos += length
        }
        return found
    }

    static func rotate(_ url: URL, trackID: CMPersistentTrackID, degrees: Int, mirror: MirrorAxis) throws {
        guard [0,90,180,270].contains(degrees) else { throw invalid }
        let f = try FileHandle(forUpdating: url)
        defer { try? f.close() }
        let end = try f.seekToEnd()
        for movie in try boxes(f, 0..<end, type: "moov") {
            let headers = try boxes(f, movie.start..<movie.end, type: "mvhd")
            guard headers.count == 1 else { throw invalid }
            let mv = headers[0], v = try read(f, at: mv.start, count: 1)[0]
            let at = mv.start + (v == 0 ? 36 : 48)
            guard v <= 1, at <= mv.end, mv.end - at >= 36 else { throw invalid }
            let transform = try read(f, at: at, count: 36)
            let identity: [UInt32] = [65536,0,0,0,65536,0,0,0,1 << 30]
            guard (0..<9).allSatisfy({ integer(transform,$0*4) == identity[$0] }) else {
                throw ExportError.message("电影已有自定义全局显示矩阵，无法单独修改轨道方向")
            }
            for track in try boxes(f, movie.start..<movie.end, type: "trak") {
                for tkhd in try boxes(f, track.start..<track.end, type: "tkhd") {
                    guard tkhd.end - tkhd.start >= 84 else { throw invalid }
                    let version = try read(f, at: tkhd.start, count: 1)[0]
                    guard version <= 1 else { throw invalid }
                    let id = try read(f, at: tkhd.start + (version == 0 ? 12 : 20), count: 4)
                    if integer(id, 0) != UInt32(bitPattern: trackID) { continue }
                    let field = tkhd.start + (version == 0 ? 40 : 52)
                    guard tkhd.end - field >= 44 else { throw invalid }
                    let data = try read(f, at: field, count: 44)
                    func signed(_ i: Int) -> Int64 { Int64(Int32(bitPattern: integer(data, i * 4))) }
                    let unit: Int64 = 65536
                    var a = signed(0), b = signed(1), c = signed(3), d = signed(4)
                    guard abs(a) + abs(b) == unit, abs(c) + abs(d) == unit,
                          [a,b,c,d].allSatisfy({ $0 % unit == 0 }), a*c + b*d == 0,
                          signed(2) == 0, signed(5) == 0, signed(8) == 1 << 30 else {
                        throw ExportError.message("此素材含缩放、透视或非直角显示矩阵，无法只改方向")
                    }
                    let w = Int64(integer(data,36)), h = Int64(integer(data,40))
                    func anchor() -> (Int64, Int64) {
                        (-min(0,a*w/unit)-min(0,c*h/unit), -min(0,b*w/unit)-min(0,d*h/unit))
                    }
                    let positioned = signed(6) != 0 || signed(7) != 0
                    guard !positioned || anchor() == (signed(6),signed(7)) else {
                        throw ExportError.message("视频轨包含自定义平移，无法只改方向")
                    }
                    for _ in 0..<(degrees / 90) { (a,b,c,d) = (-b,a,-d,c) }
                    if mirror == .horizontal { (a,c) = (-a,-c) }
                    if mirror == .vertical { (b,d) = (-b,-d) }
                    let (x,y) = positioned ? anchor() : (0,0)
                    var replacement = Data()
                    for value in [a,b,0,c,d,0,x,y,1 << 30] {
                        guard let word = Int32(exactly: value) else { throw invalid }
                        var bytes = word.bigEndian
                        withUnsafeBytes(of: &bytes) { replacement.append(contentsOf: $0) }
                    }
                    try f.seek(toOffset: field)
                    try f.write(contentsOf: replacement)
                    try f.synchronize()
                    guard try read(f, at: field, count: 36) == replacement else { throw invalid }
                    return
                }
            }
        }
        throw invalid
    }
}
