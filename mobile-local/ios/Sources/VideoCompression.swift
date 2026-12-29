import AVFoundation
import VideoToolbox

/// Only the video elementary stream passes through an encoder. All other
/// tracks and the movie-level timeline come from the original container.
enum VideoCompression {
    struct Attempt: Sendable {
        let videoBudget: Int64
        let bytes: Int
        let seconds: Double

        init(videoBudget: Int64, bytes: Int, since start: ContinuousClock.Instant) {
            self.videoBudget = videoBudget
            self.bytes = bytes
            let t = start.duration(to: .now).components
            seconds = Double(t.seconds) + Double(t.attoseconds) / 1e18
        }
    }

    struct Result: Sendable {
        let hardware: Bool
        let encoder: String
        let frames: Int
        let history: [Attempt]
        var attempts: Int { history.count }
    }
    typealias Progress = @Sendable (Double, Int, Int) -> Void
    static let nativeEncoder = "HEVC Main 10 · FFmpeg / libx265"

    private static func error(_ message: String) -> ExportError { .message(message) }
    private static func check(_ code: OSStatus, _ step: String) throws {
        if code != noErr { throw error("\(step)失败（VideoToolbox \(code)）") }
    }

    /// Use the source's sample description, not the decoded pixel-buffer
    /// defaults. Unknown and unsupported profiles are not interchangeable.
    private struct Format {
        let subtype: CMVideoCodecType
        let profile: CFString
        let profileCode: Int
        let pixels: OSType
        let description: CMFormatDescription
        let hdr: StaticHDR
        let width: Int32
        let height: Int32
        let tags: [(CFString, CFString)]
        var name: String { subtype == kCMVideoCodecType_H264 ? "H.264" : "HEVC" }

        init(_ desc: CMFormatDescription) throws {
            let props = (CMFormatDescriptionGetExtensions(desc) as NSDictionary?) ?? [:]
            guard let atoms = props[kCMFormatDescriptionExtension_SampleDescriptionExtensionAtoms] as? NSDictionary else {
                throw error("无法识别视频参数，已停止以保护原片")
            }
            let codec = CMFormatDescriptionGetMediaSubType(desc)
            let size = CMVideoFormatDescriptionGetDimensions(desc)
            width = size.width
            height = size.height
            description = desc
            subtype = codec
            let full = (props[kCMFormatDescriptionExtension_FullRangeVideo] as? NSNumber)?.boolValue == true
            let tenBit: Bool
            var metadata = StaticHDR()
            if codec == kCMVideoCodecType_H264, let avc = atoms["avcC"] as? Data, avc.count >= 7 {
                profileCode = Int(avc[1])
                switch profileCode {
                case 66: profile = kVTProfileLevel_H264_Baseline_AutoLevel
                case 77: profile = kVTProfileLevel_H264_Main_AutoLevel
                case 100: profile = kVTProfileLevel_H264_High_AutoLevel
                default: throw error("此 H.264 配置暂无法原样保留")
                }
                tenBit = false
            } else if codec == kCMVideoCodecType_HEVC, let hevc = atoms["hvcC"] as? Data, hevc.count >= 23,
                      hevc[16] & 3 == 1, hevc[17] & 7 == hevc[18] & 7, [0, 2].contains(hevc[17] & 7),
                      atoms["dvcC"] == nil, atoms["dvvC"] == nil {
                profileCode = Int(hevc[1] & 31)
                tenBit = hevc[17] & 7 == 2
                guard profileCode == (tenBit ? 2 : 1) else { throw error("此 HEVC 配置暂无法原样保留") }
                profile = tenBit ? kVTProfileLevel_HEVC_Main10_AutoLevel : kVTProfileLevel_HEVC_Main_AutoLevel
                try metadata.readConfiguration(hevc)
                if let data = props[kCMFormatDescriptionExtension_MasteringDisplayColorVolume] as? Data {
                    try metadata.add("mdcv",data)
                }
                if let data = props[kCMFormatDescriptionExtension_ContentLightLevelInfo] as? Data {
                    try metadata.add("clli",data)
                }
            } else {
                throw error("当前设备无法按原始编码和位深处理此视频")
            }
            hdr = metadata
            pixels = tenBit
                ? (full ? kCVPixelFormatType_420YpCbCr10BiPlanarFullRange : kCVPixelFormatType_420YpCbCr10BiPlanarVideoRange)
                : (full ? kCVPixelFormatType_420YpCbCr8BiPlanarFullRange : kCVPixelFormatType_420YpCbCr8BiPlanarVideoRange)
            tags = [
                (kCMFormatDescriptionExtension_ColorPrimaries, kVTCompressionPropertyKey_ColorPrimaries),
                (kCMFormatDescriptionExtension_TransferFunction, kVTCompressionPropertyKey_TransferFunction),
                (kCMFormatDescriptionExtension_YCbCrMatrix, kVTCompressionPropertyKey_YCbCrMatrix)
            ]
        }

