import AVFoundation

private func mediaError(_ message: String) -> ExportError { .message(message) }

private func scaledTime(_ time: CMTime, rate: Double) throws -> CMTime {
    if !time.isNumeric { return time }
    let seconds = time.seconds / rate
    guard seconds.isFinite, abs(seconds) < Double(Int64.max) / 1_000_000_000 else {
        throw mediaError("倍速后的时间超出了封装能表示的范围")
    }
    return CMTime(seconds: seconds, preferredTimescale: 1_000_000_000)
}

private func adjustedBuffer(_ sample: CMSampleBuffer, rate: Double, offset: CMTime) throws -> CMSampleBuffer {
    if rate == 1 && offset == .zero { return sample }
    var times = try sample.sampleTimingInfos()
    for i in times.indices {
        func stamp(_ time: CMTime) throws -> CMTime {
            time.isNumeric ? try CMTimeAdd(scaledTime(time, rate: rate), offset) : time
        }
        times[i] = try CMSampleTimingInfo(duration: scaledTime(times[i].duration, rate: rate),
                                          presentationTimeStamp: stamp(times[i].presentationTimeStamp),
                                          decodeTimeStamp: stamp(times[i].decodeTimeStamp))
    }
    var copy: CMSampleBuffer?
    let code = times.withUnsafeBufferPointer { timing in
        CMSampleBufferCreateCopyWithNewTiming(allocator: kCFAllocatorDefault, sampleBuffer: sample,
            sampleTimingEntryCount: timing.count, sampleTimingArray: timing.baseAddress, sampleBufferOut: &copy)
    }
    guard code == noErr, let copy else { throw mediaError("无法在保留原始数据时调整时间戳") }
    return copy
}

private final class TrackPipe {
    let reader: AVAssetReader
    let output: AVAssetReaderTrackOutput
    let input: AVAssetWriterInput
    let rate: Double
    let offset: CMTime
    let isCaption: Bool
    var finished = false

    init(asset: AVAsset, track: AVAssetTrack, original: AVAssetTrack, rate: Double, offset: CMTime) async throws {
        reader = try AVAssetReader(asset: asset)
        output = AVAssetReaderTrackOutput(track: track, outputSettings: nil)
        output.alwaysCopiesSampleData = false
        guard reader.canAdd(output) else { throw mediaError("系统不能读取该轨道的原始数据") }
        reader.add(output)
        let formats = try await track.load(.formatDescriptions)
        guard let format = formats.first, formats.count == 1 else { throw mediaError("不支持轨道中途切换格式的素材") }
        input = AVAssetWriterInput(mediaType: track.mediaType, outputSettings: nil, sourceFormatHint: format)
        if track.mediaType != .audio { input.mediaTimeScale = 1_000_000 }
        if track.mediaType == .video { input.transform = try await original.load(.preferredTransform) }
        input.languageCode = try await original.load(.languageCode)
        input.extendedLanguageTag = try await original.load(.extendedLanguageTag)
        input.metadata = try await original.load(.metadata)
        input.marksOutputTrackAsEnabled = try await original.load(.isEnabled)
        self.rate = rate
        self.offset = offset
        isCaption = track.mediaType == .subtitle || track.mediaType == .text
    }

