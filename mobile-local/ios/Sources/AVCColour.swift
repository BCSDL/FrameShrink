import Foundation

/// Restore only H.264 video_signal_type() inside the SPS. Timing, cropping,
/// aspect ratio, HRD, reference pictures and the encoder's PPS stay intact.
enum AVCColour {
    private static var invalid: ExportError {
        .message("H.264 参数集不完整或格式不受支持，无法安全保留原片色彩。")
    }

    /// Both arguments start at configurationVersion, after the avcC header.
    static func restore(_ encoded: Data, from source: Data) throws -> Data {
        let original = try Configuration(source)
        let output = try Configuration(encoded)
        let signal = original.sets[0].signal
        guard original.sets.allSatisfy({ $0.signal == signal }) else {
            throw ExportError.message("H.264 原片包含色彩定义不同的多个参数集。")
        }
        var result = Data(output.header)
        for sps in output.sets {
            let nal = try sps.replacingSignal(with: signal)
            guard nal.count <= 65535 else { throw invalid }
            result.append(UInt8(nal.count >> 8))
            result.append(UInt8(nal.count & 255))
            result.append(contentsOf: nal)
        }
        result.append(contentsOf: output.tail)
        return result
    }

    private struct Configuration {
        let header: ArraySlice<UInt8>
        let sets: [SPS]
        let tail: ArraySlice<UInt8>

        init(_ data: Data) throws {
            guard (7...4_194_304).contains(data.count) else { throw invalid }
            let bytes = Array(data)
            let count = Int(bytes[5] & 31)
            guard bytes[0] == 1, count > 0, [66, 77, 100].contains(Int(bytes[1])),
                  bytes[4] & 3 != 2 else { throw invalid }
            var offset = 6
            func nal(_ type: UInt8) throws -> ArraySlice<UInt8> {
                guard offset + 2 <= bytes.count else { throw invalid }
                let size = Int(bytes[offset]) * 256 + Int(bytes[offset + 1])
                offset += 2
                guard size > 1, offset + size <= bytes.count,
                      bytes[offset] & 0x9f == type else { throw invalid }
                defer { offset += size }
                return bytes[offset..<(offset + size)]
            }
            header = bytes.prefix(6)
            var parsed: [SPS] = []
            for _ in 0..<count { parsed.append(try SPS(nal(7))) }
            sets = parsed
            guard offset < bytes.count, bytes[offset] > 0 else { throw invalid }
            tail = bytes[offset...]
            let ppsCount = Int(bytes[offset])
            offset += 1
            for _ in 0..<ppsCount { _ = try nal(8) }
            // Optional high-profile configuration extension. Only 8-bit 4:2:0.
            if offset < bytes.count {
                guard bytes[1] == 100, offset + 4 == bytes.count,
                      bytes[offset] & 3 == 1, bytes[offset + 1] & 7 == 0,
                      bytes[offset + 2] & 7 == 0, bytes[offset + 3] == 0 else { throw invalid }
            }
        }
    }

    private struct SPS {
        let original: [UInt8]
        let bits: [UInt8]
        let signal: [UInt8]
        let location: Range<Int>?

        init(_ nal: ArraySlice<UInt8>) throws {
            original = Array(nal)
            var payload: [UInt8] = []
            var zeros = 0
            for index in nal.indices.dropFirst() {
                let byte = nal[index]
                if zeros == 2 {
                    if byte == 3 {
                        guard index + 1 < nal.endIndex, nal[index + 1] <= 3 else { throw invalid }
                        zeros = 0
                        continue
                    }
                    guard byte > 3 else { throw invalid }
                }
                zeros = byte == 0 ? zeros + 1 : 0
                for shift in (0...7).reversed() { payload.append((byte >> shift) & 1) }
            }
            // rbsp_stop_one_bit and up to seven alignment bits are re-created
            // after editing, since colour_description can change the bit count.
            guard let stop = payload.lastIndex(of: 1), payload.count - stop <= 8 else { throw invalid }
            payload.removeSubrange(stop...)
            bits = payload
            var reader = Reader(bits: payload)
            try reader.sequence()
            if try reader.flag() {
                if try reader.flag(), try reader.read(8) == 255 { _ = try reader.read(32) }
                if try reader.flag() { _ = try reader.flag() }
                let start = reader.index
                if try reader.flag() {
                    _ = try reader.read(4) // video_format and video_full_range_flag
                    if try reader.flag() { _ = try reader.read(24) }
                }
                location = start..<reader.index
                signal = Array(payload[start..<reader.index])
                try reader.vuiTail()
            } else {
                location = nil
                signal = [0]
            }
            guard reader.index == payload.count else { throw invalid }
        }

