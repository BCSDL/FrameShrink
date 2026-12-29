import Foundation
#if canImport(AudioToolbox)
import AudioToolbox
#endif

private func badIndex(_ operation: String = #function, line: Int = #line) -> ExportError {
    .message("无法安全修改 MP4/MOV 索引（" + operation + " · " + String(line) + "）")
}

private extension Data {
    func word(_ pos: Int, _ width: Int = 4) throws -> UInt64 {
        guard pos >= 0, width > 0, width <= 8, pos + width <= count else { throw badIndex() }
        return self[pos..<(pos+width)].reduce(UInt64(0)) { $0 << 8 | UInt64($1) }
    }
    mutating func put(_ value: UInt64, at pos: Int, width: Int = 4) throws {
        guard pos >= 0, pos + width <= count, width == 8 || value < (UInt64(1) << (8*width)) else { throw badIndex() }
        for i in 0..<width { self[pos+i] = UInt8(truncatingIfNeeded: value >> (8*(width-i-1))) }
    }
    func name(_ pos: Int) throws -> String {
        guard pos >= 0, pos+4 <= count else { throw badIndex() }
        return String(decoding: self[pos..<pos+4], as: UTF8.self)
    }
}

private func times(_ a: UInt64, _ b: UInt64) throws -> UInt64 {
    let (r,overflow) = a.multipliedReportingOverflow(by: b)
    guard !overflow else { throw badIndex() }
    return r
}

private func gcd(_ a: UInt64, _ b: UInt64) -> UInt64 { b == 0 ? a : gcd(b, a % b) }

private final class Atom {
    var kind: String
    // QuickTime user data can include four-byte codes such as ©nam, whose
    // first byte is not a valid UTF-8 character. Preserve those bytes exactly.
    private var rawCode: Data?
    var data: Data
    var children: [Atom]?
    static let containers = ["moov","trak","mdia","minf","dinf","stbl","edts","udta"]
    init(_ kind: String, _ data: Data) throws {
        self.kind = kind
        self.data = data
        if Atom.containers.contains(kind) {
            var list: [Atom] = [], i = 0
            while i < data.count {
                let (name,header,size) = try Atom.header(data.subdata(in: i..<min(i+16,data.count)), available: UInt64(data.count-i))
                let child = try Atom(name,data.subdata(in: (i+header)..<(i+Int(size))))
                if name.utf8.count != 4 { child.rawCode = data.subdata(in: i+4..<i+8) }
                list.append(child)
                i += Int(size)
            }
            children = list
            self.data = Data()
        }
    }
    static func header(_ head: Data, available: UInt64) throws -> (String,Int,UInt64) {
        let short = try head.word(0), name = try head.name(4)
        let length = short == 0 ? available : short == 1 ? try head.word(8,8) : short
        let width = short == 1 ? 16 : 8
        guard length >= UInt64(width), length <= available else { throw badIndex() }
        return (name,width,length)
    }
    func encoded() throws -> Data {
        let tag = rawCode ?? Data(kind.utf8)
        guard tag.count == 4 else { throw badIndex() }
        var payload = data
        if let children {
            for item in children { try payload.append(item.encoded()) }
        }
        var result = Data(repeating: 0,count: 8)
        try result.put(UInt64(payload.count)+8,at: 0)
        result.replaceSubrange(4..<8,with: tag)
        result.append(payload)
        return result
    }
    func all(_ name: String) -> [Atom] { children?.filter { $0.kind == name } ?? [] }
    func one(_ name: String) throws -> Atom {
        let list = all(name)
        guard list.count == 1 else { throw badIndex() }
        return list[0]
    }
    func replace(_ item: Atom) throws {
        guard let index = children?.firstIndex(where: { $0.kind == item.kind }) else { throw badIndex() }
        children?[index] = item
    }
    func width() throws -> Int {
        guard let version = data.first, version <= 1 else { throw badIndex() }
        return version == 0 ? 4 : 8
    }
    func rows(_ stride: Int) throws -> Int {
        let count = try data.word(4)
        guard count <= UInt64(data.count / stride), data.count == 8 + Int(count)*stride else { throw badIndex() }
        return Int(count)
    }
    func timescale() throws -> UInt64 {
        try data.word(4+2*width())
    }
    func id() throws -> Int32 {
        try Int32(bitPattern: UInt32(data.word(4+2*width())))
    }
}

private struct FilmIndex {
    let movie: Atom, offset: UInt64
    let size: UInt64
    private(set) var media: [Range<UInt64>] = []
    private(set) var fileType: Range<UInt64>?
    private(set) var otherBoxes = false
    init(_ url: URL) throws {
        let file = try FileHandle(forReadingFrom: url)
        defer { try? file.close() }
        size = try file.seekToEnd()
        var pos: UInt64 = 0, found: (Atom, UInt64)?
        while pos < size {
            try file.seek(toOffset: pos)
            let head = try file.read(upToCount: 16) ?? Data()
            let (name,header,length) = try Atom.header(head,available: size-pos)
            guard !["moof","sidx","mfra"].contains(name), try head.word(0) != 0 else {
                throw ExportError.message("暂不支持分片或开放结尾的 MP4")
            }
            if name == "mdat" {
                media.append((pos+UInt64(header))..<(pos+length))
            } else if name == "ftyp", fileType == nil {
                fileType = pos..<(pos+length)
            } else if name == "moov" {
                guard found == nil, length <= 128*1024*1024 else { throw badIndex() }
                try file.seek(toOffset: pos+UInt64(header))
                let data = try file.read(upToCount: Int(length)-header) ?? Data()
                guard data.count == Int(length)-header else { throw badIndex() }
                found = (try Atom("moov",data), pos)
            } else if !["free","skip","wide"].contains(name) {
                otherBoxes = true
            }
            pos += length
        }
        guard let found, found.0.all("mvex").isEmpty else { throw badIndex() }
        (movie,offset) = found
    }
}

private struct Clock {
    let scale: UInt64, multiplier: UInt64
    init(_ original: UInt64, _ rate: (UInt64,UInt64)) throws {
        guard original > 0 else { throw badIndex() }
        let g = gcd(original,rate.1)
        scale = try times(original/g,rate.0)
        multiplier = rate.1/g
        guard scale <= UInt32.max else { throw badIndex() }
    }
}

