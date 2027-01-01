import XCTest
import AVFoundation
@testable import FrameShrink

@MainActor
final class EditTests: XCTestCase {
    func testHardwareProbeRequiresPreparationAndVerifiedHardware() {
        XCTAssertEqual(CodecSupport.encoderStatus(prepared: false, hardware: true), "不可用或正忙")
        XCTAssertEqual(CodecSupport.encoderStatus(prepared: true, hardware: nil), "无法确认")
        XCTAssertEqual(CodecSupport.encoderStatus(prepared: true, hardware: false), "未使用硬件")
        XCTAssertEqual(CodecSupport.encoderStatus(prepared: true, hardware: true), "支持")
    }

    func testCompressedReaderReturnsAllMKVPictures() async throws {
        let src = try XCTUnwrap(Bundle(for: type(of: self)).url(forResource: "six", withExtension: "mkv"))
        let folder = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try FileManager.default.createDirectory(at: folder, withIntermediateDirectories: false)
        defer { try? FileManager.default.removeItem(at: folder) }
        try MKVBridge.extract(src, folder: folder)
        let times = try await movieTimes(folder.appendingPathComponent("video.mp4"))
        XCTAssertEqual(times.count, 300)
        for (i, t) in times.sorted().enumerated() {
            XCTAssertEqual(t, Double(i) / 60, accuracy: 0.00051)
        }
    }

    private func movieTimes(_ url: URL) async throws -> [Double] {
        let movie = AVURLAsset(url: url)
        let tracks = try await movie.loadTracks(withMediaType: .video)
        let reader = try AVAssetReader(asset: movie)
        let lane = AVAssetReaderTrackOutput(track: try XCTUnwrap(tracks.first), outputSettings: nil)
        lane.alwaysCopiesSampleData = false
        reader.add(lane)
        XCTAssertTrue(reader.startReading())
        var times = [Double]()
        let packets = FrameDecoder.Packets()
        while let packet = try packets.next(lane) {
            XCTAssertEqual(packet.numSamples, 1)
            times.append(CMSampleBufferGetOutputPresentationTimeStamp(packet).seconds)
        }
        XCTAssertEqual(reader.status, .completed)
        return times
    }

    func testNativeBudgetUsesDurationAndVideoBytesOnly() {
        let b: Int64 = 5_068_000
        XCTAssertEqual(VideoCompression.initialBudget(available: b, seconds: 4, native: true), 4_941_300)
        XCTAssertEqual(VideoCompression.initialBudget(available: b, seconds: 1, native: true), 4_915_960)
        XCTAssertEqual(VideoCompression.initialBudget(available: b, seconds: 120, native: true), 5_017_320)
        XCTAssertEqual(VideoCompression.initialBudget(available: b, seconds: 4, native: false), 5_017_320)
        XCTAssertEqual(VideoCompression.initialBudget(available: 5000, seconds: 4, native: true), 4500)
    }

