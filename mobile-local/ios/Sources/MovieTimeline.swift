import Foundation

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
                list.append(try Atom(name,data.subdata(in: (i+header)..<(i+Int(size)))))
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
        guard kind.utf8.count == 4 else { throw badIndex() }
        var payload = data
        if let children {
            for item in children { try payload.append(item.encoded()) }
        }
        var result = Data(repeating: 0,count: 8)
        try result.put(UInt64(payload.count)+8,at: 0)
        result.replaceSubrange(4..<8,with: kind.utf8)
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
            if name == "moov" {
                guard found == nil, length <= 128*1024*1024 else { throw badIndex() }
                try file.seek(toOffset: pos+UInt64(header))
                let data = try file.read(upToCount: Int(length)-header) ?? Data()
                guard data.count == Int(length)-header else { throw badIndex() }
                found = (try Atom("moov",data), pos)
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

    private static func replaceAudio(_ tr: Atom, from url: URL, in out: FileHandle, clock: UInt64, target: UInt64) throws {
        let sound = try FilmIndex(url), candidates = sound.movie.all("trak")
        guard candidates.count == 1 else { throw badIndex() }
        let lane = candidates[0], generated = try table(lane), md = try tr.one("mdia")
        let new = try generated.one("stsd")
        // Channel layout may be represented in the esds rather than the legacy
        // channel-count field; also verify effective audio properties in AVFoundation.
        guard try new.data.name(12) == "mp4a" else { throw badIndex() }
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
        var delay: UInt64 = 0, priming: UInt64 = 0
        if let ed = tr.all("edts").first {
            let el = try ed.one("elst"), w = try el.width()
            let stride = 2*w+4, n = try el.rows(stride)
            let sentinel = w == 4 ? UInt64(UInt32.max) : UInt64.max
            guard n == 1 || (n == 2 && (try? el.data.word(8+w,w)) == sentinel) else { throw badIndex() }
            if n == 2 { delay = try el.data.word(8,w) }
        }
        if let ed = lane.all("edts").first {
            let el = try ed.one("elst"), w = try el.width(), stride = 2*w+4
            guard try el.rows(stride) == 1, try el.data.word(8+2*w) == 65536 else { throw badIndex() }
            priming = try el.data.word(8+w,w)
            guard priming <= UInt64(Int64.max) else { throw badIndex() }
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