    func appendNext() throws {
        guard let sample = output.copyNextSampleBuffer() else {
            guard reader.status == .completed else { throw reader.error ?? mediaError("媒体轨道读取中断") }
            input.markAsFinished()
            finished = true
            return
        }
        // Readers also emit zero-sample control buffers (including end-of-track).
        // Track start/end are supplied explicitly when writing the new timeline.
        if sample.numSamples == 0 { return }
        if isCaption {
            // Plain QuickTime text samples contain a two-byte length and the text.
            // Additional modifiers may carry independent animation/karaoke clocks.
            guard let block = sample.dataBuffer else { throw mediaError("字幕缺少样本数据") }
            let bytes = CMBlockBufferGetDataLength(block)
            if bytes > 0 {
                var prefix = [UInt8](repeating: 0, count: 2)
                guard bytes >= 2, CMBlockBufferCopyDataBytes(block, atOffset: 0, dataLength: 2, destination: &prefix) == noErr else {
                    throw mediaError("字幕样本头无效")
                }
                let textEnd = 2 + Int(prefix[0])*256 + Int(prefix[1])
                if textEnd != bytes {
                    // QuickTime chapter names may end with an encoding hint box.
                    var hint = [UInt8](repeating: 0, count: 8)
                    guard textEnd + 12 == bytes,
                          CMBlockBufferCopyDataBytes(block, atOffset: textEnd, dataLength: 8, destination: &hint) == noErr,
                          hint == [0,0,0,12,0x65,0x6e,0x63,0x64] else {
                        throw mediaError("该字幕含样式、内置时码或非文本数据，无法验证变速后的对齐")
                    }
                }
            }
        }
        guard try input.append(adjustedBuffer(sample, rate: rate, offset: offset)) else {
            throw mediaError("封装器拒绝当前样本的格式或时间戳")
        }
    }
}

extension Exporter {
    func runSession(_ encoder: AVAssetExportSession, to output: URL, type: AVFileType) async throws {
        try checkCancellation()
        guard encoder.supportedFileTypes.contains(type) else { throw mediaError("系统不支持该导出封装") }
        session = encoder
        encoder.outputURL = output
        encoder.outputFileType = type
        await withCheckedContinuation { (continuation: CheckedContinuation<Void, Never>) in
            encoder.exportAsynchronously { continuation.resume() }
        }
        session = nil
        try checkCancellation()
        guard encoder.status == .completed else { throw encoder.error ?? mediaError("系统导出失败") }
    }