    func testBundledCPUForReorderedHDR10MKV() async throws {
        let fixture = Bundle(for: type(of: self)).url(forResource: "six-hdr", withExtension: "mkv")
        XCTAssertEqual(fixture != nil, NativeEngine.available)
        XCTAssertEqual(CodecSupport.cpuHint.contains("libx265"), NativeEngine.available)
        guard NativeEngine.available else { return }
        let src = try XCTUnwrap(fixture)
        let limit: Int64 = 36 * 1024 * 1024
        let worker = Exporter()
        defer { worker.discard() }
        await worker.process(src, cap: limit, allowConversion: false, manual: false, cpu: true)
        let output = try XCTUnwrap(worker.product?.url, worker.status)
        let result = try XCTUnwrap(worker.encoding)
        XCTAssertFalse(result.hardware)
        XCTAssertEqual(result.encoder, VideoCompression.nativeEncoder)
        XCTAssertTrue(worker.status.contains("libx265"))
        XCTAssertEqual(result.frames, 120)
        XCTAssertTrue((1...3).contains(result.attempts))
        XCTAssertTrue(result.history.allSatisfy { $0.videoBudget > 0 && $0.seconds > 0 })
        XCTAssertTrue(result.history.dropLast().allSatisfy { Int64($0.bytes) >= limit })
        let actual = try XCTUnwrap(output.resourceValues(forKeys: [.fileSizeKey]).fileSize)
        XCTAssertEqual(result.history.last?.bytes, actual)
        XCTAssertEqual(output.pathExtension, "mkv")
        XCTAssertLessThan(Int64(try XCTUnwrap(output.resourceValues(forKeys: [.fileSizeKey]).fileSize)), limit)

        let files = FileManager.default
        let root = files.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try files.createDirectory(at: root, withIntermediateDirectories: false)
        defer { try? files.removeItem(at: root) }
        func inspect(_ source: URL, _ name: String) throws -> URL {
            let folder = root.appendingPathComponent(name)
            try files.createDirectory(at: folder, withIntermediateDirectories: false)
            try MKVBridge.extract(source, folder: folder)
            let index = try String(contentsOf: folder.appendingPathComponent("info.txt"), encoding: .utf8)
            let rows = index.split(whereSeparator: \.isNewline)
            XCTAssertEqual(rows.count, 7)
            for line in rows.dropFirst() {
                let fields = line.split(separator: " ").compactMap { Int($0) }
                XCTAssertEqual(Array(fields.dropFirst(2).prefix(2)), [48000, 8])
                XCTAssertEqual(fields.last, 1) // floating-point PCM
            }
            // Re-extraction writes these MP4 atoms from the MKV metadata
            // and HEVC SEI, rejecting inconsistent values in either source.
            let video = try Data(contentsOf: folder.appendingPathComponent("video.mp4"))
            func expect(_ id: String, _ words: [UInt16]) {
                var bytes = Data([0, 0, 0, UInt8(8 + words.count * 2)])
                bytes.append(contentsOf: id.utf8)
                for word in words {
                    bytes.append(UInt8(word >> 8))
                    bytes.append(UInt8(word & 255))
                }
                XCTAssertNotNil(video.range(of: bytes), id)
            }
            expect("mdcv", [13250,34500,7500,3000,34000,16000,15635,16450,0x0098,0x9680,0,1])
            expect("clli", [1000,400])
            let colour = Data([0,0,0,19]) + Data("colrnclx".utf8) + Data([0,9,0,16,0,9,0])
            XCTAssertNotNil(video.range(of: colour))
            for track in 0..<6 { try MKVBridge.pcm(source, folder, track) }
            return folder
        }
        let a = try inspect(src, "before"), b = try inspect(output, "after")
        let before = try await movieTimes(a.appendingPathComponent("video.mp4"))
        let after = try await movieTimes(b.appendingPathComponent("video.mp4"))
        XCTAssertNotEqual(before, before.sorted())
        XCTAssertEqual(before.count, 120)
        XCTAssertEqual(before.sorted(), after)
        for track in 0..<6 {
            let name = "\(track).pcm"
            XCTAssertTrue(files.contentsEqual(atPath: a.appendingPathComponent(name).path,
                                              andPath: b.appendingPathComponent(name).path))
        }
    }

