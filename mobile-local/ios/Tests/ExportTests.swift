import XCTest
@testable import FrameShrink

@MainActor
final class ExportTests: XCTestCase {
    func testCopyAndStrictUpperLimit() async throws {
        let clip = try XCTUnwrap(Bundle(for: type(of: self)).url(forResource: "source", withExtension: "mp4"))
        let bytes = try Data(contentsOf: clip)
        let model = Exporter()
        defer { model.discard() }
        await model.process(clip, cap: Int64(bytes.count + 1), allowConversion: false)
        let copied = try XCTUnwrap(model.product?.url, model.status)
        XCTAssertEqual(try Data(contentsOf: copied), bytes)
        await model.process(clip, cap: Int64(bytes.count), allowConversion: false)
        XCTAssertNil(model.product)
        XCTAssertFalse(FileManager.default.fileExists(atPath: copied.path))
        XCTAssertEqual(try Data(contentsOf: clip), bytes)
    }

    func testCompatibleMP4ExportsUnderCap() async throws {
        let clip = try XCTUnwrap(Bundle(for: type(of: self)).url(forResource: "source", withExtension: "mp4"))
        let size = try XCTUnwrap(clip.resourceValues(forKeys: [.fileSizeKey]).fileSize)
        let cap = Int64(size * 9 / 10)
        let model = Exporter()
        defer { model.discard() }
        await model.process(clip, cap: cap, allowConversion: true)
        let output = try XCTUnwrap(model.product?.url, model.status)
        let bytes = try XCTUnwrap(output.resourceValues(forKeys: [.fileSizeKey]).fileSize)
        XCTAssertGreaterThan(bytes, 0)
        XCTAssertLessThan(Int64(bytes), cap)
    }
}
