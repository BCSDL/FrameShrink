import AVFoundation
import AudioToolbox

enum MKVAudioEncoder: String, CaseIterable, Sendable, Identifiable {
    case aac = "AAC", ac3 = "AC-3", eac3 = "E-AC-3"
    var id: String { rawValue }
    var name: String {
        switch self {
        case .aac: return "aac"
        case .ac3: return "ac3"
        case .eac3: return "eac3"
        }
    }
}

enum MovieAudioEncoder: String, CaseIterable, Sendable {
    case aac = "AAC", ac3 = "AC-3", eac3 = "E-AC-3", alac = "ALAC", flac = "FLAC"
    var name: String { rawValue.replacingOccurrences(of:"-",with:"").lowercased() }
    var lossless: Bool { self == .alac || self == .flac }
    var format: AudioFormatID {
        switch self {
        case .aac: return kAudioFormatMPEG4AAC
        case .ac3: return kAudioFormatAC3
        case .eac3: return kAudioFormatEnhancedAC3
        case .alac: return kAudioFormatAppleLossless
        case .flac: return kAudioFormatFLAC
        }
    }
}

enum AudioPolicy: String, CaseIterable, Identifiable, Sendable {
    case copy, auto, emergency, proportional
    var id: String { rawValue }
    var title: String {
        switch self {
        case .copy: return "所有音轨原样复制"
        case .auto: return "自动判断（可能只留一轨）"
        case .emergency: return "单轨应急 · 逐级降低"
        case .proportional: return "保持原音频体积占比"
        }
    }
}

enum AudioStrategy {
    private static func fail(_ reason: String) -> ExportError { .message(reason) }

    struct Track {
        let bytes: Int64
        let isDefault: Bool
    }
    enum Action: Equatable {
        case copy, drop, encode(Int64)
    }
    struct Plan {
        let policy: AudioPolicy
        let actions: [Action]
        let originalBytes: Int64
        let budget: Int64
    }

    // Use integer arithmetic for both allocation and the final fraction check.
    // A few GiB squared already exceeds the range of a signed 64-bit value.
    private static func fraction(_ value: Int64, _ numerator: Int64, _ denominator: Int64) -> Int64 {
        denominator.dividingFullWidth(value.multipliedFullWidth(by: numerator)).quotient
    }

    static func plan(_ tracks: [Track], fileBytes: Int64, overhead: Int64, cap: Int64,
                     policy: AudioPolicy) throws -> Plan {
        guard fileBytes > 0, overhead >= 0, overhead <= fileBytes, cap > overhead else {
            throw fail("上限无法容纳封装、字幕及其他保留数据")
        }
        var total: Int64 = 0
        for track in tracks {
            guard track.bytes >= 0, track.bytes <= fileBytes - overhead - total else { throw fail("音频体积不符") }
            total += track.bytes
        }
        let available = cap - overhead - 1
        let selected: AudioPolicy
        if total == 0 { selected = .copy }
        else if policy == .auto {
            if total <= fraction(available, 35, 100) { selected = .copy }
            else if total >= available - fraction(available, 2, 5) { selected = .emergency }
            else { selected = .proportional }
        } else { selected = policy }
        let primary = tracks.firstIndex(where: { $0.isDefault }) ?? 0
        let budget: Int64
        switch selected {
        case .copy: budget = total
        case .emergency: budget = fraction(available, 15, 100)
        case .proportional: budget = fraction(available, total, fileBytes)
        case .auto: throw fail("音频策略未确定")
        }
        let actions: [Action] = try tracks.enumerated().map { i, track in
            if selected == .copy { return .copy }
            if selected == .emergency && i != primary { return .drop }
            let share = selected == .emergency ? budget : fraction(budget, track.bytes, total)
            if track.bytes <= share { return .copy }
            guard share > 0 else { throw fail("音频预算过小，请提高大小上限") }
            return .encode(share)
        }
        return Plan(policy: selected, actions: actions, originalBytes: total, budget: budget)
    }

    private static func verify(_ plan: Plan, sourceBytes: Int64, resultBytes: Int64, audioBytes: Int64) throws {
        guard audioBytes >= 0, audioBytes < resultBytes, audioBytes <= plan.budget else {
            throw fail("实际音频超过分配的空间，未交付成品")
        }
        if plan.policy == .proportional && audioBytes > fraction(resultBytes, plan.originalBytes, sourceBytes) {
            throw fail("成品比预计更小，实际音频占比超过原片，请降低音频预算或选择单轨应急")
        }
    }

    private static func size(_ url: URL) throws -> Int64 {
        guard let n = try url.resourceValues(forKeys: [.fileSizeKey]).fileSize, n > 0 else {
            throw fail("音频处理所需的文件为空")
        }
        return Int64(n)
    }