    func testMKVCompressionAndAudioCopy() async throws {
        let src = try XCTUnwrap(Bundle(for: type(of: self)).url(forResource: "six", withExtension: "mkv"))
        let folder = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try FileManager.default.createDirectory(at: folder, withIntermediateDirectories: false)
        defer { try? FileManager.default.removeItem(at: folder) }
        let worker = Exporter()
        defer { worker.discard() }
        let limit = Int64(try XCTUnwrap(src.resourceValues(forKeys: [.fileSizeKey]).fileSize)) - 60000
        await worker.process(src, cap: limit, allowConversion: false)
        let url = try XCTUnwrap(worker.product?.url, worker.status)
        XCTAssertEqual(url.pathExtension, "mkv")
        XCTAssertLessThan(Int64(try XCTUnwrap(url.resourceValues(forKeys: [.fileSizeKey]).fileSize)), limit)
        XCTAssertEqual(worker.encoding?.frames, 300)
        for track in 0..<6 {
            let a = folder.appendingPathComponent("a\(track)")
            let b = folder.appendingPathComponent("b\(track)")
            try FileManager.default.createDirectory(at: a, withIntermediateDirectories: false)
            try FileManager.default.createDirectory(at: b, withIntermediateDirectories: false)
            try MKVBridge.pcm(src, a, track)
            try MKVBridge.pcm(url, b, track)
            let name = "\(track).pcm"
            XCTAssertTrue(FileManager.default.contentsEqual(atPath: a.appendingPathComponent(name).path,
                                                            andPath: b.appendingPathComponent(name).path))
        }
    }

    func testDefaultCompressionPreservesAudioPacketsAndVideoClock() async throws {
        let input = try fixture("strict")
        let model = Exporter()
        defer { model.discard() }
        let limit = Int64(try XCTUnwrap(input.resourceValues(forKeys: [.fileSizeKey]).fileSize) * 2 / 3)
        await model.process(input, cap: limit, allowConversion: false)
        let url = try XCTUnwrap(model.product?.url, model.status)
        XCTAssertLessThan(Int64(try XCTUnwrap(url.resourceValues(forKeys: [.fileSizeKey]).fileSize)), limit)
        let a = try await samples(input, .audio), b = try await samples(url, .audio)
        XCTAssertFalse(a.isEmpty)
        XCTAssertEqual(a.map(\.1), b.map(\.1))
        XCTAssertEqual(a.map(\.0), b.map(\.0))
        // Compare what plays. Compressed reader timestamps may still include
        // the B-frame decode offset that the movie edit list trims away.
        let p = try await displayTimes(input), q = try await displayTimes(url)
        XCTAssertEqual(p.count, 300)
        XCTAssertEqual(p.count, q.count)
        for (before, after) in zip(p, q) { XCTAssertEqual(before, after, accuracy: 0.000001) }
        XCTAssertEqual(p.count, model.encoding?.frames)
    }

    func displayTimes(_ url: URL) async throws -> [Double] {
        let asset = AVURLAsset(url: url)
        let tracks = try await asset.loadTracks(withMediaType: .video)
        let reader = try AVAssetReader(asset: asset)
        let output = AVAssetReaderTrackOutput(track: try XCTUnwrap(tracks.first), outputSettings: [
            kCVPixelBufferPixelFormatTypeKey as String: kCVPixelFormatType_420YpCbCr8BiPlanarVideoRange
        ])
        reader.add(output)
        XCTAssertTrue(reader.startReading())
        var times = [Double]()
        while let frame = output.copyNextSampleBuffer() {
            if frame.imageBuffer != nil { times.append(frame.outputPresentationTimeStamp.seconds) }
        }
        XCTAssertEqual(reader.status, .completed)
        return times
    }

    func fixture(_ name: String) throws -> URL {
        try XCTUnwrap(Bundle(for: type(of: self)).url(forResource: name, withExtension: "mp4"))
    }

