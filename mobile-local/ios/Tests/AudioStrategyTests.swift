import XCTest
import AVFoundation
@testable import FrameShrink

final class AudioStrategyTests: XCTestCase {
    private typealias Track = AudioStrategy.Track

    func testMKVDefaultDurationRestoredOnlyWithIdenticalFrameStarts() throws {
        func table(_ pairs: UInt32...) -> Data {
            var result = Data()
            for word in [0, UInt32(pairs.count / 2)] + pairs {
                var big = word.bigEndian
                withUnsafeBytes(of: &big) { result.append(contentsOf: $0) }
            }
            return result
        }
        // 90 kHz timeline. B frames are stored as 0,3,1,2. Presentation
        // intervals 17,16,17 ms are rounded, final 1/60 s is exact.
        let original = table(1,1530, 1,1440, 1,1530, 1,1500)
        let reordered = table(1,1530, 1,4500, 1,90, 1,0)
        func check(_ encoded: Data, delay: UInt64 = 1530) throws {
            try MovieTimeline.checkFinalDelta(original: original, composition: reordered,
                                              encoded: encoded, count: 4, duration: 6000, delay: delay)
        }
        let writer = table(1,1530, 1,1440, 2,1530)
        try check(writer)
        XCTAssertThrowsError(try check(writer, delay: 1529))
        XCTAssertThrowsError(try check(table(1,1530, 1,1441, 1,1529, 1,1530)))
        XCTAssertThrowsError(try check(table(1,1530, 1,1440, 1,1530)))
    }

    func testAutomaticThresholdsAndPreservedPrimary() throws {
        let tracks = [Track(bytes: 30, isDefault: false), Track(bytes: 12, isDefault: true)]
        func auto(_ available: Int64) throws -> AudioStrategy.Plan {
            try AudioStrategy.plan(tracks, fileBytes: 230, overhead: 10, cap: available + 11, policy: .auto)
        }
        XCTAssertEqual(try auto(120).actions, [.copy, .copy])  // 35%
        XCTAssertEqual(try auto(119).policy, .proportional)
        XCTAssertEqual(try auto(71).policy, .proportional)
        XCTAssertEqual(try auto(70).actions, [.drop, .encode(10)])  // 60%
        XCTAssertEqual(try auto(70).budget, 10)
        XCTAssertEqual(try auto(100).actions, [.encode(12), .encode(5)])
    }

    func testHighChannelCopyAndLargeFiles() throws {
        let tracks = Array(repeating: Track(bytes: 2_000_000_000, isDefault: false), count: 6)
        let source: Int64 = 32_000_000_000, limit: Int64 = 21_000_000_000
        let copy = try AudioStrategy.plan(tracks, fileBytes: source, overhead: 1000, cap: limit,
                                          policy: .copy)
        XCTAssertEqual(copy.actions, Array(repeating: .copy, count: 6))
        let proportional = try AudioStrategy.plan(tracks, fileBytes: source, overhead: 1000, cap: limit,
                                                  policy: .auto)
        XCTAssertEqual(proportional.policy, .proportional)
        XCTAssertEqual(proportional.budget, 7_874_999_624)
        XCTAssertThrowsError(try AudioStrategy.bitrates(budget: 1_000_000, seconds: 4, sampleRate: 48000, channels: 8))
        XCTAssertThrowsError(try AudioStrategy.bitrates(budget: 120, seconds: 4, sampleRate: 48000, channels: 2))
    }