struct ChapterEntry: Equatable { let ticks: UInt64; let title: Data }

// A regular (non-fragmented) MP4 carries the data for each track in chunks.
// Offsets in stco/co64 are absolute. Recompute them from stsc + stsz rather
// than copying ranges up to the next offset, which may include another track.
private struct MediaChunks {
    let index: Atom
    let ranges: [Range<UInt64>]
    let samples: UInt64
    let bytes: UInt64

    init(_ track: Atom, file: FilmIndex) throws {
        let media = try track.one("mdia").one("minf")
        let refs = try media.one("dinf").one("dref")
        let table = try media.one("stbl"), desc = try table.one("stsd")
        guard try refs.data.word(4) == 1, try refs.data.name(12) == "url ", try refs.data.word(16) & 1 == 1,
              try desc.data.word(4) == 1, try desc.data.word(22,2) == 1,
              !["encv","enca"].contains(try desc.data.name(12)),
              ["senc","saio","saiz","stz2"].allSatisfy({ table.all($0).isEmpty }) else {
            throw ExportError.message("暂不支持外部引用、加密或多样本描述的 MP4 轨道")
        }
        let lists = table.all("stco") + table.all("co64")
        guard lists.count == 1 else { throw badIndex() }
        let offsets = lists[0], width = offsets.kind == "stco" ? 4 : 8
        let count = try offsets.rows(width), sc = try table.one("stsc"), rows = try sc.rows(12)
        let sz = try table.one("stsz").data, fixed = try sz.word(4), total = try sz.word(8)
        guard sz.count == (fixed > 0 ? 12 : 12 + 4 * Int(total)), count <= 2_000_000,
              (count == 0 && rows == 0 && total == 0) || (count > 0 && rows > 0 && rows <= count) else {
            throw badIndex()
        }
        var result: [Range<UInt64>] = []
        result.reserveCapacity(count)
        var consumed: UInt64 = 0, sum: UInt64 = 0, box = 0, last: UInt64 = 0
        for i in 0..<rows {
            let p = 8+i*12, first = Int(try sc.data.word(p))
            let stop = i+1 < rows ? Int(try sc.data.word(p+12)) : count+1
            let group = try sc.data.word(p+4)
            guard first == result.count+1, first < stop, stop <= count+1, group > 0,
                  try sc.data.word(p+8) == 1 else { throw badIndex() }
            for j in first..<stop {
                if j % 4096 == 0 { try Task.checkCancellation() }
                let at = try offsets.data.word(8+(j-1)*width,width)
                guard consumed+group <= total, at >= last else { throw badIndex() }
                var bytes = try times(fixed,group)
                if fixed == 0 {
                    for n in Int(consumed)..<Int(consumed+group) { bytes += try sz.word(12+n*4) }
                }
                consumed += group
                while box < file.media.count && file.media[box].upperBound < at { box += 1 }
                guard box < file.media.count, file.media[box].lowerBound <= at,
                      bytes <= file.media[box].upperBound-at else { throw badIndex() }
                last = at+bytes
                sum += bytes
                result.append(at..<last)
            }
        }
        guard consumed == total else { throw badIndex() }
        index = offsets
        ranges = result
        samples = total
        bytes = sum
    }

    func relocate(to start: UInt64) throws {
        let width = index.kind == "co64" || start + bytes > UInt32.max ? 8 : 4
        var data = Data(repeating: 0, count: 8 + width*ranges.count)
        try data.put(UInt64(ranges.count), at: 4)
        var position = start
        for (i,r) in ranges.enumerated() {
            try data.put(position, at: 8+i*width, width: width)
            position += r.upperBound-r.lowerBound
        }
        index.kind = width == 8 ? "co64" : "stco"
        index.data = data
    }
}

// Cache reads across interleaved AAC/subtitle chunks and batch writes. Large
// consecutive video samples pass through in bounded blocks without a remux
// buffer proportional to the movie's length.
private struct ChunkReader {
    let handle: FileHandle
    let size: UInt64
    private var cache = Data()
    private var base: UInt64 = 0
    private var pending = Data()
    private let block = 1_048_576

    init(_ handle: FileHandle, size: UInt64) {
        self.handle = handle
        self.size = size
    }

    mutating func copy(_ ranges: [Range<UInt64>], into output: FileHandle) throws {
        for range in ranges {
            var pos = range.lowerBound
            while pos < range.upperBound {
                if pos < base || pos >= base + UInt64(cache.count) {
                    try Task.checkCancellation()
                    try handle.seek(toOffset: pos)
                    let count = Int(min(UInt64(block),size-pos))
                    cache = try handle.read(upToCount: count) ?? Data()
                    guard cache.count == count, count > 0 else { throw badIndex() }
                    base = pos
                }
                let begin = Int(pos-base)
                let n = min(cache.count-begin,Int(range.upperBound-pos))
                pending.append(cache[begin..<(begin+n)])
                pos += UInt64(n)
                if pending.count >= block {
                    try output.write(contentsOf: pending)
                    pending.removeAll(keepingCapacity: true)
                }
            }
        }
        if !pending.isEmpty {
            try output.write(contentsOf: pending)
            pending.removeAll(keepingCapacity: true)
        }
    }
}

/// Static HDR10 fields use identical big-endian payloads in HEVC SEI messages
/// and in QuickTime mdcv/clli. Never copy an old VPS/SPS/PPS into a new stream.
struct StaticHDR {
    private(set) var values: [String: Data] = [:]

    mutating func add(_ tag: String, _ payload: Data) throws {
        guard payload.count == (tag == "mdcv" ? 24 : 4),
              values[tag] == nil || values[tag] == payload else {
            throw ExportError.message("HDR10 静态元数据损坏或互相冲突")
        }
        values[tag] = payload
    }

    mutating func readConfiguration(_ config: Data) throws {
        guard config.count >= 23, config.count <= 4_194_304, config[0] == 1 else { throw badIndex() }
        var pos = 23
        for _ in 0..<Int(config[22]) {
            let count = Int(try config.word(pos+1,2))
            pos += 3
            for _ in 0..<count {
                let size = Int(try config.word(pos,2))
                pos += 2
                guard size >= 2, pos+size <= config.count else { throw badIndex() }
                if [39,40].contains((config[pos] >> 1) & 63) {
                    try readSEI(config.subdata(in: (pos+2)..<(pos+size)))
                }
                pos += size
            }
        }
    }