    private static let rates = [320,288,256,240,224,208,192,176,160,144,128,120,112,104,96,88,
                                80,72,64,60,56,52,48,44,40,36,32,28,24,20,16]
    static func bitrates(budget: Int64, seconds: Double, sampleRate: Int, channels: Int) throws -> [Int] {
        guard (1...2).contains(channels), seconds.isFinite, seconds > 0,
              [8000,11025,12000,16000,22050,24000,32000,44100,48000,64000,88200,96000].contains(sampleRate) else {
            throw fail("当前 AAC 转码仅支持常用采样率的单声道或立体声，请改为原样复制")
        }
        let effectiveDuration = seconds + 3072 / Double(sampleRate)
        let ceiling = min(Double(160_000 * channels), Double(sampleRate * channels * 6),
                          Double(budget) * 8 * 0.96 / effectiveDuration)
        let choices = rates.map { $0 * 1000 }.filter { $0 >= 16_000 * channels && Double($0) <= ceiling }
        guard !choices.isEmpty else { throw fail("音频预算不足以保留原声道和采样率，请提高上限") }
        return choices
    }

    static func nativeBitrates(_ encoder: MKVAudioEncoder, budget: Int64, seconds: Double,
                               sampleRate: Int, channels: Int) throws -> [Int] {
        guard seconds.isFinite, seconds > 0, (1...6).contains(channels) || (encoder == .aac && channels == 8),
              [8000,11025,12000,16000,22050,24000,32000,44100,48000,64000,88200,96000].contains(sampleRate) else {
            throw fail("无法按原声道数或采样率转码，请改为原样复制")
        }
        let limit = Double(budget) * 8 * 0.96 / (seconds + 3072 / Double(sampleRate))
        var choices: [Int]
        if encoder == .aac {
            let upper = min(160_000 * channels, sampleRate * channels * 6)
            let extended = stride(from: 1280, to: 320, by: -32)
            choices = (Array(extended) + rates).map { $0 * 1000 }.filter {
                $0 >= 16_000 * channels && $0 <= upper && Double($0) <= limit
            }
        } else {
            guard [32000, 44100, 48000].contains(sampleRate) else {
                throw fail("AC-3 和 E-AC-3 需要 32、44.1 或 48 kHz，请选择 AAC 或原样复制")
            }
            let ac3 = [640,576,512,448,384,320,256,224,192,160,128,112,96,80,64,56,48,40,32]
            choices = ac3.map { $0 * 1000 }.filter { $0 >= channels * 32_000 && Double($0) <= limit }
        }
        guard !choices.isEmpty else { throw fail("音频预算不足以保留原声道和采样率，请提高上限") }
        return choices
    }

    private static func audioBytes(_ url: URL) throws -> Int64 {
        let audio = try MovieTimeline.audioIndex(url)
        guard audio.count == 1, audio[0].bytes > 0 else { throw fail("音频样本表无效") }
        return audio[0].bytes
    }

    // Retry only the affected audio track. Never pay for another video pass
    // merely because a VBR audio encoder exceeded its nominal bit rate.
    private static func render(_ output: URL, budget: Int64, seconds: Double, rate: Int, channels: Int,
                               native: MKVAudioEncoder? = nil, mkv: Bool = false, movie: MovieAudioEncoder = .aac,
                               write: (Int) async throws -> Void) async throws -> Int64 {
        let choices: [Int]
        if movie.lossless {
            choices = [1] // Lossless encoders choose their own bitrate. Check actual bytes once.
        } else if let native {
            choices = try nativeBitrates(native, budget: budget, seconds: seconds, sampleRate: rate, channels: channels)
        } else {
            choices = try bitrates(budget: budget, seconds: seconds, sampleRate: rate, channels: channels)
        }
        var limit = Double(choices[0])
        for bitrate in choices where Double(bitrate) <= limit {
            try Task.checkCancellation()
            try await write(bitrate)
            let bytes = try audioBytes(output)
            if bytes <= budget {
                // In MKV mode the C decoder/encoder and remuxer validate the
                // exact sample count, delay, layout and rate. AVFoundation may
                // not be able to open all valid AC-3/E-AC-3 layouts.
                if mkv && native != nil { return bytes }
                let asset = AVURLAsset(url: output, options: [AVURLAssetPreferPreciseDurationAndTimingKey: true])
                guard let track = try await asset.loadTracks(withMediaType: .audio).first,
                      let format = try await track.load(.formatDescriptions).first,
                      let actual = CMAudioFormatDescriptionGetStreamBasicDescription(format)?.pointee,
                      actual.mFormatID == movie.format, actual.mSampleRate == Double(rate),
                      Int(actual.mChannelsPerFrame) == channels,
                      abs(try await track.load(.timeRange).duration.seconds - seconds) < 0.10 else {
                    throw fail(movie.rawValue + " 无法在此系统确认格式、时长、声道或采样率")
                }
                return bytes
            }
            try FileManager.default.removeItem(at: output)
            limit = Double(bitrate) * Double(budget) / Double(bytes) * 0.97
        }
        throw fail("音频编码器无法在保留原声道和采样率的前提下满足音频预算")
    }

