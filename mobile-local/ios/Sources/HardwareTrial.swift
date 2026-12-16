import AVFoundation
import VideoToolbox

/// Standalone decode + H.264 encode trial. Its hardware flag describes this
/// session only, never the separate AVAssetExportSession used for delivery.
enum HardwareTrial {
    struct Result: Codable, Sendable {
        let frames: Int
        let bytes: Int
        let seconds: Double
        let hardware: Bool?
        let required: Bool
    }

    private static func check(_ status: OSStatus, _ operation: String) throws {
        guard status == noErr else {
            throw ExportError.message("VideoToolbox \(operation)失败，OSStatus \(status)")
        }
    }

    // A VT output callback may run on a different thread, including during
    // the call submitting a frame. Do not hold this lock across VT calls.
    private final class Output: @unchecked Sendable {
        private let lock = NSLock()
        private var frames = 0
        private var bytes = 0
        private var failure: String?

        func record(_ status: OSStatus, _ flags: VTEncodeInfoFlags, _ sample: CMSampleBuffer?) {
            lock.lock()
            defer { lock.unlock() }
            guard failure == nil else { return }
            guard status == noErr else {
                failure = "硬编回调失败，OSStatus \(status)"
                return
            }
            guard !flags.contains(.frameDropped), let sample, CMSampleBufferDataIsReady(sample),
                  CMSampleBufferGetNumSamples(sample) == 1, CMSampleBufferGetTotalSampleSize(sample) > 0 else {
                failure = "硬编丢帧或返回空样本"
                return
            }
            frames += 1
            bytes += CMSampleBufferGetTotalSampleSize(sample)
        }

        func snapshot() throws -> (frames: Int, bytes: Int) {
            lock.lock()
            defer { lock.unlock() }
            if let failure { throw ExportError.message(failure) }
            return (frames, bytes)
        }
    }

    static func run(_ url: URL, bps: Int) async throws -> Result {
        guard #available(iOS 17.4, *) else {
            throw ExportError.message("需要 iOS 17.4 或以上版本才能强制并核对 H.264 硬编")
        }
        guard bps > 0, bps <= Int(Int32.max) else { throw ExportError.message("硬编测试码率无效") }
        try Task.checkCancellation()
        let asset = AVURLAsset(url: url)
        guard let track = try await asset.loadTracks(withMediaType: .video).first else {
            throw ExportError.message("硬编测试缺少视频轨道")
        }
        let reader = try AVAssetReader(asset: asset)
        let lane = AVAssetReaderTrackOutput(track: track, outputSettings: [
            kCVPixelBufferPixelFormatTypeKey as String: kCVPixelFormatType_420YpCbCr8BiPlanarVideoRange
        ])
        lane.alwaysCopiesSampleData = false
        guard reader.canAdd(lane) else { throw ExportError.message("无法解码测试视频为 NV12") }
        reader.add(lane)
        let clock = ContinuousClock()
        let start = clock.now
        guard reader.startReading() else { throw reader.error ?? ExportError.message("无法读取硬编测试样片") }
        defer { reader.cancelReading() }
        var session: VTCompressionSession?
        defer { if let session { VTCompressionSessionInvalidate(session) } }
        let output = Output()
        var submitted = 0
        while submitted < 600 {
            try Task.checkCancellation()
            guard start.duration(to: clock.now) < .seconds(60) else {
                throw ExportError.message("硬编测试超过 60 秒，已提交 \(submitted) 帧")
            }
            let more = try autoreleasepool { () throws -> Bool in
                guard let sample = lane.copyNextSampleBuffer() else {
                    guard reader.status == .completed else {
                        throw reader.error ?? ExportError.message("硬编测试读取中断")
                    }
                    return false
                }
                guard let pixel = CMSampleBufferGetImageBuffer(sample) else {
                    throw ExportError.message("测试帧缺少像素数据")
                }
                if session == nil {
                    let spec = [kVTVideoEncoderSpecification_RequireHardwareAcceleratedVideoEncoder as String: true]
                    try check(VTCompressionSessionCreate(
                        allocator: nil, width: Int32(CVPixelBufferGetWidth(pixel)),
                        height: Int32(CVPixelBufferGetHeight(pixel)), codecType: kCMVideoCodecType_H264,
                        encoderSpecification: spec as CFDictionary, imageBufferAttributes: nil,
                        compressedDataAllocator: nil, outputCallback: nil, refcon: nil,
                        compressionSessionOut: &session), "创建强制硬编会话")
                    guard let encoder = session else { throw ExportError.message("无可用 H.264 硬编器") }
                    try check(VTSessionSetProperty(encoder, key: kVTCompressionPropertyKey_AverageBitRate,
                                                   value: NSNumber(value: bps)), "设置码率")
                    try check(VTCompressionSessionPrepareToEncodeFrames(encoder), "准备硬编")
                }
                guard let encoder = session else { throw ExportError.message("硬编会话不可用") }
                let status = VTCompressionSessionEncodeFrame(
                    encoder, imageBuffer: pixel, presentationTimeStamp: CMSampleBufferGetPresentationTimeStamp(sample),
                    duration: CMSampleBufferGetDuration(sample), frameProperties: nil, infoFlagsOut: nil
                ) { status, flags, encoded in
                    output.record(status, flags, encoded)
                }
                try check(status, "提交视频帧")
                return true
            }
            if !more { break }
            submitted += 1
            _ = try output.snapshot()
        }
        guard let session, submitted > 0 else { throw ExportError.message("未读取到测试帧") }
        try check(VTCompressionSessionCompleteFrames(session, untilPresentationTimeStamp: .invalid), "排空硬编队列")
        let elapsed = start.duration(to: clock.now)
        try Task.checkCancellation()
        guard elapsed < .seconds(60) else { throw ExportError.message("硬编测试超时") }
        let actual = try output.snapshot()
        guard actual.frames == submitted else {
            throw ExportError.message("硬编回调不完整，已提交 \(submitted) 帧，收到 \(actual.frames) 帧")
        }
        var property: CFTypeRef?
        let status = withUnsafeMutablePointer(to: &property) { pointer in
            VTSessionCopyProperty(session, key: kVTCompressionPropertyKey_UsingHardwareAcceleratedVideoEncoder,
                                  allocator: nil, valueOut: UnsafeMutableRawPointer(pointer))
        }
        try check(status, "核对硬编状态")
        guard (property as? NSNumber)?.boolValue == true else {
            throw ExportError.message("硬编会话未确认使用硬件编码器")
        }
        let parts = elapsed.components
        return Result(frames: actual.frames, bytes: actual.bytes,
                      seconds: Double(parts.seconds) + Double(parts.attoseconds) / 1e18,
                      hardware: true, required: true)
    }
}