        func makeSession(rate: Int, fps: Float, cpu: Bool) throws -> VTCompressionSession {
            var spec: [String: Any] = [:]
            #if !targetEnvironment(simulator)
            if #available(iOS 17.4, *) {
                if cpu {
                    spec[kVTVideoEncoderSpecification_EnableHardwareAcceleratedVideoEncoder as String] = false
                } else {
                    spec[kVTVideoEncoderSpecification_RequireHardwareAcceleratedVideoEncoder as String] = true
                }
            } else if cpu { throw error("此系统无法强制 CPU 软解软编，需要 iOS 17.4 或更高版本") }
            #endif
            var session: VTCompressionSession?
            let attributes = [kCVPixelBufferPixelFormatTypeKey as String: pixels]
            try check(VTCompressionSessionCreate(allocator: nil, width: width, height: height, codecType: subtype,
                encoderSpecification: spec as CFDictionary, imageBufferAttributes: attributes as CFDictionary,
                compressedDataAllocator: nil, outputCallback: nil, refcon: nil, compressionSessionOut: &session),
                cpu ? "该格式不支持 CPU 软编" : "该格式不支持硬件编码或编码器忙，请尝试强制 CPU 软解软编")
            guard let session else { throw error("编码器不可用") }
            do {
                try check(VTSessionSetProperty(session, key: kVTCompressionPropertyKey_ProfileLevel, value: profile), "保留编码配置")
                try check(VTSessionSetProperty(session, key: kVTCompressionPropertyKey_AllowFrameReordering, value: kCFBooleanFalse), "保留帧时间戳")
                try check(VTSessionSetProperty(session, key: kVTCompressionPropertyKey_RealTime, value: kCFBooleanFalse), "离线编码")
                try check(VTSessionSetProperty(session, key: kVTCompressionPropertyKey_AverageBitRate, value: NSNumber(value: rate)), "设置码率")
                if fps > 0 && fps.isFinite {
                    _ = VTSessionSetProperty(session, key: kVTCompressionPropertyKey_ExpectedFrameRate, value: NSNumber(value: fps))
                }
                let props = (CMFormatDescriptionGetExtensions(description) as NSDictionary?) ?? [:]
                for (key, destination) in tags {
                    if let value = props[key] {
                        try check(VTSessionSetProperty(session, key: destination, value: value as CFTypeRef), "保留色彩信息")
                    }
                }
                // Some iOS encoders do not expose these optional properties.
                // The remuxer also writes the verified payloads as mdcv/clli.
                if !hdr.values.isEmpty {
                    for (tag, key) in [("mdcv", kVTCompressionPropertyKey_MasteringDisplayColorVolume),
                                       ("clli", kVTCompressionPropertyKey_ContentLightLevelInfo)] {
                        if let payload = hdr.values[tag] {
                            let code = VTSessionSetProperty(session, key: key, value: payload as CFData)
                            if code != kVTPropertyNotSupportedErr && code != kVTPropertyReadOnlyErr {
                                try check(code, "保留 HDR10 元数据")
                            }
                        }
                    }
                    _ = VTSessionSetProperty(session, key: kVTCompressionPropertyKey_HDRMetadataInsertionMode,
                                             value: kVTHDRMetadataInsertionMode_Auto)
                }
                try check(VTCompressionSessionPrepareToEncodeFrames(session), "准备编码器")
                return session
            } catch {
                VTCompressionSessionInvalidate(session)
                throw error
            }
        }