    private static func writeAAC(_ url: URL, rate: Int, channels: Int, bitrate: Int,
                                 next: () throws -> CMSampleBuffer?) async throws {
        let writer = try AVAssetWriter(outputURL: url, fileType: .m4a)
        let settings: [String: Any] = [AVFormatIDKey: kAudioFormatMPEG4AAC, AVSampleRateKey: rate,
                                       AVNumberOfChannelsKey: channels, AVEncoderBitRateKey: bitrate]
        guard writer.canApply(outputSettings: settings, forMediaType: .audio) else { throw fail("设备不支持目标 AAC 参数") }
        let input = AVAssetWriterInput(mediaType: .audio, outputSettings: settings)
        guard writer.canAdd(input) else { throw fail("无法创建 AAC 音轨") }
        writer.add(input)
        defer { if writer.status == .writing { writer.cancelWriting() } }
        guard writer.startWriting() else { throw writer.error ?? fail("无法启动音频编码器") }
        var started = false
        while true {
            try Task.checkCancellation()
            guard writer.status == .writing else { throw writer.error ?? fail("音频编码中断") }
            if started && !input.isReadyForMoreMediaData { try await Task.sleep(nanoseconds: 2_000_000); continue }
            guard let sample = try next() else { break }
            if sample.numSamples == 0 { continue }
            if !started {
                writer.startSession(atSourceTime: sample.presentationTimeStamp)
                started = true
            }
            guard input.append(sample) else { throw writer.error ?? fail("AAC 写入失败") }
        }
        guard started else { throw fail("音轨没有可用样本") }
        input.markAsFinished()
        await writer.finishWriting()
        try Task.checkCancellation()
        guard writer.status == .completed else { throw writer.error ?? fail("音轨未完整写入") }
    }

    private typealias MovieEntry = (id: Int32, bytes: Int64, enabled: Bool)
    private static func moviePlan(_ source: URL, _ indexed: [MovieEntry], _ cap: Int64,
                                  _ policy: AudioPolicy) throws -> Plan {
        var overhead = try MovieTimeline.retainedBytes(source)
        for entry in indexed {
            guard entry.bytes <= overhead else { throw fail("原片索引的音频长度无效") }
            overhead -= entry.bytes
        }
        return try plan(indexed.map { Track(bytes: $0.bytes, isDefault: $0.enabled) }, fileBytes: size(source),
                        overhead: overhead, cap: cap, policy: policy)
    }

