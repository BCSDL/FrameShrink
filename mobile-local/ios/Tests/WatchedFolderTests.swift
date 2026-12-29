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
        XCTAssertTrue(w.upgradeBusy)
        try bytes.write(to:path)
        await w.tick(now:start.addingTimeInterval(7))
        await w.tick(now:start.addingTimeInterval(15))
        XCTAssertFalse(fs.fileExists(atPath:product.path))
        try w.togglePause()
        XCTAssertFalse(w.upgradeBusy)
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
    func testVerifiedOutputSurvivesWriteFailureAndRelaunch() async throws {
        let fs = FileManager.default
        let root = fs.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        let source = root.appendingPathComponent("videos")
        try fs.createDirectory(at:source, withIntermediateDirectories:true)
        defer { try? fs.removeItem(at:root) }
        let state = root.appendingPathComponent("queue.json")
        let watch = FolderWatch(stateFile:state, settle:0)
        try await watch.configure(source:source, output:.child, custom:nil, preset:preset)
        let clip = try XCTUnwrap(Bundle(for:type(of:self)).url(forResource:"source",withExtension:"mp4"))
        let path = source.appendingPathComponent("new.mp4")
        try fs.copyItem(at:clip,to:path)
        let blocked = source.appendingPathComponent("FrameShrink")
        try Data([42]).write(to:blocked)
        await watch.tick()
        await watch.tick()
        XCTAssertEqual(watch.failures.count, 1, watch.status)
        let saved = try XCTUnwrap(watch.retained.first)
        let retained = try watch.store.resolve(saved.id).1
        XCTAssertEqual(try Data(contentsOf:retained), try Data(contentsOf:clip))
        let relaunched = FolderWatch(stateFile:state,settle:0)
        try fs.removeItem(at:blocked)
        // New encoder settings cannot possibly fit. Delivery must use the saved bytes.
        var changed = preset
        changed.cap = 10
        try await relaunched.configure(source:source,output:.child,custom:nil,preset:changed)
        try relaunched.retry()
        await relaunched.tick()
        let result = blocked.appendingPathComponent("new_processed.mp4")
        XCTAssertEqual(try Data(contentsOf:result), try Data(contentsOf:clip))
        XCTAssertTrue(relaunched.retained.isEmpty)
        XCTAssertTrue(relaunched.failures.isEmpty)
    }

    func testQueueProtection() async {
        XCTAssertEqual(QueuePolicy.evaluate(powerOnly:true,protect:false,plugged:false,level:1,lowPower:false,thermal:.nominal), "等待连接电源")
        XCTAssertNil(QueuePolicy.evaluate(powerOnly:false,protect:true,plugged:false,level:-1,lowPower:false,thermal:.fair))
        XCTAssertNotNil(QueuePolicy.evaluate(powerOnly:false,protect:true,plugged:true,level:1,lowPower:false,thermal:.critical))
    }

    func testCancelledPickerCanReopenStagedFile() async throws {
        let root = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try FileManager.default.createDirectory(at:root,withIntermediateDirectories:true)
        defer { try? FileManager.default.removeItem(at:root) }
        let file = root.appendingPathComponent("source.mp4")
        try Data([1,2,3]).write(to:file)
        let store = DeliveryStore(base:root)
        let id = UUID()
        XCTAssertThrowsError(try store.retain(file, id:id, name:"../other", automatic:false))
        try store.retain(file,id:id,name:"clip.mp4",automatic:false)
        let second = DeliveryStore(base:root)
        XCTAssertEqual(second.available().map(\.id), [id])
        XCTAssertEqual(try Data(contentsOf:second.resolve(id).1), Data([1,2,3]))
        try second.release(id)
        XCTAssertTrue(store.available().isEmpty)
    }
}
