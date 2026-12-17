import XCTest
@testable import FrameShrink

final class NativeEngineTests: XCTestCase {
    func testCancelAfterFirstNativePacketAndRejectExistingFiles() async throws {
        guard NativeEngine.available else { return }
        let files = FileManager.default
        let fixture = try XCTUnwrap(Bundle(for: type(of: self)).url(forResource: "six-hdr", withExtension: "mkv"))
        let folder = files.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try files.createDirectory(at: folder, withIntermediateDirectories: false)
        defer { try? files.removeItem(at: folder) }
        try MKVBridge.extract(fixture, folder: folder)
        let input = folder.appendingPathComponent("video.mp4")
        let output = folder.appendingPathComponent("native.mp4")
        let task = Task {
            try await NativeEngine.encode(input: input, output: output, rate: 750000,
                                          tenBit: true, hevc: true) { count, _ in
                if count > 0 { withUnsafeCurrentTask { $0?.cancel() } }
            }
        }
        do {
            try await task.value
            XCTFail("Cancellation in the frame callback must stop the native task")
        } catch is CancellationError {}
        XCTAssertTrue(task.isCancelled)
        XCTAssertFalse(files.fileExists(atPath: output.path))
        XCTAssertTrue(files.fileExists(atPath: input.path))

        let existing = Data("unchanged".utf8)
        try existing.write(to: output, options: .withoutOverwriting)
        do {
            try await NativeEngine.encode(input: input, output: output, rate: 750000,
                                          tenBit: true, hevc: true) { _, _ in }
            XCTFail("Existing files must not be overwritten")
        } catch is ExportError {}
        XCTAssertEqual(try Data(contentsOf: output), existing)
    }
}