    static func prepareMovie(source: URL, folder: URL, cap: Int64, policy: AudioPolicy,
                             allowSystemAudio: Bool = true, encoder: MovieAudioEncoder = .aac) async throws -> URL {
        if policy == .copy { return source }
        let indexed = try MovieTimeline.audioIndex(source)
        let decision = try moviePlan(source, indexed, cap, policy)
        if decision.policy == .copy { return source }
        let asset = AVURLAsset(url: source, options: [AVURLAssetPreferPreciseDurationAndTimingKey: true])
        let tracks = try await asset.loadTracks(withMediaType: .audio)
        var removed = Set<Int32>(), replacements = [Int32: URL]()
        defer { for url in replacements.values { try? FileManager.default.removeItem(at: url) } }
        for (entry, action) in zip(indexed, decision.actions) {
            guard let track = tracks.first(where: { $0.trackID == entry.id }) else {
                throw fail("系统无法识别所有音轨，请改为原样复制")
            }
            switch action {
            case .copy: continue
            case .drop: removed.insert(entry.id)
            case .encode(let budget):
                let formats = try await track.load(.formatDescriptions)
                let range = try await track.load(.timeRange)
                guard formats.count == 1,
                      let desc = CMAudioFormatDescriptionGetStreamBasicDescription(formats[0])?.pointee,
                      let rate = Int(exactly: desc.mSampleRate) else { throw fail("音频格式或采样率不受支持") }
                let channels = Int(desc.mChannelsPerFrame)
                let url = folder.appendingPathComponent(UUID().uuidString + ".m4a")
                replacements[entry.id] = url
                if !allowSystemAudio && NativeEngine.available {
                    guard encoder != .flac || source.pathExtension.lowercased() == "mp4" else {
                        throw fail("FLAC 只用于 MP4，请改选 ALAC 或原样复制")
                    }
                    let lossy = MKVAudioEncoder(rawValue:encoder.rawValue) ?? .aac
                    _ = try await render(url, budget: budget, seconds: range.duration.seconds, rate: rate,
                                         channels: channels, native: lossy, movie:encoder) { bps in
                        _ = try NativeEngine.renderAudio(input: source, track: Int(entry.id), mkv: false, output: url,
                                                         encoder: lossy, sampleRate: rate, channels: channels, bitrate: bps,
                                                         movie:encoder)
                    }
                    continue
                }
                let isolated = folder.appendingPathComponent(UUID().uuidString + ".m4a")
                defer { try? FileManager.default.removeItem(at: isolated) }
                let system = useSystemDefault(allowSystemAudio)
                if !system {
                    try requireCodec(kAudioFormatMPEG4AAC, encoding: true, hardware: allowSystemAudio)
                }
                let separateDecoder = !system && desc.mFormatID != kAudioFormatLinearPCM &&
                    (allowSystemAudio || !CodecSupport.softwareOnly(desc.mFormatID, encoding: false))
                if separateDecoder {
                    try requireCodec(desc.mFormatID, encoding: false, hardware: allowSystemAudio)
                    guard [kAudioFormatMPEG4AAC, kAudioFormatAppleLossless].contains(desc.mFormatID) else {
                        throw fail("此封装暂不支持指定音频解码器，请选择原样复制")
                    }
                    try MovieTimeline.extractAudio(source, id: entry.id, output: isolated)
                }
                _ = try await render(url, budget: budget, seconds: range.duration.seconds, rate: rate, channels: channels) { bps in
                    if separateDecoder {
                        try withAudioReader(isolated, rate: rate, channels: channels, hardware: allowSystemAudio) { read in
                            try encodeAAC(url, rate: rate, channels: channels, bitrate: bps,
                                          hardware: allowSystemAudio, read: read)
                        }
                        return
                    }
                    let reader = try AVAssetReader(asset: asset)
                    reader.timeRange = range
                    let feed = AVAssetReaderTrackOutput(track: track, outputSettings: [
                        AVFormatIDKey: kAudioFormatLinearPCM, AVLinearPCMIsFloatKey: true,
                        AVLinearPCMBitDepthKey: 32, AVLinearPCMIsBigEndianKey: false, AVLinearPCMIsNonInterleaved: false
                    ])
                    guard reader.canAdd(feed) else { throw fail("系统无法解码此音轨") }
                    reader.add(feed)
                    guard reader.startReading() else { throw reader.error ?? fail("音轨读取失败") }
                    defer { if reader.status == .reading { reader.cancelReading() } }
                    if system {
                        try await writeAAC(url, rate: rate, channels: channels, bitrate: bps) {
                            feed.copyNextSampleBuffer()
                        }
                    } else {
                        try encodeAAC(url, rate: rate, channels: channels, bitrate: bps, hardware: allowSystemAudio) {
                            while let sample = feed.copyNextSampleBuffer() {
                                try Task.checkCancellation()
                                if sample.numSamples == 0 { continue }
                                return try pcmBlock(sample, rate: rate, channels: channels)
                            }
                            return nil
                        }
                    }
                    guard reader.status == .completed else { throw reader.error ?? fail("音频读取中断") }
                }
            }
        }
        if removed.isEmpty && replacements.isEmpty { return source }
        let output = folder.appendingPathComponent(UUID().uuidString).appendingPathExtension(source.pathExtension)
        try MovieTimeline.replaceMovieAudio(source, output: output, replacements: replacements, dropping: removed)
        let edited = AVURLAsset(url: output, options: [AVURLAssetPreferPreciseDurationAndTimingKey: true])
        let after = try await edited.loadTracks(withMediaType: .audio)
        guard after.count == tracks.count - removed.count else { throw fail("处理后的音轨数量不符") }
        try MovieTimeline.verifyAudioClock(source, output, converted: Set(replacements.keys))
        for before in tracks where !removed.contains(before.trackID) {
            guard let match = after.first(where: { $0.trackID == before.trackID }) else { throw fail("音轨编号改变") }
            if replacements[before.trackID] != nil { continue }
            let a = try await before.load(.timeRange), b = try await match.load(.timeRange)
            guard abs(a.start.seconds - b.start.seconds) <= 0.01,
                  abs(a.duration.seconds - b.duration.seconds) <= 0.01 else { throw fail("音轨时间改变") }
        }
        return output
    }

