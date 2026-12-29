import XCTest
import CryptoKit
@testable import FrameShrink

final class UpdateTests: XCTestCase {
    func testChannelsAndExpectedArtifacts() throws {
        func release(_ v:String, preview:Bool = false, path:String = "BCSDL/FrameShrink") -> [String:Any] {
            let name = "FrameShrink-\(v)-iOS-unsigned.ipa"
            let files: [[String:Any]] = [name,name + ".sha256"].map {
                ["name":$0, "state":"uploaded", "size":100, "digest":"sha256:" + String(repeating:"a",count:64),
                 "browser_download_url":"https://github.com/\(path)/releases/download/v\(v)/\($0)"]
            }
            return ["tag_name":"v"+v,"draft":false,"prerelease":preview,"body":"测试说明","assets":files]
        }
        var noFiles = release("2.0.0")
        noFiles["assets"] = []
        var draft = release("1.0.0")
        draft["draft"] = true
        let list = [release("0.2.10"), release("0.2.9"), release("0.2.12",preview:true),
                    release("0.2.13",path:"unrelated/project"), noFiles, draft]
        let data = try JSONSerialization.data(withJSONObject:list)
        let stable = try XCTUnwrap(IOSRelease.latest(data,current:"0.2.8",previews:false))
        XCTAssertEqual(stable.version,"0.2.10")
        XCTAssertEqual(stable.notes,"测试说明")
        XCTAssertEqual(try IOSRelease.latest(data,current:"0.2.8",previews:true)?.version,"0.2.12")
        XCTAssertNil(try IOSRelease.latest(data,current:"0.2.12",previews:true))
    }

    @MainActor
    func testBusyBlockAndRelaunch() async throws {
        let dir = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        defer { try? FileManager.default.removeItem(at:dir) }
        let upgrade = IOSUpgrade(root:dir,version:"0.2.16",build:"216")
        let marker = dir.appendingPathComponent("FrameShrinkUpgrade.json")
        upgrade.prepare(busy:true)
        XCTAssertFalse(upgrade.paused)
        XCTAssertFalse(FileManager.default.fileExists(atPath:marker.path))
        upgrade.prepare(busy:false)
        XCTAssertTrue(upgrade.paused)
        let restart = IOSUpgrade(root:dir,version:"0.2.16",build:"216")
        XCTAssertTrue(restart.paused)
        let upgraded = IOSUpgrade(root:dir,version:"0.2.17",build:"217")
        XCTAssertFalse(upgraded.paused)
        upgrade.cancel()
        XCTAssertFalse(FileManager.default.fileExists(atPath:marker.path))
        restart.cancel()
        let stale = IOSUpgrade.Permit(version:"0.2.16", build:"216", issued:1, token:UUID())
        try JSONEncoder().encode(stale).write(to:marker)
        XCTAssertFalse(IOSUpgrade(root:dir,version:"0.2.16",build:"216").paused)
    }

    func testResumeRecognizesOlderBuildWithoutMovingData() throws {
        let fs = FileManager.default
        let dir = fs.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try fs.createDirectory(at:dir,withIntermediateDirectories:true)
        defer { try? fs.removeItem(at:dir) }
        let file = dir.appendingPathComponent("recording.mp4")
        try Data([1,2,3]).write(to:file)
        let date = try file.resourceValues(forKeys:[.contentModificationDateKey]).contentModificationDate
        let key = [file.lastPathComponent,"3",String(date?.timeIntervalSince1970 ?? 0),"214","test-v1"]
        let hash = SHA256.hash(data:try JSONEncoder().encode(key)).map { String(format:"%02x",$0) }.joined()
        let old = dir.appendingPathComponent(hash, isDirectory:true)
        try fs.createDirectory(at:old, withIntermediateDirectories:true)
        let prior = old.appendingPathComponent("checked")
        try Data([9]).write(to:prior)
        XCTAssertEqual(try ResumeStore.directory(file,settings:"test-v1",base:dir), old)
        XCTAssertNotEqual(try ResumeStore.directory(file,settings:"changed",base:dir), old)
        XCTAssertEqual(try Data(contentsOf:prior),Data([9]))
    }
}