    mutating func readSEI(_ escaped: Data) throws {
        var bytes = [UInt8](), zeros = 0
        for byte in escaped {
            if zeros == 2 && byte == 3 { zeros = 0; continue }
            bytes.append(byte)
            zeros = byte == 0 ? zeros+1 : 0
        }
        var pos = 0
        func number() throws -> Int {
            var result = 0
            while pos < bytes.count {
                let octet = bytes[pos]
                pos += 1
                result += Int(octet)
                if octet != 255 { return result }
            }
            throw badIndex()
        }
        while pos+1 < bytes.count {
            let type = try number(), length = try number()
            guard pos+length <= bytes.count else { throw badIndex() }
            if type == 4, length >= 3, bytes[pos] == 0xb5,
               bytes[pos+1] == 0, [0x3c,0x3b].contains(bytes[pos+2]) {
                throw ExportError.message("检测到动态 HDR，当前无法无损保留，请使用原码流")
            }
            if type == 137 || type == 144 {
                try add(type == 137 ? "mdcv" : "clli", Data(bytes[pos..<(pos+length)]))
            }
            pos += length
        }
    }
}

enum MovieTimeline {
    private static func ratio(_ value: Double) throws -> (UInt64,UInt64) {
        guard value.isFinite, value > 0 else { throw badIndex() }
        var x = value, a: UInt64 = 0, b: UInt64 = 1, c: UInt64 = 1, d: UInt64 = 0
        for _ in 0..<24 {
            guard x.isFinite, x < Double(UInt32.max) else { throw badIndex() }
            let q = UInt64(x.rounded(.down))
            let (h, overflow1) = try times(q,c).addingReportingOverflow(a)
            let (k, overflow2) = try times(q,d).addingReportingOverflow(b)
            guard !overflow1, !overflow2, k > 0, h <= UInt32.max, k <= UInt32.max else { throw badIndex() }
            if h > 0, abs(Double(h)/Double(k)-value) <= 1e-12*value { return (h,k) }
            let fraction = x - Double(q)
            guard fraction > 0 else { throw badIndex() }
            (a,b,c,d,x) = (c,d,h,k,1/fraction)
        }
        throw ExportError.message("倍速精度超出 MP4 轨道时钟的表示范围")
    }
    private static func stretchHeader(_ head: Atom, _ clock: Clock) throws {
        let width = try head.width(), at = 4 + 2*width
        try head.data.put(clock.scale,at: at)
        try head.data.put(times(head.data.word(at+4,width),clock.multiplier),at: at+4,width: width)
    }
    private static func editList(_ tr: Atom, movie: UInt64, media: UInt64) throws {
        guard let ed = tr.all("edts").first else { return }
        let el = try ed.one("elst"), w = try el.width(), stride = 2*w+4
        let sentinel = w == 4 ? UInt64(UInt32.max) : UInt64.max
        for i in 0..<(try el.rows(stride)) {
            let j = 8 + i*stride
            guard try el.data.word(j+2*w) == 65536 else { throw ExportError.message("无法变速含非标准播放速率的编辑列表") }
            try el.data.put(times(el.data.word(j,w),movie),at: j,width: w)
            let offset = try el.data.word(j+w,w)
            if offset != sentinel { try el.data.put(times(offset,media),at: j+w,width: w) }
        }
    }
    private static func table(_ tr: Atom) throws -> Atom { try tr.one("mdia").one("minf").one("stbl") }

    private static func videoTrack(_ file: FilmIndex, generated: Bool = false) throws -> Atom {
        guard !file.otherBoxes, file.fileType != nil, !file.media.isEmpty,
              file.movie.all("pssh").isEmpty, generated || file.movie.all("meta").isEmpty else {
            throw ExportError.message("无法安全重封装此 MP4/MOV 的附加数据")
        }
        let videos = try file.movie.all("trak").filter { try $0.one("mdia").one("hdlr").data.name(8) == "vide" }
        guard videos.count == 1 else { throw ExportError.message("重封装需要恰好一条视频轨") }
        return videos[0]
    }

    static func retainedBytes(_ source: URL) throws -> Int64 {
        let file = try FilmIndex(source)
        let chunks = try MediaChunks(videoTrack(file),file:file)
        guard chunks.bytes > 0, let result = Int64(exactly: file.size-chunks.bytes) else { throw badIndex() }
        return result
    }

    // Count actual compressed samples, including variable-rate audio and
    // multi-channel PCM. EstimatedDataRate is not a reliable byte budget.
    static func audioIndex(_ source: URL) throws -> [(id: Int32, bytes: Int64, enabled: Bool)] {
        let file = try FilmIndex(source)
        var entries: [(Int32, Int64, Bool)] = []
        var ids = Set<Int32>()
        for track in file.movie.all("trak") {
            let header = try track.one("tkhd"), id = try header.id()
            guard ids.insert(id).inserted else { throw badIndex() }
            guard try track.one("mdia").one("hdlr").data.name(8) == "soun" else { continue }
            let size = try MediaChunks(track, file: file).bytes
            guard size <= file.size, let count = Int64(exactly: size) else { throw badIndex() }
            entries.append((id, count, try header.data.word(0) & 1 != 0))
        }
        return entries
    }

    // The playable interval is defined in the movie's clock. AVAssetTrack
    // timeRange can include AAC encoder priming or padding, which changes
    // between codecs even when the edit list presents identical samples.
    private struct AudioWindow: Equatable {
        let clock: UInt64, delay: UInt64, length: UInt64
    }