    static func verifyMovie(_ output: URL, source: URL, cap: Int64, policy: AudioPolicy) throws {
        if policy == .copy { return }
        let before = try MovieTimeline.audioIndex(source)
        let decision = try moviePlan(source, before, cap, policy)
        let expected = zip(before, decision.actions).filter { $0.1 != .drop }
        let actual = try MovieTimeline.audioIndex(output)
        guard expected.count == actual.count else { throw fail("成品音轨数量不一致") }
        let converted = Set(expected.compactMap { pair -> Int32? in
            if case .encode = pair.1 { return pair.0.id }
            return nil
        })
        if !converted.isEmpty { try MovieTimeline.verifyAudioClock(source, output, converted: converted) }
        var bytes: Int64 = 0
        for ((entry, action), lane) in zip(expected, actual) {
            guard entry.id == lane.id, action != .copy || lane.bytes == entry.bytes,
                  lane.bytes <= decision.budget - bytes else { throw fail("音轨编号或体积核对失败") }
            bytes += lane.bytes
        }
        try verify(decision, sourceBytes: size(source), resultBytes: size(output), audioBytes: bytes)
    }

    private struct MKVTrack {
        let info: Track
        let rate: Int
        let channels: Int
        let floatPCM: Bool
        let seconds: Double
    }

    private static func mkvPlan(_ source: URL, _ folder: URL, _ cap: Int64,
                                _ policy: AudioPolicy) throws -> ([MKVTrack], Int64, Plan) {
        let file = folder.appendingPathComponent("info.txt")
        guard try size(file) < 1024 * 1024 else { throw fail("MKV 音频索引过大") }
        let text = try String(contentsOf: file, encoding: .utf8)
        let rows = try text.split(whereSeparator: \.isNewline).map { line in
            try line.split(whereSeparator: \.isWhitespace).map { word -> Int64 in
                guard let n = Int64(word), n >= 0 else { throw fail("MKV 音频索引无效") }
                return n
            }
        }
        let bytes = try size(source)
        guard let h = rows.first, h.count == 4, h[1] > 0, h[1] <= bytes, h[2] <= bytes - h[1],
              h[3] == Int64(rows.count - 1) else { throw fail("MKV 音频索引与文件不符") }
        let overhead = bytes - h[1] - h[2]
        var tracks = [MKVTrack]()
        for row in rows.dropFirst() {
            guard row.count == 6, row[0] == Int64(tracks.count), row[4] <= 1, row[5] <= 1 else {
                throw fail("MKV 音轨索引无效")
            }
            tracks.append(MKVTrack(info: Track(bytes: row[1], isDefault: row[4] == 1), rate: Int(row[2]),
                                   channels: Int(row[3]), floatPCM: row[5] == 1, seconds: Double(h[0]) / 1000))
        }
        let decision = try plan(tracks.map(\.info), fileBytes: bytes, overhead: overhead, cap: cap,
                                policy: policy)
        guard decision.originalBytes == h[2] else { throw fail("MKV 音频总长度与音轨样本不符") }
        return (tracks, overhead, decision)
    }

    private static func checked(_ code: OSStatus, _ operation: String) throws {
        guard code == noErr else { throw fail("\(operation)失败（AudioToolbox \(code)）") }
    }

    static func pcmBlock(_ sample: CMSampleBuffer, rate: Int, channels: Int) throws -> Data {
        guard sample.numSamples > 0, let buffer = sample.dataBuffer, let format = sample.formatDescription,
              let pcm = CMAudioFormatDescriptionGetStreamBasicDescription(format)?.pointee,
              pcm.mFormatID == kAudioFormatLinearPCM, pcm.mFormatFlags & kAudioFormatFlagIsFloat != 0,
              pcm.mFormatFlags & (kAudioFormatFlagIsNonInterleaved | kAudioFormatFlagIsBigEndian) == 0,
              pcm.mSampleRate == Double(rate), Int(pcm.mChannelsPerFrame) == channels,
              CMBlockBufferGetDataLength(buffer) == sample.numSamples * 4 * channels else {
            throw fail("解码后的 PCM 格式不匹配")
        }
        var data = Data(count: CMBlockBufferGetDataLength(buffer))
        let status = data.withUnsafeMutableBytes {
            CMBlockBufferCopyDataBytes(buffer, atOffset: 0, dataLength: $0.count,
                                       destination: $0.baseAddress!)
        }
        try checked(status, "读取 PCM")
        return data
    }

    // Simulators have no device codecs. Exercise the system path only there.
    private static func useSystemDefault(_ automatic: Bool) -> Bool {
        #if targetEnvironment(simulator)
        return automatic
        #else
        return false
        #endif
    }

