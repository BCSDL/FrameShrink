import XCTest
import AVFoundation
@testable import FrameShrink

@MainActor
final class WatchedFolderTests: XCTestCase {
    private let preset = FolderPreset(operation:"size", cap:20*1024*1024, conversion:false,
                                      speed:1, pitch:false, degrees:0, mirror:"无")

    func testNewRecordingIsStableBeforeExportAndSurvivesRestartWithoutDuplicates() async throws {
        let fs = FileManager.default
        let root = fs.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        let source = root.appendingPathComponent("recordings")
        try fs.createDirectory(at:source,withIntermediateDirectories:true)
        defer { try? fs.removeItem(at:root) }
        let fixture = try XCTUnwrap(Bundle(for:type(of:self)).url(forResource:"source",withExtension:"mp4"))
        let bytes = try Data(contentsOf:fixture)
        try bytes.write(to:source.appendingPathComponent("before.mp4"))
        let state = root.appendingPathComponent("settings.json")
        let w = FolderWatch(stateFile:state, settle:10)
        try await w.configure(source:source, output:.child, custom:nil, preset:preset)
        let start = Date()
        let path = source.appendingPathComponent("recording.mp4")
        let output = source.appendingPathComponent("FrameShrink")
        let product = output.appendingPathComponent("recording_processed.mp4")
        try bytes.prefix(64).write(to:path)
        await w.tick(now:start)
        try bytes.write(to:path)
        await w.tick(now:start.addingTimeInterval(7))
        await w.tick(now:start.addingTimeInterval(15))
        XCTAssertFalse(fs.fileExists(atPath:product.path))
        try w.togglePause()
        await w.tick(now:start.addingTimeInterval(30))
        XCTAssertFalse(fs.fileExists(atPath:product.path))
        try w.togglePause()
        await w.tick(now:start.addingTimeInterval(31))
        XCTAssertTrue(fs.fileExists(atPath:product.path), w.status)
        XCTAssertEqual(try Data(contentsOf:product), bytes)
        XCTAssertFalse(fs.fileExists(atPath:output.appendingPathComponent("before_processed.mp4").path))
        let modified = try product.resourceValues(forKeys:[.contentModificationDateKey]).contentModificationDate
        // Simulate a termination after publishing the file but before the final queue write.
        var raw = try XCTUnwrap(JSONSerialization.jsonObject(with: Data(contentsOf:state)) as? [String:Any])
        var entries = try XCTUnwrap(raw["entries"] as? [String:[String:Any]])
        entries["recording.mp4"]?["state"] = "pending"
        raw["entries"] = entries
        try JSONSerialization.data(withJSONObject:raw).write(to:state,options:.atomic)
        let relaunched = FolderWatch(stateFile:state, settle:0)
        XCTAssertTrue(relaunched.enabled)
        await relaunched.tick(now:start.addingTimeInterval(60))
        XCTAssertTrue(relaunched.status.contains("恢复成品"), relaunched.status)
        XCTAssertEqual(try fs.contentsOfDirectory(atPath:output.path), [product.lastPathComponent])
        XCTAssertEqual(try product.resourceValues(forKeys:[.contentModificationDateKey]).contentModificationDate, modified)
    }

    func testCustomDirectoryAndSavedOrientationPreset() async throws {
        let fs = FileManager.default
        let root = fs.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        let source = root.appendingPathComponent("source"), output = root.appendingPathComponent("custom")
        for dir in [source,output] { try fs.createDirectory(at:dir,withIntermediateDirectories:true) }
        defer { try? fs.removeItem(at:root) }
        let clip = try XCTUnwrap(Bundle(for:type(of:self)).url(forResource:"source",withExtension:"mp4"))
        let w = FolderWatch(stateFile:root.appendingPathComponent("state"),settle:0)
        var orient = preset
        orient.operation = "orient"; orient.degrees = 90
        try await w.configure(source:source,output:.custom,custom:output,preset:orient,startMinute:1320,endMinute:420)
        try fs.copyItem(at:clip,to:source.appendingPathComponent("film.mp4"))
        try Data([42]).write(to:output.appendingPathComponent("film_processed.mp4"))
        let noon = try XCTUnwrap(Calendar.current.date(bySettingHour:12,minute:0,second:0,of:Date()))
        let late = try XCTUnwrap(Calendar.current.date(bySettingHour:23,minute:0,second:0,of:noon))
        await w.tick(now:noon)
        await w.tick(now:noon)
        XCTAssertEqual(w.status, "等待允许启动的时间段")
        XCTAssertEqual(try fs.contentsOfDirectory(atPath:output.path), ["film_processed.mp4"])
        await w.tick(now:late)
        let result = output.appendingPathComponent("film_processed_2.mp4")
        XCTAssertTrue(fs.fileExists(atPath:result.path), w.status)
        let tracks = try await AVURLAsset(url:result).loadTracks(withMediaType:.video)
        let track = try XCTUnwrap(tracks.first)
        let transform = try await track.load(.preferredTransform)
        XCTAssertEqual(abs(transform.b),1)
        XCTAssertEqual(try Data(contentsOf:output.appendingPathComponent("film_processed.mp4")),Data([42]))
        try w.disable()
        XCTAssertFalse(w.enabled)
    }
}