    private static func presentation(_ track: Atom, clock: UInt64,
                                     checkCoverage: Bool) throws -> AudioWindow {
        let tk = try track.one("tkhd"), w = try tk.width()
        let total = try tk.data.word(12 + 2*w, w)
        var length = total, delay: UInt64 = 0, priming: UInt64 = 0
        if let ed = track.all("edts").first {
            let list = try ed.one("elst"), width = try list.width(), row = width * 2 + 4
            let n = try list.rows(row)
            guard n == 1 || n == 2 else { throw badIndex() }
            if n == 2 {
                guard try list.data.word(8 + width, width) == (width == 4 ? UInt64(UInt32.max) : UInt64.max),
                      try list.data.word(8 + 2*width) == 65536 else { throw badIndex() }
                delay = try list.data.word(8, width)
            }
            let pos = 8 + (n - 1)*row
            length = try list.data.word(pos, width)
            priming = try list.data.word(pos + width, width)
            guard try list.data.word(pos + 2*width) == 65536 else { throw badIndex() }
        }
        guard clock > 0, delay < total, total - delay == length else {
            throw ExportError.message("原音轨起始延迟、时长与编辑列表不一致")
        }
        if checkCoverage {
            let media = try track.one("mdia").one("mdhd"), scale = try media.timescale()
            let stts = try table(track).one("stts")
            var ticks: UInt64 = 0
            for i in 0..<(try stts.rows(8)) {
                let duration = try times(stts.data.word(8 + 8*i), stts.data.word(12 + 8*i))
                let (sum, overflow) = ticks.addingReportingOverflow(duration)
                guard !overflow else { throw badIndex() }
                ticks = sum
            }
            // A track end is rounded up to a whole movie tick. Allow only
            // this rounding error, never a missing AAC frame.
            guard ticks > priming, scale > 0,
                  try times(ticks - priming, clock) > times(length - 1, scale) else {
                throw ExportError.message("音频去除预延迟后不足以覆盖原音轨时长（\(ticks) − \(priming) / \(scale)，目标 \(length) / \(clock)）")
            }
        }
        return AudioWindow(clock: clock, delay: delay, length: length)
    }

    static func verifyAudioClock(_ source: URL, _ result: URL, converted: Set<Int32>) throws {
        func windows(_ url: URL, checkCoverage: Bool) throws -> [Int32: AudioWindow] {
            let file = try FilmIndex(url), clock = try file.movie.one("mvhd").timescale()
            var entries = [Int32: AudioWindow]()
            for track in file.movie.all("trak") {
                let id = try track.one("tkhd").id()
                if converted.contains(id) {
                    entries[id] = try presentation(track, clock: clock, checkCoverage: checkCoverage)
                }
            }
            guard entries.count == converted.count else { throw badIndex() }
            return entries
        }
        guard try windows(source, checkCoverage: false) == windows(result, checkCoverage: true) else {
            throw ExportError.message("音频编辑列表的播放起点或时长改变")
        }
    }

    // Isolate one compressed audio track without invoking any decoder. This
    // lets ExtAudioFile explicitly request the CPU decoder on a dual-codec
    // device. The original time offset is restored by replaceAudio.
    static func extractAudio(_ source: URL, id: Int32, output: URL) throws {
        let file = try FilmIndex(source)
        let tracks = try file.movie.all("trak").filter { try $0.one("tkhd").id() == id }
        guard tracks.count == 1, let track = tracks.first,
              try track.one("mdia").one("hdlr").data.name(8) == "soun" else { throw badIndex() }
        let chunks = try MediaChunks(track, file: file)
        let mvhd = try file.movie.one("mvhd"), tk = try track.one("tkhd")
        let w = try tk.width(), mw = try mvhd.width()
        var duration = try tk.data.word(12 + 2*w, w)
        if let ed = track.all("edts").first {
            let list = try ed.one("elst"), width = try list.width(), stride = 2*width + 4
            let count = try list.rows(stride)
            let sentinel = width == 4 ? UInt64(UInt32.max) : UInt64.max
            if count == 2 {
                guard try list.data.word(8 + width, width) == sentinel else { throw badIndex() }
                duration = try list.data.word(8 + stride, width)
                list.data.removeSubrange(8..<(8 + stride))
                try list.data.put(1, at: 4)
            } else if count != 1 { throw badIndex() }
        }
        try tk.data.put(duration, at: 12 + 2*w, width: w)
        try mvhd.data.put(duration, at: 8 + 2*mw, width: mw)
        track.children?.removeAll { $0.kind == "tref" }
        file.movie.children = [mvhd, track]
        var header = Data(repeating: 0, count: 40)
        try header.put(24, at: 0)
        header.replaceSubrange(4..<12, with: "ftypM4A ".utf8)
        header.replaceSubrange(16..<24, with: "M4A isom".utf8)
        try header.put(1, at: 24)
        header.replaceSubrange(28..<32, with: "mdat".utf8)
        try header.put(16 + chunks.bytes, at: 32, width: 8)
        try chunks.relocate(to: UInt64(header.count))
        try header.write(to: output, options: .withoutOverwriting)
        let src = try FileHandle(forReadingFrom: source)
        defer { try? src.close() }
        let out = try FileHandle(forWritingTo: output)
        defer { try? out.close() }
        _ = try out.seekToEnd()
        var reader = ChunkReader(src, size: file.size)
        try reader.copy(chunks.ranges, into: out)
        try out.write(contentsOf: file.movie.encoded())
        try out.synchronize()
    }