    static func requireCodec(_ format: AudioFormatID, encoding: Bool, hardware: Bool) throws {
        if format == kAudioFormatLinearPCM { return }
        let required = hardware ? kAppleHardwareAudioCodecManufacturer : kAppleSoftwareAudioCodecManufacturer
        guard CodecSupport.audio(format, encoding: encoding).contains(required) else {
            let name = (format == kAudioFormatMPEG4AAC ? "AAC" : "音频") + (encoding ? "编码" : "解码")
            throw fail(hardware ? "该格式不支持硬件加速（\(name)），请尝试强制 CPU 软解软编或原样复制音轨"
                                : "未检出 \(name)所需的 CPU 编解码器，请选择原样复制音轨")
        }
    }

    // Must set the manufacturer *before* ClientDataFormat creates a converter.
    // Enforce the requested backend and check it again after configuration.
    private static func codecClient(_ file: ExtAudioFileRef, rate: Int, channels: Int, hardware: Bool) throws {
        let required = hardware ? kAppleHardwareAudioCodecManufacturer : kAppleSoftwareAudioCodecManufacturer
        var manufacturer = required
        let width = UInt32(MemoryLayout<UInt32>.size)
        try checked(ExtAudioFileSetProperty(file, kExtAudioFileProperty_CodecManufacturer,
                                            width, &manufacturer), "选择音频编解码器")
        guard let format = AVAudioFormat(commonFormat: .pcmFormatFloat32, sampleRate: Double(rate),
                                         channels: AVAudioChannelCount(channels), interleaved: true) else {
            throw fail("无法建立 PCM 格式")
        }
        var pcm = format.streamDescription.pointee
        try checked(ExtAudioFileSetProperty(file, kExtAudioFileProperty_ClientDataFormat,
                    UInt32(MemoryLayout<AudioStreamBasicDescription>.size), &pcm), "配置音频通道")
        var actual: UInt32 = 0, length = width
        try checked(ExtAudioFileGetProperty(file, kExtAudioFileProperty_CodecManufacturer, &length,
                                            &actual), "核对音频编解码器")
        guard actual == required else { throw fail("无法确认使用了所选音频编解码器") }
    }

    private static func withAudioReader(_ source: URL, rate: Int, channels: Int, hardware: Bool,
                                        use: (() throws -> Data?) throws -> Void) throws {
        guard (1...2).contains(channels), (8000...96000).contains(rate) else { throw fail("解码所需的音频参数无效") }
        var input: ExtAudioFileRef?
        try checked(ExtAudioFileOpenURL(source as CFURL, &input), "打开独立音轨")
        guard let input else { throw fail("无法读取独立音轨") }
        defer { ExtAudioFileDispose(input) }
        var desc = AudioStreamBasicDescription()
        var length = UInt32(MemoryLayout<AudioStreamBasicDescription>.size)
        try checked(ExtAudioFileGetProperty(input, kExtAudioFileProperty_FileDataFormat, &length, &desc), "核对独立音轨")
        guard desc.mSampleRate == Double(rate), desc.mChannelsPerFrame == UInt32(channels) else {
            throw fail("独立音轨声道或采样率改变")
        }
        try requireCodec(desc.mFormatID, encoding: false, hardware: hardware)
        try codecClient(input, rate: rate, channels: channels, hardware: hardware)
        try use {
            try Task.checkCancellation()
            var frames: UInt32 = 8192
            var chunk = Data(count: Int(frames) * 4 * channels)
            let status = chunk.withUnsafeMutableBytes { raw -> OSStatus in
                var buffers = AudioBufferList(mNumberBuffers: 1, mBuffers: AudioBuffer(
                    mNumberChannels: UInt32(channels), mDataByteSize: UInt32(raw.count), mData: raw.baseAddress))
                return ExtAudioFileRead(input, &frames, &buffers)
            }
            try checked(status, "音频解码")
            if frames == 0 { return nil }
            chunk.count = Int(frames) * 4 * channels
            return chunk
        }
    }

    static func decodeAudio(_ source: URL, rate: Int, channels: Int, hardware: Bool,
                            write: (Data) throws -> Void) throws {
        try withAudioReader(source, rate: rate, channels: channels, hardware: hardware) { read in
            while let chunk = try read() { try write(chunk) }
        }
    }