    func samples(_ url: URL, _ type: AVMediaType) async throws -> [(Double, Data)] {
        let asset = AVURLAsset(url: url)
        let tracks = try await asset.loadTracks(withMediaType: type)
        let track = try XCTUnwrap(tracks.first)
        let reader = try AVAssetReader(asset: asset)
        let out = AVAssetReaderTrackOutput(track: track, outputSettings: nil)
        reader.add(out)
        XCTAssertTrue(reader.startReading())
        var frames: [(Double,Data)] = []
        while let sample = out.copyNextSampleBuffer() {
            if sample.numSamples == 0 { continue }
            let bytes = try XCTUnwrap(sample.dataBuffer)
            var data = Data(count: CMBlockBufferGetDataLength(bytes))
            let n = data.count
            if n > 0 {
                XCTAssertEqual(data.withUnsafeMutableBytes {
                    CMBlockBufferCopyDataBytes(bytes, atOffset: 0, dataLength: n, destination: $0.baseAddress!)
                }, noErr)
            }
            // A single read can contain many contiguous AAC packets. Compare
            // individual packet payloads and times, independent of chunk layout.
            var offset = 0
            for index in 0..<sample.numSamples {
                let length = CMSampleBufferGetSampleSize(sample, at: index)
                let timing = try sample.sampleTimingInfo(at: index)
                let end = offset + length
                guard end <= n else { throw ExportError.message("无效的样本长度") }
                frames.append((timing.presentationTimeStamp.seconds, data.subdata(in: offset..<end)))
                offset = end
            }
            XCTAssertEqual(offset, n)
        }
        XCTAssertEqual(reader.status, .completed)
        return frames
    }

    func pitch(_ url: URL) async throws -> Double {
        let asset = AVURLAsset(url: url)
        let tracks = try await asset.loadTracks(withMediaType: .audio)
        let track = try XCTUnwrap(tracks.first)
        let reader = try AVAssetReader(asset: asset)
        // Force mono; skip encoder priming and time-stretch attack/release at the edges.
        let out = AVAssetReaderTrackOutput(track: track, outputSettings: [
            AVFormatIDKey: kAudioFormatLinearPCM, AVLinearPCMBitDepthKey: 16,
            AVLinearPCMIsFloatKey: false, AVLinearPCMIsBigEndianKey: false,
            AVLinearPCMIsNonInterleaved: false, AVNumberOfChannelsKey: 1
        ])
        reader.add(out)
        reader.timeRange = CMTimeRange(start: CMTime(seconds: 0.25, preferredTimescale: 48000),
                                       duration: CMTime(seconds: 0.5, preferredTimescale: 48000))
        XCTAssertTrue(reader.startReading())
        var counts = 0, crossings = 0, last = Int16(0), sampleRate = 0.0
        while let sample = out.copyNextSampleBuffer() {
            if sample.numSamples == 0 { continue }
            let desc = try XCTUnwrap(sample.formatDescription)
            let asbd = try XCTUnwrap(CMAudioFormatDescriptionGetStreamBasicDescription(desc))
            sampleRate = asbd.pointee.mSampleRate
            let block = try XCTUnwrap(sample.dataBuffer)
            let n = CMBlockBufferGetDataLength(block)
            var pcm = [Int16](repeating: 0, count: n/2)
            guard !pcm.isEmpty else { continue }
            XCTAssertEqual(CMBlockBufferCopyDataBytes(block, atOffset: 0, dataLength: n, destination: &pcm), noErr)
            for value in pcm {
                if value > 0 && last <= 0 { crossings += 1 }
                last = value
            }
            counts += pcm.count
        }
        XCTAssertGreaterThan(counts, 0)
        return Double(crossings) * sampleRate / Double(max(counts,1))
    }

    func testDirectionRetainsEverythingExceptMatrixAndComposesOriginalDisplay() async throws {
        let source = try fixture("chapters")
        let original = try Data(contentsOf: source)
        let model = Exporter()
        defer { model.discard() }
        await model.process(source, cap: 0, allowConversion: false, edit: .orientation(90,.horizontal))
        let out = try XCTUnwrap(model.product?.url, model.status)
        let edited = try Data(contentsOf: out)
        XCTAssertEqual(edited.count, original.count)
        let diffs = zip(edited,original).enumerated().filter { $0.element.0 != $0.element.1 }.map(\.offset)
        XCTAssertFalse(diffs.isEmpty)
        XCTAssertLessThan(try XCTUnwrap(diffs.last) - (try XCTUnwrap(diffs.first)), 36)
        let tracks = try await AVURLAsset(url: out).loadTracks(withMediaType: .video)
        let track = try XCTUnwrap(tracks.first)
        let transform = try await track.load(.preferredTransform)
        XCTAssertEqual(transform.a, 0)
        XCTAssertEqual(transform.b, 1)
        XCTAssertEqual(transform.c, 1)
        XCTAssertEqual(transform.d, 0)
        try DisplayMatrix.rotate(out, trackID: track.trackID, degrees: 90, mirror: .horizontal)
        XCTAssertEqual(try Data(contentsOf: out), original)
        XCTAssertEqual(try Data(contentsOf: source), original)
    }