    // The video will be encoded in a separate pass. Compact the intermediate
    // movie so discarded PCM does not consume the next pass's byte budget.
    static func replaceMovieAudio(_ source: URL, output: URL, replacements: [Int32: URL],
                                  dropping: Set<Int32>) throws {
        let input = try FilmIndex(source)
        _ = try videoTrack(input)
        guard let brand = input.fileType, dropping.isDisjoint(with: replacements.keys) else { throw badIndex() }
        let movie = input.movie, scale = try movie.one("mvhd").timescale()
        var discard = [Atom](), copy = [MediaChunks](), converted = [(Atom, URL, UInt64)]()
        var changed = Set<Int32>()
        for track in movie.all("trak") {
            let tk = try track.one("tkhd"), id = try tk.id()
            if dropping.contains(id) || replacements[id] != nil {
                guard try track.one("mdia").one("hdlr").data.name(8) == "soun",
                      changed.insert(id).inserted else { throw badIndex() }
                if let url = replacements[id] {
                    let w = try tk.width()
                    try editList(track, movie: 1, media: 1)
                    converted.append((track, url, try tk.data.word(12 + 2*w, w)))
                } else {
                    discard.append(track)
                    continue
                }
            } else {
                copy.append(try MediaChunks(track, file: input))
            }
            // Do not silently leave a dangling reference from a retained track.
            if !dropping.isEmpty {
                for ref in track.all("tref") {
                    var pos = 0
                    while pos < ref.data.count {
                        let length = Int(try ref.data.word(pos))
                        guard length >= 12, length % 4 == 0, length <= ref.data.count - pos else { throw badIndex() }
                        for offset in stride(from: pos + 8, to: pos + length, by: 4) {
                            let linked = Int32(bitPattern: UInt32(try ref.data.word(offset)))
                            guard !dropping.contains(linked) else {
                                throw ExportError.message("其他轨道引用了要移除的音轨，请选择保留全部音轨")
                            }
                        }
                        pos += length
                    }
                }
            }
        }
        guard changed == dropping.union(replacements.keys) else { throw badIndex() }
        movie.children?.removeAll { child in discard.contains { $0 === child } }
        let src = try FileHandle(forReadingFrom: source)
        defer { try? src.close() }
        var reader = ChunkReader(src, size: input.size)
        try Data().write(to: output, options: .withoutOverwriting)
        var committed = false
        defer { if !committed { try? FileManager.default.removeItem(at: output) } }
        let out = try FileHandle(forUpdating: output)
        defer { try? out.close() }
        try reader.copy([brand], into: out)
        var mdat = Data(repeating: 0, count: 16)
        try mdat.put(1, at: 0)
        mdat.replaceSubrange(4..<8, with: "mdat".utf8)
        var length: UInt64 = 16
        for chunks in copy {
            guard length - 16 <= input.size, chunks.bytes <= input.size - (length - 16) else { throw badIndex() }
            length += chunks.bytes
        }
        try mdat.put(length, at: 8, width: 8)
        try out.write(contentsOf: mdat)
        for chunks in copy {
            try chunks.relocate(to: out.offset())
            try reader.copy(chunks.ranges, into: out)
        }
        for (track, url, duration) in converted {
            try replaceAudio(track, from: url, in: out, clock: scale, target: duration)
        }
        try out.write(contentsOf: movie.encoded())
        try out.synchronize()
        try Task.checkCancellation()
        committed = true
    }

    // VisualSampleEntry is 86 bytes including its header. Keep the encoder's
    // bitstream configuration and bitrate. Derive all display metadata from
    // the source, including the absence of a colour or pixel-aspect tag.
    private static func videoDescription(_ original: Atom, _ rendered: Atom, hdr: StaticHDR) throws {
        let old = try original.one("stsd").data, next = try rendered.one("stsd")
        let new = next.data, codec = try old.name(12)
        guard old.count >= 94, new.count >= 94, try old.word(8) == UInt64(old.count-8),
              try new.word(8) == UInt64(new.count-8), try new.name(12) == (codec == "hev1" ? "hvc1" : codec),
              ["avc1","hvc1","hev1"].contains(codec), try old.word(40) == new.word(40) else {
            throw ExportError.message("替换视频的编码或画面尺寸与源片不一致")
        }
        let config = codec == "avc1" ? "avcC" : "hvcC"
        func extensions(_ description: Data) throws -> [Atom] {
            var fields = [Atom](), pos = 94
            while pos < description.count {
                // QuickTime permits a trailing four-byte zero terminator.
                if description.count-pos == 4, try description.word(pos) == 0 { break }
                let head = description.subdata(in: pos..<min(pos+16,description.count))
                let (name,width,size) = try Atom.header(head, available: UInt64(description.count-pos))
                guard [config,"btrt","colr","pasp","clap","gama","fiel","free","pixi","mdcv","clli"].contains(name) else {
                    throw ExportError.message("视频包含无法安全替换的样本描述扩展（" + name + "）")
                }
                try fields.append(Atom(name,description.subdata(in:(pos+width)..<(pos+Int(size)))))
                pos += Int(size)
            }
            guard fields.filter({ $0.kind == config }).count == 1 else { throw badIndex() }
            return fields
        }
        let incoming = try extensions(new), prior = try extensions(old)
        var originalHDR = hdr
        if codec == "hvc1" || codec == "hev1" {
            func merge(_ fields: [Atom], into metadata: inout StaticHDR) throws {
                for field in fields {
                    if field.kind == "hvcC" { try metadata.readConfiguration(field.data) }
                    if field.kind == "mdcv" || field.kind == "clli" { try metadata.add(field.kind,field.data) }
                }
            }
            try merge(prior, into:&originalHDR)
            var encodedHDR = StaticHDR()
            try merge(incoming, into:&encodedHDR)
            guard encodedHDR.values.allSatisfy({ originalHDR.values[$0.key] == $0.value }) else {
                throw ExportError.message("编码器更改了 HDR10 静态元数据，已停止")
            }
        }
        var result = new.subdata(in:0..<94)
        result.replaceSubrange(12..<16, with: codec.utf8)
        for field in incoming where field.kind == config || field.kind == "btrt" {
            if field.kind == "avcC", let source = prior.first(where: { $0.kind == "avcC" }) {
                field.data = try AVCColour.restore(field.data, from: source.data)
            }
            try result.append(field.encoded())
        }
        for field in prior where field.kind != config && field.kind != "btrt" {
            try result.append(field.encoded())
        }
        for tag in ["mdcv","clli"] where !prior.contains(where: { $0.kind == tag }) {
            if let data = originalHDR.values[tag] { try result.append(Atom(tag,data).encoded()) }
        }
        try result.put(UInt64(result.count-8),at:8)
        next.data = result
    }