    func testMovieAACBudgetAndClock() async throws {
        let clip = try XCTUnwrap(Bundle(for: type(of: self)).url(forResource: "strict", withExtension: "mp4"))
        let folder = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString, isDirectory: true)
        try FileManager.default.createDirectory(at: folder, withIntermediateDirectories: false)
        defer { try? FileManager.default.removeItem(at: folder) }
        let original = try MovieTimeline.audioIndex(clip)
        XCTAssertEqual(original.count, 1)
        let limit = Int64(320_000)
        let result = try await AudioStrategy.prepareMovie(source: clip, folder: folder, cap: limit, policy: .emergency)
        XCTAssertNotEqual(result, clip)
        let final = try MovieTimeline.audioIndex(result)
        XCTAssertEqual(original.map(\.id), final.map(\.id))
        XCTAssertLessThan(try XCTUnwrap(final.first).bytes, try XCTUnwrap(original.first).bytes)
        try AudioStrategy.verifyMovie(result, source: clip, cap: limit, policy: .emergency)
        let tracks = try await AVURLAsset(url: result).loadTracks(withMediaType: .video)
        let frames = try await XCTUnwrap(tracks.first).load(.nominalFrameRate)
        XCTAssertEqual(frames, 60, accuracy: 0.01)
    }

    func testCopyNeedsNoCodecOrTemporaryFiles() async throws {
        let clip = try XCTUnwrap(Bundle(for: type(of: self)).url(forResource: "strict", withExtension: "mp4"))
        let unused = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        for policy in [AudioPolicy.copy, .auto] {
            for system in [true, false] {
                let output = try await AudioStrategy.prepareMovie(source: clip, folder: unused, cap: 2_000_000,
                                                                 policy: policy, allowSystemAudio: system)
                XCTAssertEqual(output, clip)
            }
        }
        XCTAssertFalse(FileManager.default.fileExists(atPath: unused.path))
    }

    func testMKVEmergencyKeepsOneAACTrackAtOriginalRate() async throws {
        let clip = try XCTUnwrap(Bundle(for: type(of: self)).url(forResource: "six", withExtension: "mkv"))
        let folder = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try FileManager.default.createDirectory(at: folder, withIntermediateDirectories: false)
        defer { try? FileManager.default.removeItem(at: folder) }
        let output = folder.appendingPathComponent("single.mkv")
        let limit: Int64 = 1_200_000
        let result = try await MKVBridge.run(clip, output: output, cap: limit, policy: .emergency,
                                             cpu: true) { _, _, _ in }
        XCTAssertEqual(result.frames, 300)
        let bytes = try XCTUnwrap(output.resourceValues(forKeys: [.fileSizeKey]).fileSize)
        XCTAssertLessThan(Int64(bytes), limit)
        try MKVBridge.extract(output, folder: folder)
        let info = try String(contentsOf: folder.appendingPathComponent("info.txt"), encoding: .utf8)
        let rows = info.split(whereSeparator: \.isNewline).map { $0.split(separator: " ").compactMap { Int64($0) } }
        XCTAssertEqual(rows.count, 2)
        let head = try XCTUnwrap(rows.first), track = try XCTUnwrap(rows.last)
        XCTAssertEqual(head.last, 1)
        XCTAssertEqual(Array(track.suffix(4)), [48000,2,1,0])
        let audio = try XCTUnwrap(track.dropFirst().first)
        XCTAssertGreaterThan(audio, 0)
        XCTAssertLessThanOrEqual(audio, limit * 15 / 100)
        let container = try Data(contentsOf: output)
        XCTAssertNotNil(container.range(of: Data("A_AAC".utf8)))
        XCTAssertNil(container.range(of: Data("A_PCM/FLOAT/IEEE".utf8)))
    }

    func testCPUAudioAndCompressedTrackExtraction() async throws {
        let clip = try XCTUnwrap(Bundle(for: type(of: self)).url(forResource: "strict", withExtension: "mp4"))
        let folder = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString, isDirectory: true)
        try FileManager.default.createDirectory(at: folder, withIntermediateDirectories: false)
        defer { try? FileManager.default.removeItem(at: folder) }
        let original = try XCTUnwrap(MovieTimeline.audioIndex(clip).first)
        let isolated = folder.appendingPathComponent("isolated.m4a")
        try MovieTimeline.extractAudio(clip, id: original.id, output: isolated)
        XCTAssertEqual(try MovieTimeline.audioIndex(isolated).first?.bytes, original.bytes)
        var frames = 0
        try AudioStrategy.decodeAudio(isolated, rate: 48000, channels: 2, hardware: false) { chunk in
            XCTAssertEqual(chunk.count % 8, 0)
            frames += chunk.count / 8
        }
        XCTAssertGreaterThanOrEqual(frames, 240_000)
        XCTAssertLessThan(frames, 240_000 + 2048)
        let window = try MovieTimeline.decodedAACWindow(isolated, samples: Int64(frames), rate: 48000)
        XCTAssertEqual(window.count, 240_000)
        let untrimmed = try MovieTimeline.decodedAACWindow(isolated, samples: 241_664, rate: 48000)
        XCTAssertEqual(untrimmed.start, 1024)
        XCTAssertEqual(untrimmed.count, 240_000)
        let trimmed = try MovieTimeline.decodedAACWindow(isolated, samples: 240_000, rate: 48000)
        XCTAssertEqual(trimmed.start, 0)
        XCTAssertEqual(trimmed.count, 240_000)
        XCTAssertThrowsError(try MovieTimeline.decodedAACWindow(isolated, samples: 239_999, rate: 48000))
        let result = try await AudioStrategy.prepareMovie(source: clip, folder: folder, cap: 320_000,
                                                         policy: .emergency, allowSystemAudio: false)
        XCTAssertNotEqual(result, clip)
        try AudioStrategy.verifyMovie(result, source: clip, cap: 320_000, policy: .emergency)
    }
}