    static func encodeAAC(_ url: URL, rate: Int, channels: Int, bitrate: Int, hardware: Bool,
                          read: () throws -> Data?) throws {
        guard (1...2).contains(channels), (8000...96000).contains(rate), (16000...320000).contains(bitrate) else {
            throw fail("AAC 参数无效")
        }
        try requireCodec(kAudioFormatMPEG4AAC, encoding: true, hardware: hardware)
        var aac = AudioStreamBasicDescription()
        aac.mFormatID = kAudioFormatMPEG4AAC
        aac.mSampleRate = Float64(rate)
        aac.mChannelsPerFrame = UInt32(channels)
        var size = UInt32(MemoryLayout<AudioStreamBasicDescription>.size)
        try checked(AudioFormatGetProperty(kAudioFormatProperty_FormatInfo, 0, nil, &size, &aac), "建立 AAC 格式")
        var output: ExtAudioFileRef?
        try checked(ExtAudioFileCreateWithURL(url as CFURL, kAudioFileM4AType, &aac, nil, 0, &output), "建立 AAC 文件")
        guard let output else { throw fail("无法建立 AAC 文件") }
        var closed = false
        defer { if !closed { ExtAudioFileDispose(output) } }
        try codecClient(output, rate: rate, channels: channels, hardware: hardware)
        var converter: AudioConverterRef?
        size = UInt32(MemoryLayout<AudioConverterRef?>.size)
        try checked(ExtAudioFileGetProperty(output, kExtAudioFileProperty_AudioConverter,
                                            &size, &converter), "获取 AAC 编码器")
        guard let converter else { throw fail("未找到 AAC 编码器") }
        var target = UInt32(bitrate)
        try checked(AudioConverterSetProperty(converter, kAudioConverterEncodeBitRate,
                    UInt32(MemoryLayout<UInt32>.size), &target), "设置 AAC 码率")
        // A null CFArrayRef asks ExtAudioFile to refresh its converter
        // configuration. Pass the null pointer value, not a Swift object.
        var reset: UnsafeRawPointer?
        try checked(ExtAudioFileSetProperty(output, kExtAudioFileProperty_ConverterConfig,
                    UInt32(MemoryLayout<UnsafeRawPointer?>.size), &reset), "同步 AAC 码率")
        while var chunk = try read(), !chunk.isEmpty {
            try Task.checkCancellation()
            guard chunk.count % (channels * 4) == 0, chunk.count <= Int(UInt32.max) else {
                throw fail("PCM 数据没有按声道对齐")
            }
            let status = chunk.withUnsafeMutableBytes { raw -> OSStatus in
                var buffers = AudioBufferList(mNumberBuffers: 1, mBuffers: AudioBuffer(
                    mNumberChannels: UInt32(channels), mDataByteSize: UInt32(raw.count), mData: raw.baseAddress))
                return ExtAudioFileWrite(output, UInt32(raw.count / (4 * channels)), &buffers)
            }
            try checked(status, "AAC 编码")
        }
        closed = true
        try checked(ExtAudioFileDispose(output), "完成 AAC 编码")
    }

    private static func writePCM(_ source: URL, to url: URL, rate: Int, channels: Int, bitrate: Int) async throws {
        guard let format = AVAudioFormat(commonFormat: .pcmFormatFloat32, sampleRate: Double(rate),
                                         channels: AVAudioChannelCount(channels), interleaved: true) else {
            throw fail("无法建立浮点音频格式")
        }
        let file = try FileHandle(forReadingFrom: source)
        defer { try? file.close() }
        var position: Int64 = 0
        var stride = channels * 4
        try await writeAAC(url, rate: rate, channels: channels, bitrate: bitrate) {
            guard let data = try file.read(upToCount: 8192 * stride), !data.isEmpty else { return nil }
            guard data.count % stride == 0 else { throw fail("PCM 数据没有按声道对齐") }
            let count = data.count / stride
            var block: CMBlockBuffer?
            guard CMBlockBufferCreateWithMemoryBlock(allocator: nil, memoryBlock: nil, blockLength: data.count,
                    blockAllocator: nil, customBlockSource: nil, offsetToData: 0, dataLength: data.count,
                    flags: 0, blockBufferOut: &block) == noErr, let block else { throw fail("无法分配音频缓冲区") }
            let status = data.withUnsafeBytes { raw in
                CMBlockBufferReplaceDataBytes(with: raw.baseAddress!, blockBuffer: block,
                                              offsetIntoDestination: 0, dataLength: raw.count)
            }
            var time = CMSampleTimingInfo(duration: CMTime(value: 1, timescale: Int32(rate)),
                                           presentationTimeStamp: CMTime(value: position, timescale: Int32(rate)),
                                           decodeTimeStamp: .invalid)
            var sample: CMSampleBuffer?
            guard status == noErr, CMSampleBufferCreateReady(allocator: nil, dataBuffer: block,
                    formatDescription: format.formatDescription, sampleCount: count, sampleTimingEntryCount: 1,
                    sampleTimingArray: &time, sampleSizeEntryCount: 1, sampleSizeArray: &stride,
                    sampleBufferOut: &sample) == noErr, let sample else { throw fail("无法准备 PCM 样本") }
            position += Int64(count)
            return sample
        }
    }