    // A Matroska timestamp is normally rounded to a millisecond. The bridge
    // preserves each timestamp and uses DefaultDuration for the last picture.
    // AVAssetWriter can instead infer the last delta from a neighbouring
    // 16/17 ms interval (or the decode-order duration of a B frame).
    // Restore the input table only if *every* displayed start is identical.
    static func checkFinalDelta(original: Data, composition: Data?, encoded: Data,
                                count: UInt64, duration: UInt64, delay: UInt64) throws {
        guard count > 0, count <= 2_000_000 else { throw badIndex() }
        let error = ExportError.message("替换视频的帧时间戳与原片不符")
        func expand(_ bytes: Data, offsets: Bool, visit: (Int, UInt64) throws -> Void) throws {
            let rows = try bytes.word(4)
            guard try bytes.word(0) == 0, rows <= count, bytes.count == 8 + Int(rows)*8 else { throw badIndex() }
            var frame = 0
            for i in 0..<Int(rows) {
                let n = Int(try bytes.word(8+i*8)), value = try bytes.word(12+i*8)
                guard n > 0, n <= Int(count)-frame, offsets || value > 0 else { throw badIndex() }
                for _ in 0..<n {
                    if frame % 4096 == 0 { try Task.checkCancellation() }
                    try visit(frame, value)
                    frame += 1
                }
            }
            guard frame == Int(count) else { throw badIndex() }
        }
        var times = [UInt64]()
        times.reserveCapacity(Int(count))
        var tick: UInt64 = 0
        try expand(original, offsets: false) { _, delta in
            times.append(tick)
            tick += delta
        }
        guard tick == duration else { throw error }
        if let composition {
            var pts = times
            try expand(composition, offsets: true) { i, offset in
                guard pts[i] + offset >= delay else { throw error }
                pts[i] = pts[i] + offset - delay
            }
            guard pts.sorted() == times else { throw error }
        } else if delay != 0 { throw error }
        tick = 0
        try expand(encoded, offsets: false) { i, delta in
            guard times[i] == tick else { throw error }
            tick += delta
        }
    }

    private static func replaceClock(_ original: Atom, with rendered: Atom, movieScale: UInt64,
                                     samples: UInt64, verifyEveryStart: Bool) throws {
        let tk = try original.one("tkhd"), width = try tk.width()
        let duration = try tk.data.word(12+2*width,width)
        var delay: UInt64 = 0
        guard movieScale > 0, duration > 0 else { throw badIndex() }
        // The incoming samples have been decoded onto a zero-based presentation
        // timeline with reordering disabled. Never reuse the source B-frame delay.
        for track in [original,rendered] {
            guard track.all("edts").count <= 1 else { throw badIndex() }
            if let ed = track.all("edts").first {
                let edit = try ed.one("elst"), w = try edit.width()
                guard try edit.rows(2*w+4) == 1, try edit.data.word(8+2*w) == 65536,
                      try edit.data.word(8+w,w) >> (8*w-1) == 0 else {
                    throw ExportError.message("无法可靠替换含时间间隙、剪辑或变速的视频轨")
                }
                if track === rendered {
                    guard try edit.data.word(8+w,w) == 0 else { throw badIndex() }
                } else {
                    guard try edit.data.word(8,w) == duration else { throw badIndex() }
                    delay = try edit.data.word(8+w,w)
                    try edit.data.put(0,at:8+w,width:w)
                }
            }
        }
        let tab = try table(rendered)
        for ct in tab.all("ctts") {
            for i in 0..<(try ct.rows(8)) {
                guard try ct.data.word(12+8*i) == 0 else { throw badIndex() }
            }
        }
        let md = try original.one("mdia").one("mdhd"), fresh = try rendered.one("mdia").one("mdhd")
        let w = try md.width(), v = try fresh.width()
        let scale = try fresh.timescale()
        var length = try fresh.data.word(8+2*v,v)
        guard scale > 0, length > 0 else { throw badIndex() }
        if verifyEveryStart || abs(Double(duration)/Double(movieScale) - Double(length)/Double(scale))
            > 1.0/Double(movieScale) + 1.0/Double(scale) {
            let source = try table(original), timing = try source.one("stts")
            // MP4 often uses a 1 kHz movie clock with a 90 kHz or 15,360 Hz
            // track. Compare every start in media ticks, never movie ticks.
            let mediaDuration = try md.data.word(8+2*w,w)
            guard try md.timescale() == scale, mediaDuration > 0,
                  abs(Double(mediaDuration) / Double(scale) - Double(duration) / Double(movieScale))
                      <= 1 / Double(movieScale) + 1 / Double(scale),
                  source.all("ctts").count <= 1 else {
                throw ExportError.message("替换视频时长与原片不符（\(duration)/\(movieScale) → \(length)/\(scale)）")
            }
            try checkFinalDelta(original: timing.data, composition: source.all("ctts").first?.data,
                                encoded: tab.one("stts").data, count: samples, duration: mediaDuration, delay: delay)
            try tab.replace(timing)
            length = mediaDuration
        }
        try md.data.put(scale,at:4+2*w)
        try md.data.put(length,at:8+2*w,width:w)
    }

    @discardableResult
    static func replaceVideo(_ source: URL, encoded: URL, output: URL, hdr: StaticHDR = StaticHDR(),
                             verifyEveryStart: Bool = false) throws -> Int {
        let input = try FilmIndex(source), compressed = try FilmIndex(encoded)
        let video = try videoTrack(input), replacement = try videoTrack(compressed,generated:true)
        guard compressed.movie.all("trak").count == 1, let brand = input.fileType else { throw badIndex() }
        let old = try MediaChunks(video,file:input), new = try MediaChunks(replacement,file:compressed)
        guard new.bytes > 0, old.samples == new.samples else {
            throw ExportError.message("替换视频帧数与源片不一致")
        }
        let extras = try input.movie.all("trak").filter { $0 !== video }.map { try MediaChunks($0,file:input) }
        var end: UInt64 = 0
        for r in (old.ranges + extras.flatMap({ $0.ranges })).filter({ !$0.isEmpty }).sorted(by: { $0.lowerBound < $1.lowerBound }) {
            guard r.lowerBound >= end else { throw badIndex() }
            end = r.upperBound
        }
        try replaceClock(video, with: replacement, movieScale: input.movie.one("mvhd").timescale(),
                         samples: old.samples, verifyEveryStart: verifyEveryStart)
        let replacementTable = try table(replacement)
        try videoDescription(table(video),replacementTable,hdr:hdr)
        try video.one("mdia").one("minf").replace(replacementTable)
        let payload = extras.reduce(new.bytes) { $0 + $1.bytes }
        let start = brand.upperBound-brand.lowerBound + 16
        var mdat = Data(repeating: 0,count:16)
        try mdat.put(1,at:0)
        mdat.replaceSubrange(4..<8,with:"mdat".utf8)
        try mdat.put(payload+16,at:8,width:8)

        try Task.checkCancellation()
        let sourceFile = try FileHandle(forReadingFrom: source)
        defer { try? sourceFile.close() }
        let videoFile = try FileHandle(forReadingFrom: encoded)
        defer { try? videoFile.close() }
        try Data().write(to:output, options:.withoutOverwriting)
        var committed = false
        defer { if !committed { try? FileManager.default.removeItem(at:output) } }
        let out = try FileHandle(forUpdating:output)
        defer { try? out.close() }
        var originalReader = ChunkReader(sourceFile,size:input.size)
        var encodedReader = ChunkReader(videoFile,size:compressed.size)
        try originalReader.copy([brand],into:out)
        try out.write(contentsOf:mdat)
        for chunks in extras {
            try chunks.relocate(to:out.offset())
            try originalReader.copy(chunks.ranges,into:out)
        }
        try new.relocate(to:out.offset())
        try encodedReader.copy(new.ranges,into:out)
        let at = try out.offset()
        guard at == start+payload else { throw badIndex() }
        let bytes = try input.movie.encoded()
        try out.write(contentsOf:bytes)
        try out.synchronize()
        try out.seek(toOffset:at)
        guard try out.read(upToCount:bytes.count) == bytes else { throw badIndex() }
        try Task.checkCancellation()
        committed = true
        return Int(new.samples)
    }

