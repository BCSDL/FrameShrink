import SwiftUI

/// Installation is always user-initiated on the paired PC. No app identifiers,
/// file names, device identifiers or configuration leave this device.
struct IOSRelease: Equatable {
    let version: String
    let preview: Bool
    let notes: String
    var page: URL { URL(string:"https://github.com/BCSDL/FrameShrink/releases/tag/v" + version)! }

    private struct Asset: Decodable {
        let name: String
        let state: String
        let browser_download_url: String
        let size: Int
        let digest: String?
        func valid(_ expected: String, version: String, limit: Int) -> Bool {
            let base = "https://github.com/BCSDL/FrameShrink/releases/download/v" + version + "/"
            return state == "uploaded" && name == expected && browser_download_url == base + expected
                && (1...limit).contains(size) && digest?.count == 71
                && digest?.range(of: "^sha256:[a-f0-9]{64}$", options:.regularExpression) != nil
        }
    }
    private struct Release: Decodable {
        let draft: Bool
        let prerelease: Bool
        let tag_name: String
        let body: String?
        let assets: [Asset]
    }
    static func latest(_ data: Data, current: String, previews: Bool) throws -> IOSRelease? {
        func numbers(_ version: String) -> [Int]? {
            guard version.range(of:"^[0-9]{1,8}\\.[0-9]{1,8}\\.[0-9]{1,8}$", options:.regularExpression) != nil else { return nil }
            let parts = version.split(separator:".").compactMap { Int($0) }
            return parts.count == 3 ? parts : nil
        }
        guard var best = numbers(current) else { throw ExportError.message("无法识别本机版本") }
        var found: IOSRelease?
        for row in try JSONDecoder().decode([Release].self,from:data) {
            let version = String(row.tag_name.dropFirst())
            guard !row.draft, previews || !row.prerelease, row.tag_name.hasPrefix("v"),
                  let proposed = numbers(version), best.lexicographicallyPrecedes(proposed) else { continue }
            let name = "FrameShrink-\(version)-iOS-unsigned.ipa"
            guard row.assets.contains(where: { $0.valid(name, version:version, limit:256*1024*1024) }),
                  row.assets.contains(where: { $0.valid(name + ".sha256", version:version, limit:512) }) else { continue }
            best = proposed
            found = IOSRelease(version:version, preview:row.prerelease, notes:String((row.body ?? "").prefix(4000)))
        }
        return found
    }

    static func fetch(current: String, previews: Bool) async throws -> IOSRelease? {
        let url = URL(string:"https://api.github.com/repos/BCSDL/FrameShrink/releases?per_page=30")!
        var request = URLRequest(url:url, cachePolicy:.reloadIgnoringLocalCacheData, timeoutInterval:20)
        request.setValue("FrameShrink-iOS-Updates",forHTTPHeaderField:"User-Agent")
        let session = URLSession(configuration:.ephemeral)
        defer { session.invalidateAndCancel() }
        let (bytes,response) = try await session.bytes(for:request)
        guard response.url == url, (response as? HTTPURLResponse)?.statusCode == 200 else {
            throw ExportError.message("暂时无法获取发布记录")
        }
        var data = Data()
        for try await byte in bytes {
            guard data.count < 4*1024*1024 else { throw ExportError.message("更新列表过大") }
            data.append(byte)
        }
        return try latest(data,current:current,previews:previews)
    }
}

/// The Wi-Fi installer requires a fresh, bounded pause. Persisting it before
/// returning to the user also prevents a relaunch starting a watched job.
@MainActor
final class IOSUpgrade: ObservableObject {
    struct Permit: Codable {
        let version: String
        let build: String
        let issued: Int64
        let token: UUID
    }
    static let shared = IOSUpgrade()
    let version: String
    private let build: String
    private let marker: URL
    @Published private(set) var paused = false
    @Published private(set) var checking = false
    @Published private(set) var latest: IOSRelease?
    @Published var status = ""
    private var automaticDone = false
    private var timer: Task<Void,Never>?

