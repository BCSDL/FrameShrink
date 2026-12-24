import XCTest
@testable import FrameShrink

final class NativeMediaTests: XCTestCase {
    private func fixture(_ name: String, _ ext: String) throws -> URL {
        try XCTUnwrap(Bundle(for: type(of: self)).url(forResource: name, withExtension: ext))
    }

    private func temporary() throws -> URL {
        let url = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try FileManager.default.createDirectory(at: url, withIntermediateDirectories: false)
        return url
    }

    func testNativeMovieCodecsAndTrackClocks() async throws {
        guard NativeEngine.available else { throw XCTSkip("Bundled codecs unavailable") }
        let folder = try temporary()
        defer { try? FileManager.default.removeItem(at: folder) }
        for (name, ext, frames, encoder) in [("strict", "mp4", 300, "libx264"), ("main8", "mov", 60, "libx265")] {
            let input = try fixture(name, ext)
            let output = folder.appendingPathComponent("result." + ext)
            let result = try await VideoCompression.run(input, output: output, cap: 1_900_000, cpu: true) { _, _, _ in }
            XCTAssertTrue(result.encoder.contains(encoder))
            XCTAssertFalse(result.hardware)
            XCTAssertEqual(result.frames, frames)
            XCTAssertEqual(try MovieTimeline.audioIndex(input).map(\.bytes), try MovieTimeline.audioIndex(output).map(\.bytes))
        }
    }

    func testFFmpegMovieAACTranscode() async throws {
        guard NativeEngine.available else { throw XCTSkip("Bundled codecs unavailable") }
        let folder = try temporary()
        defer { try? FileManager.default.removeItem(at: folder) }
        let input = try fixture("strict", "mp4")
        let converted = try await AudioStrategy.prepareMovie(source: input, folder: folder, cap: 320_000,
                                                            policy: .emergency, allowSystemAudio: false)
        XCTAssertNotEqual(input, converted)
        try AudioStrategy.verifyMovie(converted, source: input, cap: 320_000, policy: .emergency)
    }

    func testSurroundReplacementAndRemux() async throws {
        guard NativeEngine.available else { throw XCTSkip("Bundled codecs unavailable") }
        let folder = try temporary()
        defer { try? FileManager.default.removeItem(at: folder) }
        let input = try fixture("audio6", "mkv")
        for (i, encoder) in MKVAudioEncoder.allCases.enumerated() {
            let url = folder.appendingPathComponent("\(i).m4a")
            let result = try NativeEngine.renderAudio(input: input, track: i, mkv: true, output: url, encoder: encoder,
                                                      sampleRate: 48000, channels: 6, bitrate: 448_000)
            XCTAssertTrue((95_000...98_000).contains(result.samples))
            XCTAssertEqual(result.skip, encoder == .aac ? 1024 : 256)
            XCTAssertEqual(try MovieTimeline.audioIndex(url).count, 1)
        }

        let original = try fixture("six", "mkv")
        for (encoder, marker) in [(MKVAudioEncoder.ac3, "A_AC3"), (.eac3, "A_EAC3")] {
            let output = folder.appendingPathComponent(marker + ".mkv")
            let result = try await MKVBridge.run(original, output: output, cap: 1_200_000, policy: .emergency,
                                                 cpu: true, audioEncoder: encoder) { _, _, _ in }
            XCTAssertEqual(result.frames, 300)
            XCTAssertTrue(result.encoder.contains("libx264"))
            XCTAssertNotNil(try Data(contentsOf: output).range(of: Data(marker.utf8)))
        }
    }

    func testNativeRangeChecks() throws {
        XCTAssertThrowsError(try AudioStrategy.nativeBitrates(.ac3, budget: 100_000, seconds: 2,
                                                              sampleRate: 96000, channels: 2))
        XCTAssertThrowsError(try AudioStrategy.nativeBitrates(.eac3, budget: 100_000, seconds: 2,
                                                              sampleRate: 48000, channels: 8))
        XCTAssertThrowsError(try AudioStrategy.nativeBitrates(.aac, budget: 500, seconds: 60,
                                                              sampleRate: 48000, channels: 8))
        XCTAssertEqual(try AudioStrategy.nativeBitrates(.aac, budget: 500_000, seconds: 2,
                                                       sampleRate: 48000, channels: 8).first, 1_280_000)
    }
}