    private static func chapters(_ movie: Atom, _ rate: Double) throws -> [ChapterEntry] {
        var result: [ChapterEntry] = []
        for udta in movie.all("udta") {
            for chpl in udta.all("chpl") {
                let version = try chpl.width()
                let first = version == 8 ? 8 : 4
                guard first < chpl.data.count else { throw badIndex() }
                let count = Int(chpl.data[first])
                var pos = first+1
                for _ in 0..<count {
                    let original = try chpl.data.word(pos,8)
                    let ticks = Double(original)/rate
                    guard ticks.isFinite, ticks < Double(UInt64.max), pos+8 < chpl.data.count else { throw badIndex() }
                    let n = Int(chpl.data[pos+8]), end = pos+9+n
                    guard end <= chpl.data.count else { throw badIndex() }
                    let t = UInt64(ticks.rounded())
                    try chpl.data.put(t,at: pos,width: 8)
                    result.append(ChapterEntry(ticks: t, title: chpl.data.subdata(in: pos+9..<end)))
                    pos = end
                }
                guard pos == chpl.data.count else { throw badIndex() }
            }
        }
        return result
    }
    static func readChapters(_ url: URL) throws -> [ChapterEntry] { try chapters(FilmIndex(url).movie,1) }

    // Keep the source media bytes and their chunk locations. Append rendered AAC and
    // a new movie index after the old media. This avoids a second video encode.
    static func rewrite(_ source: URL, output: URL, rate: Double, audio: [Int32:URL]) throws {
        let original = try FilmIndex(source), movie = original.movie
        let rational = try ratio(rate), mvhd = try movie.one("mvhd")
        let clock = try Clock(mvhd.timescale(),rational)
        try stretchHeader(mvhd,clock)
        try FileManager.default.copyItem(at: source,to: output)
        let out = try FileHandle(forUpdating: output)
        defer { try? out.close() }
        try out.seek(toOffset: original.offset+4)
        try out.write(contentsOf: Data("free".utf8))
        _ = try out.seekToEnd()
        for tr in movie.all("trak") {
            try Task.checkCancellation()
            let tk = try tr.one("tkhd"), w = try tk.width(), dur = 12 + 2*w
            let target = try times(tk.data.word(dur,w),clock.multiplier)
            try tk.data.put(target,at: dur,width: w)
            let md = try tr.one("mdia"), media = try md.one("mdhd"), tab = try table(tr)
            let handle = try md.one("hdlr").data.name(8)
            let format = try tab.one("stsd")
            guard try format.data.word(4) == 1 else { throw badIndex() }
            let dref = try md.one("minf").one("dinf").one("dref")
            guard try dref.data.word(4) == 1, try dref.data.name(12) == "url ", try dref.data.word(16) & 1 == 1 else {
                throw ExportError.message("无法变速引用外部媒体文件的轨道")
            }
            let sample = try format.data.name(12)
            guard sample != "encv", sample != "enca", tab.all("senc").isEmpty else { throw badIndex() }
            if handle == "soun" {
                guard let url = try audio[tk.id()], sample == "mp4a" else { throw ExportError.message("本机变速需要系统可读取的 AAC 音轨") }
                try editList(tr,movie: clock.multiplier,media: 1)
                try replaceAudio(tr,from: url,in: out,clock: clock.scale,target: target)
            } else {
                guard handle == "vide" || (["text","subt","sbtl"].contains(handle) && ["text","tx3g"].contains(sample)) else {
                    throw ExportError.message("素材带有无法安全变速的数据轨")
                }
                let time = try Clock(media.timescale(),rational)
                try stretchHeader(media,time)
                try editList(tr,movie: clock.multiplier,media: time.multiplier)
                for kind in ["stts","ctts"] {
                    for box in tab.all(kind) {
                        for i in 0..<(try box.rows(8)) {
                            let j = 12+8*i, v = UInt32(try box.data.word(j))
                            if kind == "ctts" && box.data[0] == 1 {
                                let signed = Int64(Int32(bitPattern:v))
                                let (n, overflow) = signed.multipliedReportingOverflow(by:Int64(time.multiplier))
                                guard !overflow, let value = Int32(exactly:n) else { throw badIndex() }
                                try box.data.put(UInt64(UInt32(bitPattern:value)),at:j)
                            } else { try box.data.put(times(UInt64(v),time.multiplier),at:j) }
                        }
                    }
                }
            }
        }
        let expected = try chapters(movie,rate)
        let bytes = try movie.encoded()
        let at = try out.offset()
        try out.write(contentsOf: bytes)
        try out.synchronize()
        try out.seek(toOffset: at)
        guard try out.read(upToCount: bytes.count) == bytes, try readChapters(output) == expected else { throw badIndex() }
    }

    // Read the actual delay for a generated AAC track. Encoders do not all
    // prime by 1024 samples, and some M4A writers use a packet table rather
    // than an edit list. Both the MOV and MKV paths need the same value.
    static func aacPriming(_ url: URL) throws -> UInt64 {
        let sound = try FilmIndex(url)
        return try aacPriming(url, lane: sound.movie.one("trak"))
    }

