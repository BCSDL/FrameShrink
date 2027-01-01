import AVFoundation
import XCTest
@testable import FrameShrink

final class SplitTests: XCTestCase {
    private func video(_ url: URL) async throws -> [Data] {
        let asset = AVURLAsset(url: url)
        let tracks = try await asset.loadTracks(withMediaType: .video)
        let reader = try AVAssetReader(asset: asset)
        let output = AVAssetReaderTrackOutput(track: try XCTUnwrap(tracks.first), outputSettings: nil)
        reader.add(output)
        XCTAssertTrue(reader.startReading())
        var frames: [Data] = []
        while let sample = output.copyNextSampleBuffer() {
            guard sample.numSamples > 0 else { continue }
            let block = try XCTUnwrap(sample.dataBuffer)
            let n = CMBlockBufferGetDataLength(block)
            var data = Data(count: n)
            let rc = data.withUnsafeMutableBytes {
                CMBlockBufferCopyDataBytes(block, atOffset: 0, dataLength: n, destination: $0.baseAddress!)
            }
            XCTAssertEqual(rc, noErr)
            frames.append(data)
        }
        XCTAssertEqual(reader.status, .completed)
        return frames
    }

    func testSplitTimingsAndPayload() async throws {
        let source = try XCTUnwrap(Bundle(for: type(of: self)).url(forResource: "segments", withExtension: "mp4"))
        let fm = FileManager.default
        let dir = fm.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        defer { try? fm.removeItem(at: dir) }
        XCTAssertThrowsError(try NativeSplit.run(source, into: dir, bytes: 100, micros: 0) { _ in })
        XCTAssertFalse(fm.fileExists(atPath: dir.path))
        let checkpoint = fm.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        defer { try? fm.removeItem(at: checkpoint) }
        let n = try NativeSplit.run(source, into: dir, bytes: 0, micros: 2_100_000, checkpoint: checkpoint) { _ in }
        XCTAssertEqual(n, 3)
        var frames: [Data] = []
        for i in 1...n {
            let part = dir.appendingPathComponent(String(format: "part-%05d.mp4", Int32(i)))
            let duration = try await AVURLAsset(url: part).load(.duration)
            XCTAssertLessThanOrEqual(duration.seconds, 2.1)
            frames += try await video(part)
        }
        let original = try await video(source)
        XCTAssertEqual(frames.count, 180)
        XCTAssertTrue(frames == original)
    }

    @MainActor
    func testOrderedMergeAndRejectIncompatibleThirdClip() async throws {
        let bundle = Bundle(for: type(of: self))
        let source = try XCTUnwrap(bundle.url(forResource: "segments", withExtension: "mp4"))
        let mismatch = try XCTUnwrap(bundle.url(forResource: "highrate", withExtension: "mp4"))
        let files = FileManager.default
        let dir = files.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        let model = Exporter()
        defer { model.discard(); try? files.removeItem(at: dir) }
        let original = try await video(source)
        let count = try NativeSplit.run(source, into: dir, bytes: 0, micros: 2_100_000) { _ in }
        XCTAssertEqual(count, 3)
        let ordered = [3, 1, 2].map { dir.appendingPathComponent(String(format: "part-%05d.mp4", Int32($0))) }
        var expected = [Data]()
        for part in ordered { expected += try await video(part) }
        XCTAssertFalse(expected == original)
        await model.merge(ordered)
        let product = try XCTUnwrap(model.product?.url, model.status)
        let result = try await video(product)
        XCTAssertTrue(result == expected)
        await model.merge([ordered[0], ordered[1], mismatch])
        XCTAssertNil(model.product)
        XCTAssertFalse(files.fileExists(atPath: product.path))
        let after = try await video(source)
        XCTAssertTrue(after == original)
    }

    @MainActor
    func testMergeThenSplitAndMirror() async throws {
        let clip = try XCTUnwrap(Bundle(for: type(of: self)).url(forResource: "segments", withExtension: "mp4"))
        let model = Exporter()
        defer { model.discard() }
        let sources = [clip, clip, clip]
        let packets = try await video(clip)
        let expected = packets + packets + packets
        await model.split(clip, bytes: 0, micros: 2_100_000, merging: sources)
        let folder = try XCTUnwrap(model.product?.url, model.status)
        var frames = [Data]()
        let files = try FileManager.default.contentsOfDirectory(atPath: folder.path).sorted()
        XCTAssertEqual(files.count, 9)
        for file in files { frames += try await video(folder.appendingPathComponent(file)) }
        XCTAssertTrue(frames == expected)
        await model.process(clip, cap: 0, allowConversion: false, edit: .orientation(90, .horizontal), merging: sources)
        let mirrored = try XCTUnwrap(model.product?.url, model.status)
        let outputFrames = try await video(mirrored)
        XCTAssertTrue(outputFrames == expected)
        XCTAssertFalse(FileManager.default.fileExists(atPath: folder.path))
    }

    @MainActor
    func testMergeThenRetimeAndCompress() async throws {
        let bundle = Bundle(for: type(of: self))
        let clip = try XCTUnwrap(bundle.url(forResource: "segments", withExtension: "mp4"))
        let model = Exporter()
        defer { model.discard() }
        let original = try await video(clip)
        let sources = [clip, clip]
        for rate in [0.5, 2.0] {
            await model.process(clip, cap: 0, allowConversion: false,
                                edit: .speed(rate, changePitch: false, compress: false), merging: sources)
            let output = try XCTUnwrap(model.product?.url, model.status)
            let actual = try await video(output)
            XCTAssertTrue(actual == original + original)
            let duration = try await AVURLAsset(url: output).load(.duration).seconds
            XCTAssertEqual(duration, 12 / rate, accuracy: 0.06)
        }

        let movie = try XCTUnwrap(bundle.url(forResource: "source", withExtension: "mp4"))
        let size = try XCTUnwrap(movie.resourceValues(forKeys: [.fileSizeKey]).fileSize)
        let cap = Int64(size * 18 / 10)
        for rate in [1.0, 2.0] {
            let edit: MovieEdit = rate == 1 ? .none : .speed(rate, changePitch: false, compress: true)
            await model.process(movie, cap: cap, allowConversion: true, edit: edit, merging: [movie, movie])
            let output = try XCTUnwrap(model.product?.url, model.status)
            let bytes = try XCTUnwrap(output.resourceValues(forKeys: [.fileSizeKey]).fileSize)
            XCTAssertGreaterThan(bytes, 0)
            XCTAssertLessThan(Int64(bytes), cap)
            let duration = try await AVURLAsset(url: output).load(.duration).seconds
            XCTAssertEqual(duration, 12 / rate, accuracy: 0.12)
        }
    }
}