        func verify(_ desc: CMFormatDescription) throws {
            let result = try Format(desc)
            guard subtype == result.subtype, profileCode == result.profileCode, pixels == result.pixels,
                  width == result.width, height == result.height else {
                throw error("设备改变了视频编码、配置、尺寸、色深或范围，已停止")
            }
            let source = (CMFormatDescriptionGetExtensions(description) as NSDictionary?) ?? [:]
            let output = (CMFormatDescriptionGetExtensions(desc) as NSDictionary?) ?? [:]
            guard hdr.values.allSatisfy({ result.hdr.values[$0.key] == $0.value }) else {
                throw error("未能保留 HDR10 静态元数据")
            }
            for (key, _) in tags {
                if let original = source[key] as? NSObject, !original.isEqual(output[key]) {
                    throw error("无法原样保留色彩或 HDR 标记")
                }
            }
        }
    }

    /// VideoToolbox calls back in decode order. Create a passthrough writer
    /// only once we have the actual SPS/PPS and reject any dropped frames.
    private final class Sink: @unchecked Sendable {
        let writer: AVAssetWriter
        private let mutex = NSLock()
        private var input: AVAssetWriterInput?
        private var failure: Error?
        private var count = 0
        private var bytes = 0
        private var position = CMTime.invalid
        private let scale: CMTimeScale
        init(_ url: URL, scale: CMTimeScale) throws {
            self.scale = scale
            writer = try AVAssetWriter(outputURL: url, fileType: .mp4)
            writer.movieTimeScale = scale
        }
        func receive(_ status: OSStatus, _ flags: VTEncodeInfoFlags, _ sample: CMSampleBuffer?) {
            mutex.lock()
            defer { mutex.unlock() }
            guard failure == nil else { return }
            do {
                try check(status, "视频编码")
                guard let sample, !flags.contains(.frameDropped), CMSampleBufferDataIsReady(sample),
                      sample.numSamples == 1, CMSampleBufferGetTotalSampleSize(sample) > 0, let desc = sample.formatDescription else {
                    throw error("视频编码器返回空帧或丢帧")
                }
                if input == nil {
                    let lane = AVAssetWriterInput(mediaType: .video, outputSettings: nil, sourceFormatHint: desc)
                    lane.mediaTimeScale = scale
                    guard writer.canAdd(lane) else { throw error("无法封装原视频格式") }
                    writer.add(lane)
                    guard writer.startWriting() else { throw writer.error ?? error("无法写入视频") }
                    writer.startSession(atSourceTime: .zero)
                    input = lane
                }
                let pts = sample.presentationTimeStamp
                guard let input, pts.isNumeric, !position.isValid || pts > position else {
                    throw error("编码后帧时间戳顺序异常")
                }
                let deadline = ContinuousClock.now.advanced(by: .seconds(30))
                while !input.isReadyForMoreMediaData {
                    guard writer.status == .writing, ContinuousClock.now < deadline else {
                        throw writer.error ?? error("视频写入超时")
                    }
                    Thread.sleep(forTimeInterval: 0.001)
                }
                guard input.append(sample) else { throw writer.error ?? error("视频帧写入失败") }
                count += 1
                bytes += CMSampleBufferGetTotalSampleSize(sample)
                position = pts
            } catch { failure = error }
        }
        func snapshot() throws -> (Int, Int, Double) {
            mutex.lock()
            defer { mutex.unlock() }
            if let failure { throw failure }
            return (count, bytes, position.isNumeric ? position.seconds : 0)
        }
        func close(_ end: CMTime) throws {
            guard let input, writer.status == .writing else { throw writer.error ?? error("未写入有效视频") }
            writer.endSession(atSourceTime: end)
            input.markAsFinished()
        }
    }

    private static func hardware(_ session: VTCompressionSession, cpu: Bool) throws -> Bool {
        if #available(iOS 17.4, *) {
            var property: CFTypeRef?
            let code = withUnsafeMutablePointer(to: &property) {
                VTSessionCopyProperty(session, key: kVTCompressionPropertyKey_UsingHardwareAcceleratedVideoEncoder,
                                      allocator: nil, valueOut: UnsafeMutableRawPointer($0))
            }
            let accelerated = code == noErr && (property as? NSNumber)?.boolValue == true
            #if !targetEnvironment(simulator)
            guard code == noErr, property is NSNumber, accelerated != cpu else {
                throw error(cpu ? "无法确认当前会话使用 CPU 软编" : "该格式不支持已验证的硬编，请选择 CPU 软解软编")
            }
            #endif
            return accelerated
        }
        return false
    }

    private static func encode(_ asset: AVURLAsset, track: AVAssetTrack, format: Format,
                               to url: URL, budget: Int64, duration: CMTime, fps: Float, scale: CMTimeScale,
                               pass: Int, cpu: Bool, progress: @escaping Progress) async throws -> (Int, Bool, StaticHDR) {
        let reader = try AVAssetReader(asset: asset)
        let decoder = try FrameDecoder(format.description, pixels: format.pixels, cpu: cpu)
        let lane = AVAssetReaderTrackOutput(track: track, outputSettings: decoder.compressed ? nil : [
            kCVPixelBufferPixelFormatTypeKey as String: format.pixels])
        lane.alwaysCopiesSampleData = false
        guard reader.canAdd(lane) else { throw error("无法按原色深读取视频") }
        reader.add(lane)
        guard reader.startReading() else { throw reader.error ?? error("源视频解码失败") }
        defer { reader.cancelReading() }
        let seconds = duration.seconds
        let rate = max(1, Int(min(Double(Int32.max), Double(budget) * 8 / seconds)))
        let session = try format.makeSession(rate: rate, fps: fps, cpu: cpu)
        defer { VTCompressionSessionInvalidate(session) }
        let sink = try Sink(url, scale: scale)
        defer { if sink.writer.status == .writing { sink.writer.cancelWriting() } }
        var frames = 0, first = CMTime.invalid, previous = CMTime.invalid
        var nextAdjustment = 2.0, lastRate = rate
        var nextProgress = ContinuousClock.now
        while true {
            try Task.checkCancellation()
            let hasFrame = try autoreleasepool { () throws -> Bool in
                guard let sample = try decoder.next(lane) else { return false }
                let pixel = sample.pixel
                guard CVPixelBufferGetPixelFormatType(pixel) == format.pixels,
                      CVPixelBufferGetWidth(pixel) == Int(format.width), CVPixelBufferGetHeight(pixel) == Int(format.height)
                else { throw error("视频解码器改变了像素格式或尺寸") }
                let time = sample.time
                if !first.isValid { first = time }
                let pts = CMTimeSubtract(time, first)
                guard pts.isNumeric, !previous.isValid || pts > previous else { throw error("源视频帧时间戳异常") }
                previous = pts
                let status = VTCompressionSessionEncodeFrame(session, imageBuffer: pixel, presentationTimeStamp: pts,
                    duration: sample.duration, frameProperties: nil, infoFlagsOut: nil) { status, flags, encoded in
                    sink.receive(status, flags, encoded)
                }
                try check(status, "提交视频帧")
                return true
            }
            if !hasFrame { break }
            frames += 1
            if frames % 8 == 0 {
                let (_, bytes, pts) = try sink.snapshot()
                if ContinuousClock.now >= nextProgress {
                    progress(min(0.98, pts / seconds * 0.98), pass, frames)
                    nextProgress = ContinuousClock.now.advanced(by: .milliseconds(450))
                }
                // Feedback from completed samples only. Correct drift gradually
                // throughout this pass, without re-encoding a successful output.
                if pts >= nextAdjustment, seconds - pts > 0.6 {
                    let remaining = max(0.5, seconds - pts - 1 / Double(max(1, fps)))
                    let desired = (Double(budget) - Double(bytes)) * 8 / remaining
                    let target = Int(min(Double(Int32.max), max(Double(rate) * 0.35, min(Double(rate) * 1.28, desired))))
                    if abs(target - lastRate) > max(1, lastRate / 200),
                       VTSessionSetProperty(session, key: kVTCompressionPropertyKey_AverageBitRate,
                                            value: NSNumber(value: target)) == noErr { lastRate = target }
                    nextAdjustment = pts + (remaining < 10 ? 0.4 : 2)
                }
            }
        }
        guard reader.status == .completed, frames > 0 else { throw reader.error ?? error("视频解码未完成") }
        try check(VTCompressionSessionCompleteFrames(session, untilPresentationTimeStamp: .invalid), "排空视频编码器")
        guard try sink.snapshot().0 == frames else { throw error("输入与成品帧数不一致") }
        let accelerated = try hardware(session, cpu: cpu)
        try Task.checkCancellation()
        try sink.close(duration)
        await sink.writer.finishWriting()
        guard sink.writer.status == .completed else { throw sink.writer.error ?? error("视频封装失败") }
        return (frames, accelerated, decoder.hdr)
    }

    private static func encodeSegments(_ source: URL, to target: URL, folder: URL, budget: Int64,
                                       format: Format, cpu: Bool, scale: CMTimeScale, fps: Float, seconds: Double,
                                       interval: Int, pass: Int, progress: @escaping Progress) async throws -> (Bool, StaticHDR) {
        #if FSR_NATIVE_ENGINE
        let fs = FileManager.default
        let workspace = target.deletingLastPathComponent().appendingPathComponent(UUID().uuidString)
        try fs.createDirectory(at:workspace, withIntermediateDirectories:false)
        defer { try? fs.removeItem(at:workspace) }
        guard let step = Int32(exactly:interval),
              let parts = fs_parts_open(source.path, target.path, step, { Task.isCancelled ? 1 : 0 }) else {
            throw error("此轨道无法分段续作，请关闭续作后重试")
        }
        defer { fs_parts_close(parts) }
        let slice = workspace.appendingPathComponent("video.mp4")
        let result = workspace.appendingPathComponent("native.mp4")
        let hevc = format.subtype == kCMVideoCodecType_HEVC
        let rate = Int(min(Double(Int32.max), Double(budget) * 8 / seconds))
        guard rate >= 8000 else { throw error("剩余空间不足以编码视频") }
        var hdr = format.hdr
        var total = 0, accelerated = true
        while true {
            try Task.checkCancellation()
            var start: Int64 = 0, duration: Int64 = 0
            let count = fs_parts_read(parts, slice.path, &start, &duration)
            try Task.checkCancellation()
            if count == 0 { break }
            guard count > 0, duration > 0 else { throw error("无法安全分段，请关闭续作或检查可用空间") }
            defer { try? fs.removeItem(at:slice) }
            let segment = try ResumeStore.Segment(folder:folder, input:slice, budget:budget, start:start, frames:Int(count))
            let begin = Double(start) / Double(scale), span = CMTime(value:duration,timescale:scale)
            let previous = total
            let record: ResumeStore.Record
            if let saved = try segment.resume() {
                record = saved
            } else {
                var notes = StaticHDR()
                var hardware = false
                if cpu {
                    notes = try await NativeEngine.encode(input:slice,output:result,rate:rate,
                        tenBit:hevc && format.profileCode == 2, hevc:hevc,
                        movieFPS:fs_parts_fps(parts), movieSeconds:seconds) { n, elapsed in
                        progress(min(0.97,(begin + elapsed) / seconds * 0.97), pass, previous+n)
                    }
                } else {
                    let asset = AVURLAsset(url:slice,options:[AVURLAssetPreferPreciseDurationAndTimingKey:true])
                    guard let track = try await asset.loadTracks(withMediaType:.video).first,
                          try await track.load(.naturalTimeScale) == scale else { throw error("分段视频时钟不符") }
                    let localBudget = max(1,Int64(Double(budget) * min(1,span.seconds / seconds)))
                    let response = try await encode(asset,track:track,format:format,to:result,budget:localBudget,
                        duration:span,fps:fps,scale:scale,pass:pass,cpu:false) { p, _, n in
                        progress(min(0.97,(begin+p*span.seconds) / seconds * 0.97),pass,previous+n)
                    }
                    guard response.0 == Int(count) else { throw error("分段帧数不符，请关闭续作后重试") }
                    hardware = response.1
                    notes = response.2
                }
                record = try segment.save(result, hardware:hardware, hdr:notes)
            }
            for (key,value) in record.hdr { try hdr.add(key,value) }
            accelerated = accelerated && record.hardware
            let joined = fs_parts_append(parts,segment.url.path)
            try Task.checkCancellation()
            guard joined == 0 else { throw error("各段编码参数不一致或空间不足，未拼接。请关闭续作后重试") }
            total += record.frames
            progress(min(0.97,(begin+span.seconds) / seconds * 0.97),pass,total)
        }
        guard total > 0, Int(fs_parts_finish(parts)) == total else { throw error("合并分段时帧数或文件校验失败") }
        return (accelerated,hdr)
        #else
        throw error("此安装包不支持分段续作")
        #endif
    }

    // The initial x265 ABR overshoot is concentrated in the first few
    // seconds. Reserve a fraction of the video allocation only, never PCM.
    static func initialBudget(available: Int64, seconds: Double, native: Bool) -> Int64 {
        let margin = native && seconds < 10 ? min(0.03, 0.10 / seconds) : 0.01
        let safety = margin > 0.01 ? Int64(Double(available) * margin) : available / 100
        return available - min(available / 10, max(2048, safety))
    }

    static func run(_ source: URL, output: URL, cap: Int64, cpu: Bool = false, mkvVideo: Bool = false,
                    maxAttempts: Int = 3, checkpoint: URL? = nil, segmentSeconds: Int = 90, progress: @escaping Progress) async throws -> Result {
        guard ["mp4", "m4v", "mov"].contains(source.pathExtension.lowercased()) else {
            throw error("原格式压缩目前支持 MP4、M4V 和 MOV")
        }
        let asset = AVURLAsset(url: source, options: [AVURLAssetPreferPreciseDurationAndTimingKey: true])
        let videos = try await asset.loadTracks(withMediaType: .video)
        guard videos.count == 1, let track = videos.first else { throw error("原格式压缩需要一条视频轨") }
        let formats = try await track.load(.formatDescriptions)
        guard formats.count == 1 else { throw error("暂不支持中途切换视频格式的素材") }
        let format = try Format(formats[0])
        let native = cpu && NativeEngine.available
        let hevc = format.subtype == kCMVideoCodecType_HEVC
        let tenBit = hevc && format.profileCode == 2
        let encoder = tenBit ? nativeEncoder : (hevc ? "HEVC Main · FFmpeg / libx265" : "H.264 · FFmpeg / libx264")
        let range = try await track.load(.timeRange)
        let fps = try await track.load(.nominalFrameRate)
        let scale = try await track.load(.naturalTimeScale)
        guard range.duration.isNumeric, range.duration.seconds > 0, scale > 0, fps.isFinite else {
            throw error("无法读取视频时钟")
        }
        let retained = try MovieTimeline.retainedBytes(source)
        let available = cap - retained - 1
        guard available > 4096, Double(available) * 8 / range.duration.seconds > 8000 else {
            throw error("上限不足以容纳原音轨、其他轨道和视频，请提高上限")
        }
        var budget = initialBudget(available: available, seconds: range.duration.seconds, native: native)
        var history: [Attempt] = []
        let files = FileManager.default
        guard (1...3).contains(maxAttempts) else { throw error("已达到重试次数上限") }
        for pass in 1...maxAttempts {
            try Task.checkCancellation()
            let started = ContinuousClock.now
            progress(0, pass, 0)
            let video = output.deletingLastPathComponent()
                .appendingPathComponent(native ? "native.mp4" : UUID().uuidString + ".mp4")
            guard !files.fileExists(atPath: video.path) else { throw error("视频缓存文件已存在，请重试") }
            defer { try? files.removeItem(at: video) }
            let accelerated: Bool
            var hdr = format.hdr
            let segmented = checkpoint != nil && NativeEngine.available && range.duration.seconds > Double(segmentSeconds)
            if segmented, let checkpoint {
                let outcome = try await encodeSegments(source, to:video, folder:checkpoint,
                    budget:budget, format:format, cpu:cpu, scale:scale, fps:fps, seconds:range.duration.seconds,
                    interval:segmentSeconds, pass:pass, progress:progress)
                accelerated = outcome.0
                hdr = outcome.1
            } else if native {
                let seconds = range.duration.seconds
                let rate = Int(min(Double(Int32.max), Double(budget) * 8 / seconds))
                guard rate >= 8000 else { throw error("剩余空间不足以按原规格编码视频") }
                let decoded = try await NativeEngine.encode(input: source, output: video, rate: rate, tenBit: tenBit,
                                              hevc: hevc, movie: !mkvVideo) {
                    count, elapsed in
                    guard elapsed.isFinite, elapsed >= 0, count > 0 else { return }
                    progress(min(0.98, elapsed / seconds * 0.98), pass, count)
                }
                for (key, bytes) in decoded.values { try hdr.add(key, bytes) }
                accelerated = false
            } else {
                let result = try await encode(asset, track: track, format: format, to: video, budget: budget,
                    duration: range.duration, fps: fps, scale: scale, pass: pass, cpu: cpu, progress: progress)
                accelerated = result.1
                for (key,value) in result.2.values { try hdr.add(key,value) }
            }
            try Task.checkCancellation()
            let frames = try MovieTimeline.replaceVideo(source, encoded: video, output: output, hdr: hdr,
                                                        verifyEveryStart: native || segmented)
            progress(0.985, pass, frames)
            try Task.checkCancellation()
            var fresh = output
            fresh.removeAllCachedResourceValues()
            let size = try fresh.resourceValues(forKeys: [.fileSizeKey]).fileSize ?? 0
            guard size > 0 else { throw error("未能生成完整文件") }
            history.append(Attempt(videoBudget: budget, bytes: size, since: started))
            // In MKV mode this MP4 is temporary. Its new sample table can
            // differ in size. Only the actual remux should trigger a retry.
            if !mkvVideo && Int64(size) >= cap {
                try files.removeItem(at: output)
                let ratio = Double(available) / Double(max(1, Int64(size) - retained))
                budget = Int64(Double(budget) * min(0.97, ratio * 0.975))
                continue
            }
            let result = AVURLAsset(url: output, options: [AVURLAssetPreferPreciseDurationAndTimingKey: true])
            let outVideo = try await result.loadTracks(withMediaType: .video)
            let all = try await asset.load(.tracks)
            let resultTracks = try await result.load(.tracks)
            let transform = try await track.load(.preferredTransform)
            guard resultTracks.map(\.mediaType) == all.map(\.mediaType), let videoTrack = outVideo.first,
                  let outDescription = try await videoTrack.load(.formatDescriptions).first,
                  try await videoTrack.load(.preferredTransform) == transform,
                  abs(try await videoTrack.load(.timeRange).duration.seconds - range.duration.seconds) <= 0.001
            else { throw error("成品轨道、方向或时长校验失败") }
            try format.verify(outDescription)
            return Result(hardware: accelerated, encoder: native ? encoder : format.name, frames: frames, history: history)
        }
        throw error("编码器无法在保留原参数的情况下满足大小上限，未交付超限文件")
    }
}