    // A decoded CAF has no edit list. Some AAC decoders apply the M4A's
    // priming trim, others return complete packets. Account for either once.
    static func decodedAACWindow(_ url: URL, samples: Int64, rate: Int) throws -> (start: Int64, count: Int64) {
        let sound = try FilmIndex(url), lane = try sound.movie.one("trak")
        let clock = try sound.movie.one("mvhd").timescale()
        let window = try presentation(lane, clock: clock, checkCoverage: false)
        let header = try lane.one("mdia").one("mdhd"), width = try header.width()
        let scale = try header.timescale()
        guard rate > 0, scale == UInt64(rate), window.delay == 0, samples > 0 else { throw badIndex() }
        let media = try header.data.word(8+2*width,width)
        let skip = try aacPriming(url, lane: lane)
        let ticks = try times(window.length, scale)
        let rounded = ticks / clock + (ticks % clock > (clock-1)/2 ? 1 : 0)
        guard media > skip, skip <= 8192 else { throw badIndex() }
        let wanted = min(rounded, media-skip)
        let decoded = UInt64(samples)
        guard wanted > 0, decoded >= wanted, decoded - wanted < 8192 else {
            throw ExportError.message("AAC 解码后样本数不符（\(decoded)，目标 \(wanted)）")
        }
        // Full-length media still includes the pre-roll. A shorter decode
        // has already dropped it; only the terminal packet can be padded.
        let start = decoded >= media && decoded >= wanted + skip ? skip : 0
        guard decoded - start - wanted < 2048 else {
            throw ExportError.message("无法确认 AAC 首尾填充量，请检查音轨时间轴")
        }
        return (Int64(start), Int64(wanted))
    }

    private static func aacPriming(_ url: URL, lane: Atom) throws -> UInt64 {
        if let ed = lane.all("edts").first {
            let el = try ed.one("elst"), w = try el.width(), stride = 2*w+4
            guard try el.rows(stride) == 1, try el.data.word(8+2*w) == 65536 else { throw badIndex() }
            let priming = try el.data.word(8+w,w)
            guard priming <= UInt64(Int64.max) else { throw badIndex() }
            if priming > 0 { return priming }
        }
        #if canImport(AudioToolbox)
        var handle: AudioFileID?
        if AudioFileOpenURL(url as CFURL, .readPermission, kAudioFileM4AType, &handle) == noErr, let handle {
            defer { AudioFileClose(handle) }
            var info = AudioFilePacketTableInfo()
            var length = UInt32(MemoryLayout<AudioFilePacketTableInfo>.size)
            if AudioFileGetProperty(handle, kAudioFilePropertyPacketTableInfo, &length, &info) == noErr,
               info.mNumberValidFrames > 0, info.mPrimingFrames >= 0 {
                return UInt64(info.mPrimingFrames)
            }
        }
        #endif
        return 0
    }

    private static func replaceAudio(_ tr: Atom, from url: URL, in out: FileHandle, clock: UInt64, target: UInt64) throws {
        let sound = try FilmIndex(url), candidates = sound.movie.all("trak")
        guard candidates.count == 1 else { throw badIndex() }
        let lane = candidates[0], generated = try table(lane), md = try tr.one("mdia")
        let new = try generated.one("stsd")
        // Channel layout may be represented in the esds rather than the legacy
        // channel-count field; also verify effective audio properties in AVFoundation.
        let codec = try new.data.name(12)
        guard ["mp4a","alac","fLaC","ac-3","ec-3"].contains(codec) else { throw badIndex() }
        let offset = try out.offset()+16
        var mdat = Data(repeating: 0,count:16)
        try mdat.put(1,at:0); mdat.replaceSubrange(4..<8,with:"mdat".utf8)
        try mdat.put(sound.size+16,at:8,width:8)
        try out.write(contentsOf: mdat)
        let f = try FileHandle(forReadingFrom:url)
        defer { try? f.close() }
        while let chunk = try f.read(upToCount:1024*1024), !chunk.isEmpty {
            try Task.checkCancellation()
            try out.write(contentsOf:chunk)
        }
        let offsets = generated.all("stco") + generated.all("co64")
        guard offsets.count == 1 else { throw badIndex() }
        let list = offsets[0], width = list.kind == "stco" ? 4 : 8
        let count = try list.rows(width)
        var wide = Data(repeating:0,count:8+count*8)
        try wide.put(UInt64(count),at:4)
        for i in 0..<count {
            let local = try list.data.word(8+i*width,width)
            guard local < sound.size else { throw badIndex() }
            try wide.put(offset+local,at:8+i*8,width:8)
        }
        list.kind = "co64"; list.data = wide
        try md.one("minf").replace(generated)
        let original = try md.one("mdhd"), other = try lane.one("mdia").one("mdhd")
        let w = try original.width(), v = try other.width()
        try original.data.put(other.timescale(),at:4+2*w)
        try original.data.put(other.data.word(8+2*v,v),at:8+2*w,width:w)
        var delay: UInt64 = 0
        if let ed = tr.all("edts").first {
            let el = try ed.one("elst"), w = try el.width()
            let stride = 2*w+4, n = try el.rows(stride)
            let sentinel = w == 4 ? UInt64(UInt32.max) : UInt64.max
            guard n == 1 || (n == 2 && (try? el.data.word(8+w,w)) == sentinel) else { throw badIndex() }
            if n == 2 { delay = try el.data.word(8,w) }
        }
        let priming: UInt64 = ["alac","fLaC"].contains(codec) ? 0 : try aacPriming(url, lane: lane)
        if ["ac-3","ec-3"].contains(codec), priming != 256 {
            throw ExportError.message("无法确认 AC-3 的编码延迟")
        }
        guard target > delay, clock > 0 else { throw badIndex() }
        let n = delay > 0 ? 2 : 1
        var edits = Data(repeating:0,count:8+20*n)
        try edits.put(1 << 24,at:0); try edits.put(UInt64(n),at:4)
        if delay > 0 { try edits.put(delay,at:8,width:8); try edits.put(UInt64.max,at:16,width:8); try edits.put(65536,at:24) }
        let i = 8+20*(n-1)
        try edits.put(target-delay,at:i,width:8); try edits.put(priming,at:i+8,width:8); try edits.put(65536,at:i+16)
        let newEl = try Atom("elst",edits)
        if let ed = tr.all("edts").first { try ed.replace(newEl) }
        else {
            let ed = try Atom("edts",Data()); ed.children = [newEl]; tr.children?.append(ed)
        }
    }
}
