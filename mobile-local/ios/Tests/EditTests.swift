import XCTest
import AVFoundation
@testable import FrameShrink

@MainActor
final class EditTests: XCTestCase {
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
        let p = try await samples(input, .video), q = try await samples(url, .video)
        XCTAssertEqual(p.map(\.0).sorted(), q.map(\.0).sorted())
        XCTAssertEqual(p.count, model.encoding?.frames)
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
            frames.append((sample.presentationTimeStamp.seconds, data))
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
        for (rate, change) in [(0.5,false),(2.0,false),(2.0,true)] {
            await model.process(source, cap: 0, allowConversion: false, edit: .speed(rate, changePitch: change, compress: false))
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
