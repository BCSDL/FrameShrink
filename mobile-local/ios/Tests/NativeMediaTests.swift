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

    func testResumableCompressionAndInvalidCheckpoint() async throws {
        guard NativeEngine.available else { throw XCTSkip("Bundled codecs unavailable") }
        let input = try fixture("segments","mp4")
        let folder = try temporary()
        let fs = FileManager.default
        defer { try? fs.removeItem(at:folder) }
        let cache = try ResumeStore.directory(input,settings:"test-cpu",base:folder)
        let first = folder.appendingPathComponent("first.mp4")
        let second = folder.appendingPathComponent("second.mp4")
        let encoded = try await VideoCompression.run(input, output:first, cap:1_900_000, cpu:true,
                                                     checkpoint:cache, segmentSeconds:2) { _,_,_ in }
        XCTAssertEqual(encoded.frames,180)
        let files = try fs.contentsOfDirectory(at:cache,includingPropertiesForKeys:nil)
            .filter { $0.pathExtension == "mp4" }.sorted { $0.path < $1.path }
        XCTAssertGreaterThanOrEqual(files.count,3)
        let keep = try XCTUnwrap(files.first)
        let broken = try XCTUnwrap(files.last)
        let sentinel = Date(timeIntervalSince1970:1000000000)
        try fs.setAttributes([.modificationDate:sentinel],ofItemAtPath:keep.path)
        try Data([1]).write(to:broken)
        let resumed = try await VideoCompression.run(input,output:second,cap:1_900_000,cpu:true,
                                                     checkpoint:cache,segmentSeconds:2) { _,_,_ in }
        XCTAssertEqual(resumed.frames,180)
        let modified = try fs.attributesOfItem(atPath:keep.path)[.modificationDate] as? Date
        XCTAssertEqual(modified,sentinel)
        XCTAssertGreaterThan(try Data(contentsOf:broken).count,1)
        XCTAssertEqual(try MovieTimeline.audioIndex(second).count,0)
    }

    func testResumableHEVCWithRoundedFinalGroup() async throws {
        guard NativeEngine.available else { throw XCTSkip("Bundled codecs unavailable") }
        let input = try fixture("rounded-hdr","mkv")
        let folder = try temporary()
        let fs = FileManager.default
        defer { try? fs.removeItem(at:folder) }
        try MKVBridge.extract(input,folder:folder)
        let movie = folder.appendingPathComponent("video.mp4")
        let cache = try ResumeStore.directory(input,settings:"hevc",base:folder)
        let output = folder.appendingPathComponent("result.mp4")
        let encoded = try await VideoCompression.run(movie,output:output,cap:1_900_000,cpu:true,
            mkvVideo:true,checkpoint:cache,segmentSeconds:2) { _,_,_ in }
        XCTAssertEqual(encoded.frames,135)
        let files = try fs.contentsOfDirectory(at:cache,includingPropertiesForKeys:nil)
        XCTAssertEqual(files.filter { $0.pathExtension == "mp4" }.count,3)
        let data = try Data(contentsOf:output)
        XCTAssertNotNil(data.range(of:Data("mdcv".utf8)))
        XCTAssertNotNil(data.range(of:Data("clli".utf8)))
    }

    func testLosslessMovieEncoders() async throws {
        guard NativeEngine.available else { throw XCTSkip("Bundled codecs unavailable") }
        let folder = try temporary()
        defer { try? FileManager.default.removeItem(at:folder) }
        let input = try fixture("main8","mov")
        for encoder in [MovieAudioEncoder.alac, .flac] {
            let source = encoder == .alac ? input : try fixture("stereo24","mov")
            let track = try XCTUnwrap(MovieTimeline.audioIndex(source).first?.id)
            let destination = folder.appendingPathComponent(encoder.name + ".m4a")
            let rendered = try NativeEngine.renderAudio(input:source, track:Int(track), mkv:false,
                output:destination,encoder:.aac,sampleRate:48000,channels:encoder == .alac ? 6 : 2,
                bitrate:1,movie:encoder)
            XCTAssertEqual(rendered.samples,96000)
            XCTAssertEqual(rendered.skip,0)
            XCTAssertEqual(try MovieTimeline.audioIndex(destination).count,1)
        }
        let result = try await AudioStrategy.prepareMovie(source:input,folder:folder,cap:750000,
                                                          policy:.emergency,allowSystemAudio:false,encoder:.alac)
        XCTAssertNotEqual(input,result)
        try AudioStrategy.verifyMovie(result,source:input,cap:750000,policy:.emergency)
    }

    func testRejectChangingOrDynamicInBandHDR() throws {
        var hdr = StaticHDR()
        try hdr.readSEI(Data([144,4,3,232,1,144,128]))
        XCTAssertEqual(hdr.values["clli"],Data([3,232,1,144]))
        XCTAssertThrowsError(try hdr.readSEI(Data([144,4,3,232,1,143,128])))
        XCTAssertThrowsError(try hdr.readSEI(Data([4,4,0xb5,0,0x3c,0,0x80])))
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