    func retime(_ source: URL, to output: URL, rate: Double, changePitch: Bool) async throws {
        guard rate.isFinite, rate > 0 else { throw mediaError("请输入大于零的倍数") }
        if rate == 1 {
            try await Task.detached { try FileManager.default.copyItem(at: source, to: output) }.value
            return
        }
        let asset = AVURLAsset(url: source, options: [AVURLAssetPreferPreciseDurationAndTimingKey: true])
        let tracks = try await asset.load(.tracks)
        guard tracks.filter({ $0.mediaType == .video }).count == 1,
              tracks.allSatisfy({ [.video, .audio, .text, .subtitle].contains($0.mediaType) }) else {
            throw mediaError("本机变速支持单视频、AAC 音轨和普通文本字幕；检测到无法安全处理的轨道")
        }
        let chapters = try await asset.loadChapterMetadataGroups(bestMatchingPreferredLanguages: Locale.preferredLanguages)
        if try DisplayMatrix.hasNeroChapters(source), chapters.isEmpty {
            throw mediaError("发现系统无法读取的章节，已停止以保留原时间轴")
        }
        let type: AVFileType = output.pathExtension.lowercased() == "mov" ? .mov : .mp4
        let writer = try AVAssetWriter(outputURL: output, fileType: type)
        writer.movieTimeScale = 1_000_000
        writer.metadata = try await asset.load(.metadata)
        var pipes: [TrackPipe] = []
        var keyed: [CMPersistentTrackID: AVAssetWriterInput] = [:]
        defer {
            if writer.status == .writing { writer.cancelWriting() }
            for pipe in pipes where pipe.reader.status == .reading { pipe.reader.cancelReading() }
        }
        for (index, track) in tracks.enumerated() {
            try checkCancellation()
            var inputAsset: AVAsset = asset, inputTrack = track, inputRate = rate, offset = CMTime.zero
            if track.mediaType == .audio {
                let formats = try await track.load(.formatDescriptions)
                guard formats.count == 1, CMFormatDescriptionGetMediaSubType(formats[0]) == kAudioFormatMPEG4AAC else {
                    throw mediaError("变速时音频需要重新渲染。本机当前支持 AAC 输入")
                }
                status = "正在调整音轨 " + String(index + 1)
                let range = try await track.load(.timeRange)
                let audio = AVMutableComposition()
                guard let lane = audio.addMutableTrack(withMediaType: .audio, preferredTrackID: kCMPersistentTrackID_Invalid) else { throw mediaError("无法创建音轨") }
                try lane.insertTimeRange(range, of: track, at: .zero)
                lane.scaleTimeRange(CMTimeRange(start: .zero, duration: range.duration),
                                    toDuration: try scaledTime(range.duration, rate: rate))
                guard let encoder = AVAssetExportSession(asset: audio, presetName: AVAssetExportPresetAppleM4A) else {
                    throw mediaError("此设备无法导出变速音轨")
                }
                encoder.audioTimePitchAlgorithm = changePitch ? .varispeed : .spectral
                let audioURL = output.deletingLastPathComponent().appendingPathComponent("audio-" + String(index) + ".m4a")
                try await runSession(encoder, to: audioURL, type: .m4a)
                let rendered = AVURLAsset(url: audioURL)
                guard let first = try await rendered.loadTracks(withMediaType: .audio).first else { throw mediaError("变速音轨为空") }
                inputAsset = rendered
                inputTrack = first
                inputRate = 1
                let renderedRange = try await first.load(.timeRange)
                offset = try CMTimeSubtract(scaledTime(range.start, rate: rate), renderedRange.start)
            }
            let pipe = try await TrackPipe(asset: inputAsset, track: inputTrack, original: track, rate: inputRate, offset: offset)
            guard writer.canAdd(pipe.input) else { throw mediaError("系统不能原样封装视频或字幕轨") }
            writer.add(pipe.input)
            pipes.append(pipe)
            keyed[track.trackID] = pipe.input
        }
        for track in tracks {
            let associations = try await track.load(.availableTrackAssociationTypes)
            for kind in associations {
                let targets = try await track.loadAssociatedTracks(ofType: kind)
                for target in targets {
                    guard let from = keyed[track.trackID], let to = keyed[target.trackID],
                          from.canAddTrackAssociation(withTrackOf: to, type: kind.rawValue) else {
                        throw mediaError("无法在输出中保留章节或轨道关联")
                    }
                    from.addTrackAssociation(withTrackOf: to, type: kind.rawValue)
                }
            }
        }
        let duration = try await asset.load(.duration)
        let target = try scaledTime(duration, rate: rate)
        guard target.isNumeric, target > .zero, writer.startWriting() else { throw writer.error ?? mediaError("变速后的时长超出系统支持范围") }
        writer.startSession(atSourceTime: .zero)
        for pipe in pipes {
            guard pipe.reader.startReading() else { throw pipe.reader.error ?? mediaError("无法开始读取媒体轨道") }
        }
        status = "正在复制原始视频帧和对齐字幕"
        while pipes.contains(where: { !$0.finished }) {
            try checkCancellation()
            guard writer.status == .writing else { throw writer.error ?? mediaError("封装写入中断") }
            var progressed = false
            for pipe in pipes where !pipe.finished && pipe.input.isReadyForMoreMediaData {
                try pipe.appendNext()
                progressed = true
            }
            if progressed { await Task.yield() } else { try await Task.sleep(nanoseconds: 2_000_000) }
        }
        writer.endSession(atSourceTime: target)
        await writer.finishWriting()
        guard writer.status == .completed else { throw writer.error ?? mediaError("无法结束变速文件") }
        try checkCancellation()
        status = "正在校验每个视频样本与播放时刻"
        let result = AVURLAsset(url: output, options: [AVURLAssetPreferPreciseDurationAndTimingKey: true])
        let outTracks = try await result.load(.tracks)
        let actualDuration = try await result.load(.duration)
        guard outTracks.count == tracks.count, abs(target.seconds - actualDuration.seconds) < 0.06 else { throw mediaError("变速成品时长或轨道数不符") }
        for (before, after) in zip(tracks, outTracks) {
            guard before.mediaType == after.mediaType else { throw mediaError("变速成品轨道类型不符") }
            if before.mediaType == .audio {
                let orig = try await before.load(.timeRange)
                let dest = try await after.load(.timeRange)
                guard abs(orig.start.seconds/rate - dest.start.seconds) < 0.08,
                      abs(orig.duration.seconds/rate - dest.duration.seconds) < 0.1 else { throw mediaError("音轨未与变速后的时间轴对齐") }
            } else {
                try await verifySamples(asset, before, result, after, rate: rate)
            }
        }
        let groups = try await result.loadChapterMetadataGroups(bestMatchingPreferredLanguages: Locale.preferredLanguages)
        guard groups.count == chapters.count else { throw mediaError("变速后的章节数量不符") }
        for (before,after) in zip(chapters,groups) {
            guard abs(before.timeRange.start.seconds/rate - after.timeRange.start.seconds) < 0.005,
                  abs(before.timeRange.duration.seconds/rate - after.timeRange.duration.seconds) < 0.005 else {
                throw mediaError("章节起止时间未对齐")
            }
        }
    }