    static func prepareMKV(source: URL, folder: URL, cap: Int64, policy: AudioPolicy,
                           allowSystemAudio: Bool = true, encoder: MKVAudioEncoder = .aac) async throws -> Int64 {
        let (tracks, overhead, decision) = try mkvPlan(source, folder, cap, policy)
        var audio: Int64 = 0
        for (i, track) in tracks.enumerated() {
            try Task.checkCancellation()
            let marker = folder.appendingPathComponent("\(i).drop")
            let encoded = folder.appendingPathComponent("\(i).m4a")
            guard !FileManager.default.fileExists(atPath: marker.path),
                  !FileManager.default.fileExists(atPath: encoded.path) else { throw fail("音频工作目录存在旧任务") }
            switch decision.actions[i] {
            case .copy: audio += track.info.bytes
            case .drop: try Data().write(to: marker, options: .withoutOverwriting)
            case .encode(let budget):
                if !allowSystemAudio && NativeEngine.available {
                    let duration = track.floatPCM
                        ? Double(track.info.bytes) / (4 * Double(track.channels) * Double(track.rate)) : track.seconds
                    var counts: (samples: Int64, skip: Int)?
                    audio += try await render(encoded, budget: budget, seconds: duration, rate: track.rate,
                                              channels: track.channels, native: encoder, mkv: true) { bps in
                        counts = try NativeEngine.renderAudio(input: source, track: i, mkv: true, output: encoded,
                                                              encoder: encoder, sampleRate: track.rate,
                                                              channels: track.channels, bitrate: bps)
                    }
                    guard let counts else { throw fail("缺少解码后的音频样本信息") }
                    try Data(String(counts.samples).utf8).write(to: folder.appendingPathComponent("\(i).samples"),
                                                              options: .withoutOverwriting)
                    try Data(String(counts.skip).utf8).write(to: folder.appendingPathComponent("\(i).skip"),
                                                           options: .withoutOverwriting)
                    continue
                }
                guard encoder == .aac else { throw fail("此音频编码器需要内置 FFmpeg 并选择强制 CPU") }
                guard track.floatPCM, (1...2).contains(track.channels), (8000...96000).contains(track.rate) else {
                    throw fail("系统音频转码需要单声道或立体声 32 位浮点 PCM，请选择强制 CPU 或原样复制")
                }
                let system = useSystemDefault(allowSystemAudio)
                if !system { try requireCodec(kAudioFormatMPEG4AAC, encoding: true, hardware: allowSystemAudio) }
                let pcm = folder.appendingPathComponent("\(i).pcm")
                defer { try? FileManager.default.removeItem(at: pcm) }
                try MKVBridge.pcm(source, folder, i)
                guard try size(pcm) == track.info.bytes else { throw fail("PCM 音轨提取不完整") }
                let duration = Double(track.info.bytes) / Double(4 * track.channels * track.rate)
                audio += try await render(encoded, budget: budget, seconds: duration, rate: track.rate,
                                          channels: track.channels) { bitrate in
                    if system {
                        try await writePCM(pcm, to: encoded, rate: track.rate, channels: track.channels, bitrate: bitrate)
                    } else {
                        let input = try FileHandle(forReadingFrom: pcm)
                        defer { try? input.close() }
                        try encodeAAC(encoded, rate: track.rate, channels: track.channels, bitrate: bitrate,
                                      hardware: allowSystemAudio) {
                            try input.read(upToCount: 8192 * 4 * track.channels)
                        }
                    }
                }
                let skip = try MovieTimeline.aacPriming(encoded)
                guard skip > 0, skip <= 8192 else { throw fail("无法确认 AAC 编码延迟，请改为原样复制音轨") }
                try Data(String(skip).utf8).write(to: folder.appendingPathComponent("\(i).skip"),
                                                 options: .withoutOverwriting)
            }
        }
        guard audio < cap - overhead else { throw fail("上限无法容纳原音轨，请提高上限或调整音频策略") }
        return audio + overhead
    }

    static func verifyMKV(_ output: URL, source: URL, folder: URL, cap: Int64, policy: AudioPolicy) throws {
        let (tracks, _, decision) = try mkvPlan(source, folder, cap, policy)
        var audio: Int64 = 0
        for (i, action) in decision.actions.enumerated() {
            let dropped = FileManager.default.fileExists(atPath: folder.appendingPathComponent("\(i).drop").path)
            let encoded = folder.appendingPathComponent("\(i).m4a")
            let converted = FileManager.default.fileExists(atPath: encoded.path)
            guard dropped == (action == .drop), converted == (action != .drop && action != .copy) else {
                throw fail("MKV 音轨处理与所选策略不符")
            }
            if dropped { continue }
            let bytes = converted ? try audioBytes(encoded) : tracks[i].info.bytes
            guard bytes <= decision.budget - audio else { throw fail("MKV 音频体积超出预算") }
            audio += bytes
        }
        try verify(decision, sourceBytes: size(source), resultBytes: size(output), audioBytes: audio)
    }
}