    init(root: URL = FileManager.default.urls(for:.applicationSupportDirectory,in:.userDomainMask)[0],
         version: String = Bundle.main.object(forInfoDictionaryKey:"CFBundleShortVersionString") as? String ?? "0.0.0",
         build: String = Bundle.main.object(forInfoDictionaryKey:"CFBundleVersion") as? String ?? "0") {
        self.version = version
        self.build = build
        marker = root.appendingPathComponent("FrameShrinkUpgrade.json")
        if let bytes = try? Data(contentsOf:marker),
           let permit = try? JSONDecoder().decode(Permit.self,from:bytes),
           permit.version == version, permit.build == build {
            let elapsed = Int64(Date().timeIntervalSince1970) - permit.issued
            if elapsed >= 0 && elapsed < 900 { lock(forSeconds:900 - elapsed) }
        }
    }

    func check(previews: Bool, automatic: Bool = false) async {
        guard !checking, !paused, !automatic || !automaticDone else { return }
        if automatic { automaticDone = true }
        checking = true
        defer { checking = false }
        latest = nil
        status = "正在检查 GitHub 发布记录…"
        do {
            latest = try await IOSRelease.fetch(current:version, previews:previews)
            status = latest == nil ? "没有可用的新版本" : "发现新版本"
        } catch {
            status = "暂时无法检查更新，请稍后重试"
        }
    }

    private func lock(forSeconds seconds: Int64) {
        paused = true
        timer?.cancel()
        timer = Task { [weak self] in
            do { try await Task.sleep(nanoseconds: UInt64(seconds) * 1_000_000_000) } catch { return }
            self?.cancel()
        }
    }
    func prepare(busy: Bool) {
        guard !busy, !paused else { status = "请先结束当前任务并暂停自动队列"; return }
        do {
            try FileManager.default.createDirectory(at:marker.deletingLastPathComponent(),withIntermediateDirectories:true)
            let permit = Permit(version:version,build:build,issued:Int64(Date().timeIntervalSince1970),token:UUID())
            try JSONEncoder().encode(permit).write(to:marker,options:.atomic)
            lock(forSeconds:900)
            status = "已暂停新任务，请在电脑上完成升级"
        } catch { status = "无法保存升级准备状态，未允许安装" }
    }
    func cancel() {
        do {
            if FileManager.default.fileExists(atPath:marker.path) { try FileManager.default.removeItem(at:marker) }
        } catch { status = "更新许可未能清除，暂时保持暂停"; return }
        paused = false
        timer?.cancel()
        timer = nil
        status = "已恢复任务入口"
    }
}

@MainActor
struct IOSUpgradeView: View {
    @ObservedObject var upgrade: IOSUpgrade
    @ObservedObject var watch: FolderWatch
    @ObservedObject var model: Exporter
    @ObservedObject var trial: DeviceTrial
    @AppStorage("update.previews") private var previews = false
    @AppStorage("update.automatic") private var automatic = false

    private var unavailable: Bool {
        model.busy || trial.running || model.product != nil || watch.upgradeBusy
    }
    var body: some View {
        Form {
            Section("当前版本 " + upgrade.version) {
                Toggle("启动时检查更新",isOn:$automatic)
                Toggle("包括预发布版",isOn:$previews)
                Button(upgrade.checking ? "正在检查…" : "检查更新") {
                    Task { await upgrade.check(previews:previews) }
                }.disabled(upgrade.checking || unavailable || upgrade.paused)
                Text("仅查询 GitHub 版本记录。不会自动安装、续签或上传文件。").font(.footnote)
                if !upgrade.status.isEmpty { Text(upgrade.status) }
            }
            if let release = upgrade.latest, previews || !release.preview {
                Section((release.preview ? "预发布版 " : "正式版 ") + release.version) {
                    if !release.notes.isEmpty { Text(verbatim: release.notes).font(.footnote) }
                    Link("查看发布说明", destination:release.page)
                }
            }
            Section("使用电脑上的 Sidelight 覆盖安装") {
                if upgrade.paused {
                    Text("已暂缓新任务，最长 15 分钟。请保持解锁并在电脑上运行无线升级助手。完成前不要恢复处理。")
                    Button("取消升级准备并恢复处理") { upgrade.cancel() }
                } else {
                    Text("结束处理、保存成品，并暂停有待处理任务的监视队列。使用原签名团队和应用标识，不要卸载原应用。")
                    Button("为无线升级暂停新任务") { upgrade.prepare(busy:unavailable) }
                        .disabled(unavailable)
                    if unavailable { Text("当前有任务或队列操作，请稍后再试。").foregroundColor(.orange) }
                }
                Link("安装与升级说明",destination:URL(string:"https://github.com/BCSDL/FrameShrink/blob/main/docs/IOS.md")!)
            }
        }.navigationTitle("版本更新")
    }
}