    private func verifySamples(_ source: AVAsset, _ before: AVAssetTrack, _ result: AVAsset, _ after: AVAssetTrack, rate: Double) async throws {
        let sourceRange = try await before.load(.timeRange), outputRange = try await after.load(.timeRange)
        guard abs(sourceRange.start.seconds/rate - outputRange.start.seconds) <= 0.002,
              abs(sourceRange.duration.seconds/rate - outputRange.duration.seconds) <= 0.002 else { throw mediaError("轨道起止时间未对齐") }
        let original = try AVAssetReader(asset: source), candidate = try AVAssetReader(asset: result)
        func feed(_ reader: AVAssetReader, _ track: AVAssetTrack) throws -> AVAssetReaderTrackOutput {
            let lane = AVAssetReaderTrackOutput(track: track, outputSettings: nil)
            lane.alwaysCopiesSampleData = false
            guard reader.canAdd(lane) else { throw mediaError("无法校验成品轨道") }
            reader.add(lane)
            guard reader.startReading() else { throw reader.error ?? mediaError("无法启动轨道校验") }
            return lane
        }
        let a = try feed(original, before), b = try feed(candidate, after)
        defer { original.cancelReading(); candidate.cancelReading() }
        func next(_ feed: AVAssetReaderTrackOutput) -> CMSampleBuffer? {
            while let sample = feed.copyNextSampleBuffer() {
                if sample.numSamples > 0 { return sample }
            }
            return nil
        }
        var ordinal = 0
        while true {
            try checkCancellation()
            let x = next(a), y = next(b)
            if x == nil && y == nil { break }
            ordinal += 1
            guard let x, let y, x.numSamples == y.numSamples else { throw mediaError("第 " + String(ordinal) + " 个样本数量不符") }
            let expected = x.presentationTimeStamp.seconds/rate
            guard abs(expected - y.presentationTimeStamp.seconds) <= 0.00001 else {
                throw mediaError("样本 " + String(ordinal) + " 时间预期 " + String(expected) + "，实测 " + String(y.presentationTimeStamp.seconds))
            }
            guard let left = x.dataBuffer, let right = y.dataBuffer else {
                throw mediaError("第 " + String(ordinal) + " 个有效媒体样本缺少数据")
            }
            if before.mediaType == .text || before.mediaType == .subtitle {
                guard x.duration.isNumeric, y.duration.isNumeric, abs(x.duration.seconds/rate - y.duration.seconds) <= 0.001 else {
                    throw mediaError("字幕或章节样本的结束时间未对齐")
                }
            }
            let n = CMBlockBufferGetDataLength(left)
            guard n == CMBlockBufferGetDataLength(right) else { throw mediaError("复制轨道的数据包长度改变") }
            if n > 0 {
                var l = Data(count: n), r = Data(count: n)
                let c1 = l.withUnsafeMutableBytes { CMBlockBufferCopyDataBytes(left, atOffset: 0, dataLength: n, destination: $0.baseAddress!) }
                let c2 = r.withUnsafeMutableBytes { CMBlockBufferCopyDataBytes(right, atOffset: 0, dataLength: n, destination: $0.baseAddress!) }
                guard c1 == noErr, c2 == noErr, l == r else { throw mediaError("复制轨道的数据包内容改变") }
            }
            await Task.yield()
        }
        guard original.status == .completed, candidate.status == .completed else { throw mediaError("轨道校验未读到结尾") }
    }
}
