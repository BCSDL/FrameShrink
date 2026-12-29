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
}