        func replacingSignal(with source: [UInt8]) throws -> [UInt8] {
            guard source != signal else { return original }
            var payload = bits
            if let location {
                payload.replaceSubrange(location, with: source)
            } else {
                // No original VUI. Restore only video_signal_type; all other
                // optional VUI fields are absent.
                payload.removeLast()
                payload += [1, 0, 0] + source + [0, 0, 0, 0, 0, 0]
            }
            payload.append(1)
            while !payload.count.isMultiple(of: 8) { payload.append(0) }
            var bytes = [original[0]]
            var zeros = 0
            for i in stride(from: 0, to: payload.count, by: 8) {
                let byte = payload[i..<(i + 8)].reduce(UInt8(0)) { ($0 << 1) | $1 }
                if zeros == 2 && byte <= 3 {
                    bytes.append(3)
                    zeros = 0
                }
                bytes.append(byte)
                zeros = byte == 0 ? zeros + 1 : 0
            }
            return bytes
        }
    }

    private struct Reader {
        let bits: [UInt8]
        var index = 0

        mutating func read(_ n: Int) throws -> Int {
            guard index + n <= bits.count else { throw invalid }
            var value = 0
            for _ in 0..<n {
                value = value * 2 + Int(bits[index])
                index += 1
            }
            return value
        }

        mutating func flag() throws -> Bool { try read(1) != 0 }

        @discardableResult
        mutating func ue(_ limit: Int = Int.max) throws -> Int {
            var n = 0
            while try !flag() {
                n += 1
                guard n <= 31 else { throw invalid }
            }
            let value = (1 << n) - 1 + (try read(n))
            guard value <= limit else { throw invalid }
            return value
        }

        mutating func sequence() throws {
            let profile = try read(8)
            guard [66, 77, 100].contains(profile) else { throw invalid }
            _ = try read(16)
            try ue(31)
            if profile == 100 {
                guard try ue() == 1, try ue() == 0, try ue() == 0 else { throw invalid }
                _ = try flag()
                if try flag() {
                    for i in 0..<8 where try flag() {
                        var last = 8
                        for _ in 0..<(i < 6 ? 16 : 64) {
                            let delta = try ue(256)
                            last = (last + (delta % 2 == 1 ? (delta + 1) / 2 : -delta / 2) + 256) % 256
                            if last == 0 { break }
                        }
                    }
                }
            }
            try ue(12)
            switch try ue(2) {
            case 0: try ue(12)
            case 1:
                _ = try flag()
                try ue()
                try ue()
                let count = try ue(255)
                for _ in 0..<count { try ue() }
            default: break
            }
            try ue()
            _ = try flag()
            try ue()
            try ue()
            if try !flag() { _ = try flag() }
            _ = try flag()
            if try flag() { for _ in 0..<4 { try ue() } }
        }

        mutating func hrd() throws -> Bool {
            guard try flag() else { return false }
            let count = try ue(31)
            _ = try read(8)
            for _ in 0...count {
                try ue()
                try ue()
                _ = try flag()
            }
            _ = try read(20)
            return true
        }

        mutating func vuiTail() throws {
            if try flag() {
                try ue()
                try ue()
            }
            if try flag() {
                _ = try read(32)
                _ = try read(32)
                _ = try flag()
            }
            let nal = try hrd()
            let vcl = try hrd()
            if nal || vcl { _ = try flag() }
            _ = try flag()
            if try flag() {
                _ = try flag()
                for _ in 0..<6 { try ue() }
            }
        }
    }
}