    func testRetimeHighFrameRateAndAudioPitch() async throws {
        let source = try fixture("highrate")
        let original = try await samples(source,.video)
        XCTAssertEqual(original.count, 240)
        let model = Exporter()
        defer { model.discard() }
        for (rate, change, cpu) in [(0.5,false,false),(2.0,false,false),(2.0,true,false),
                                    (0.5,false,true),(2.0,false,true),(2.0,true,true)] {
            await model.process(source, cap: 0, allowConversion: false,
                                edit: .speed(rate, changePitch: change, compress: false), cpu: cpu)
            let out = try XCTUnwrap(model.product?.url, model.status)
            let after = try await samples(out,.video)
            XCTAssertEqual(after.count, original.count)
            for (a,b) in zip(original,after) { XCTAssertEqual(b.0,a.0/rate,accuracy: 0.00001); XCTAssertEqual(b.1,a.1) }
            let hz = try await pitch(out)
            XCTAssertEqual(hz,change ? 440*rate : 440,accuracy: 12)
            let duration = try await AVURLAsset(url: out).load(.duration).seconds
            XCTAssertEqual(duration,2/rate,accuracy: 0.06)
        }
    }

    func testCompressionWithSpeedUsesFinalBytesAndDuration() async throws {
        let source = try fixture("source")
        let bytes = try XCTUnwrap(source.resourceValues(forKeys: [.fileSizeKey]).fileSize)
        let cap = Int64(bytes * 9 / 10)
        let model = Exporter()
        defer { model.discard() }
        await model.process(source,cap: cap,allowConversion: true,edit: .speed(2,changePitch: false,compress: true))
        let out = try XCTUnwrap(model.product?.url, model.status)
        let size = try XCTUnwrap(out.resourceValues(forKeys: [.fileSizeKey]).fileSize)
        XCTAssertGreaterThan(size,0)
        XCTAssertLessThan(Int64(size),cap)
        let duration = try await AVURLAsset(url: out).load(.duration).seconds
        XCTAssertEqual(duration,3,accuracy: 0.12)
    }

    func testChapterTimesAndTitles() async throws {
        let source = try fixture("chapters")
        let model = Exporter()
        defer { model.discard() }
        await model.process(source, cap: 0, allowConversion: false, edit: .speed(0.5, changePitch: false, compress: false))
        let out = try XCTUnwrap(model.product?.url, model.status)
        let groups = try MovieTimeline.readChapters(out)
        XCTAssertEqual(groups.count, 2)
        for (index, group) in groups.enumerated() {
            XCTAssertEqual(group.ticks, UInt64(index)*20_000_000)
            XCTAssertEqual(String(decoding: group.title, as: UTF8.self),index == 0 ? "First" : "Second")
        }
    }

    func testCaptionsMoveWithVideo() async throws {
        let source = try fixture("captions")
        let original = try await samples(source,.subtitle)
        XCTAssertGreaterThanOrEqual(original.count, 2)
        let model = Exporter()
        defer { model.discard() }
        await model.process(source,cap: 0,allowConversion: false,edit: .speed(2,changePitch: false,compress: false))
        let out = try XCTUnwrap(model.product?.url, model.status)
        let after = try await samples(out,.subtitle)
        XCTAssertEqual(after.count, original.count)
        for (a,b) in zip(original,after) { XCTAssertEqual(a.0/2,b.0,accuracy: 0.001); XCTAssertEqual(a.1,b.1) }
    }
}
