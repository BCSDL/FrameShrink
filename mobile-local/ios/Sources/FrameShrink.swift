import SwiftUI
import UniformTypeIdentifiers
import AVFoundation
import UIKit

@main
struct FrameShrinkApp: App {
    var body: some Scene {
        WindowGroup { ExportView() }
    }
}

struct ExportFile: Identifiable {
    let id = UUID()
    let url: URL
}

private struct SaveDocument: UIViewControllerRepresentable {
    let url: URL
    let completion: (Bool) -> Void
    func makeCoordinator() -> Coordinator { Coordinator(completion) }
    func makeUIViewController(context: Context) -> UIDocumentPickerViewController {
        let picker = UIDocumentPickerViewController(forExporting: [url], asCopy: true)
        picker.delegate = context.coordinator
        return picker
    }
    func updateUIViewController(_ controller: UIDocumentPickerViewController, context: Context) {}
    final class Coordinator: NSObject, UIDocumentPickerDelegate {
        let completion: (Bool) -> Void
        init(_ completion: @escaping (Bool) -> Void) { self.completion = completion }
        func documentPicker(_ controller: UIDocumentPickerViewController, didPickDocumentsAt urls: [URL]) { completion(!urls.isEmpty) }
        func documentPickerWasCancelled(_ controller: UIDocumentPickerViewController) { completion(false) }
    }
}

private enum ExportError: LocalizedError {
    case message(String)
    var errorDescription: String? {
        switch self { case .message(let value): return value }
    }
}

@MainActor
final class Exporter: ObservableObject {
    @Published var busy = false
    @Published var status = "请选择原视频"
    @Published var product: ExportFile?
    private var session: AVAssetExportSession?
    private var cancelled = false
    private var pending: URL?

    func cancel() {
        cancelled = true
        session?.cancelExport()
    }

    func discard() {
        if let pending { try? FileManager.default.removeItem(at: pending) }
        pending = nil
    }

    func process(_ source: URL, cap: Int64, allowConversion: Bool) async {
        guard !busy else { return }
        guard cap > 1 else { status = "大小上限太小"; return }
        busy = true
        product = nil
        cancelled = false
        discard()
        defer { busy = false; session = nil }
        let scoped = source.startAccessingSecurityScopedResource()
        defer { if scoped { source.stopAccessingSecurityScopedResource() } }
        let files = FileManager.default
        do {
            let rawSize = try source.resourceValues(forKeys: [.fileSizeKey, .isRegularFileKey])
            guard rawSize.isRegularFile == true, let originalSize = rawSize.fileSize, originalSize > 0 else {
                throw ExportError.message("无法读取原文件大小")
            }
            let dir = files.temporaryDirectory.appendingPathComponent(UUID().uuidString, isDirectory: true)
            try files.createDirectory(at: dir, withIntermediateDirectories: false)
            pending = dir
            let output = dir.appendingPathComponent("FrameShrink." + (Int64(originalSize) < cap ? source.pathExtension : "mp4"))
            if Int64(originalSize) < cap {
                status = "正在复制原片"
                try await Task.detached { try FileManager.default.copyItem(at: source, to: output) }.value
            } else {
                guard allowConversion else { throw ExportError.message("原片超过上限。可开启系统兼容导出，或在桌面版保留原音轨和元数据。") }
                let input = AVURLAsset(url: source)
                let video = try await input.loadTracks(withMediaType: .video)
                let tracks = try await input.load(.tracks)
                let audio = try await input.loadTracks(withMediaType: .audio)
                guard video.count == 1, audio.count <= 1, tracks.count == 1 + audio.count else {
                    throw ExportError.message("兼容导出支持一条视频及最多一条音轨")
                }
                let duration = try await input.load(.duration).seconds
                let dimensions = try await video[0].load(.naturalSize)
                guard duration.isFinite, duration > 0,
                      let encoder = AVAssetExportSession(asset: input, presetName: AVAssetExportPresetHighestQuality),
                      encoder.supportedFileTypes.contains(.mp4) else { throw ExportError.message("该素材不支持系统 MP4 导出") }
                guard !cancelled else { throw CancellationError() }
                session = encoder
                encoder.outputURL = output
                encoder.outputFileType = .mp4
                encoder.fileLengthLimit = cap - 1
                status = "系统正在本机导出"
                await withCheckedContinuation { (continuation: CheckedContinuation<Void, Never>) in
                    encoder.exportAsynchronously { continuation.resume() }
                }
                guard encoder.status == .completed else { throw encoder.error ?? ExportError.message("系统导出失败或目标太小") }
                let result = AVURLAsset(url: output)
                let outVideo = try await result.loadTracks(withMediaType: .video)
                let outAudio = try await result.loadTracks(withMediaType: .audio)
                let outDuration = try await result.load(.duration).seconds
                guard outVideo.count == 1, outAudio.count == audio.count,
                      abs(duration - outDuration) <= 0.12,
                      try await outVideo[0].load(.naturalSize) == dimensions else {
                    throw ExportError.message("成品时长、画面尺寸或轨道数校验失败")
                }
            }
            guard !cancelled else { throw CancellationError() }
            let actual = try output.resourceValues(forKeys: [.fileSizeKey]).fileSize ?? 0
            guard actual > 0, Int64(actual) < cap,
                  Int64(originalSize) >= cap || actual == originalSize else { throw ExportError.message("成品大小校验失败，请提高上限") }
            status = "成品共 " + String(actual) + " 字节"
            product = ExportFile(url: output)
        } catch {
            discard()
            status = cancelled ? "已取消" : error.localizedDescription
        }
    }
}

private struct ExportView: View {
    @StateObject private var model = Exporter()
    @State private var source: URL?
    @State private var picking = false
    @State private var cap = "8"
    @State private var allowConversion = false

    var body: some View {
        NavigationStack {
            Form {
                Section("原视频") {
                    Button(source?.lastPathComponent ?? "选择视频文件") { picking = true }
                }.disabled(model.busy)
                Section("最终大小上限（MiB）") {
                    TextField("8", text: $cap).keyboardType(.decimalPad)
                    Toggle("允许系统兼容导出", isOn: $allowConversion)
                    Text("原片已达标时直接复制。兼容导出使用系统 MP4 预设，可能改变音频、色彩及元数据。需要逐轨保留时请使用桌面版。").font(.footnote)
                }.disabled(model.busy)
                Section {
                    if model.busy {
                        ProgressView()
                        Button("取消") { model.cancel() }
                    } else {
                        Button("开始处理") {
                            guard let source, let value = Double(cap.replacingOccurrences(of: ",", with: ".")),
                                  value.isFinite, value >= 0.001, value <= 1048576 else {
                                model.status = "请输入有效的 MiB 上限"; return
                            }
                            Task { await model.process(source, cap: Int64(value * 1048576), allowConversion: allowConversion) }
                        }.disabled(source == nil)
                    }
                    Text(model.status)
                }
            }.navigationTitle("帧度")
        }
        .fileImporter(isPresented: $picking, allowedContentTypes: [.movie, .mpeg4Movie, .quickTimeMovie]) { result in
            if case .success(let url) = result { source = url; model.status = "已选择原片" }
        }
        .sheet(item: $model.product, onDismiss: { model.discard() }) { product in
            SaveDocument(url: product.url) { saved in
                model.status = saved ? "已保存到所选位置" : "已取消保存"
                model.product = nil
            }
        }
    }
}
