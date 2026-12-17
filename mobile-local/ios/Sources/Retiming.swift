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

    func retime(_ source: URL, to output: URL, rate: Double, changePitch: Bool, cpu: Bool = false) async throws {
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
        var audioTracks: [Int32:URL] = [:]
        for (index, track) in tracks.enumerated() {
            try checkCancellation()
            if track.mediaType == .audio {
                let formats = try await track.load(.formatDescriptions)
                guard formats.count == 1, CMFormatDescriptionGetMediaSubType(formats[0]) == kAudioFormatMPEG4AAC else {
                    throw mediaError("变速时音频需要重新渲染。本机当前支持 AAC 输入")
                }
                status = "正在调整音轨 " + String(index + 1)
                let range = try await track.load(.timeRange)
                guard let sourceFormat = CMAudioFormatDescriptionGetStreamBasicDescription(formats[0])?.pointee,
                      (1...2).contains(sourceFormat.mChannelsPerFrame) else { throw mediaError("本机 AAC 变速支持单声道或立体声") }
                let audioURL = output.deletingLastPathComponent().appendingPathComponent("audio-" + String(index) + ".m4a")
                #if targetEnvironment(simulator)
                let explicit = cpu
                #else
                let explicit = true
                #endif
                if explicit {
                    let id = track.trackID
                    let task = Task.detached {
                        try await SelectedAudioRetime.render(source: source, id: id, output: audioURL,
                            sourceFormat: sourceFormat, duration: range.duration, speed: rate,
                            changePitch: changePitch, cpu: cpu)
                    }
                    cancelTimeline = { task.cancel() }
                    defer { cancelTimeline = nil }
                    try await withTaskCancellationHandler(operation: { try await task.value },
                                                           onCancel: { task.cancel() })
                } else {
                    let audio = AVMutableComposition()
                    guard let lane = audio.addMutableTrack(withMediaType: .audio, preferredTrackID: kCMPersistentTrackID_Invalid) else { throw mediaError("无法创建音轨") }
                    try lane.insertTimeRange(range, of: track, at: .zero)
                    lane.scaleTimeRange(CMTimeRange(start: .zero, duration: range.duration),
                                        toDuration: try scaledTime(range.duration, rate: rate))
                    try await renderAudio(audio, lane: lane, sourceFormat: sourceFormat,
                                          changePitch: changePitch, to: audioURL)
                }
                let rendered = AVURLAsset(url: audioURL, options: [AVURLAssetPreferPreciseDurationAndTimingKey: true])
                guard let first = try await rendered.loadTracks(withMediaType: .audio).first else { throw mediaError("变速音轨为空") }
                let renderedRange = try await first.load(.timeRange)
                guard abs(renderedRange.duration.seconds-range.duration.seconds/rate) < 0.10 else {
                    throw mediaError("系统导出的音轨时长与所需倍速不符（\(renderedRange.duration.seconds) / \(range.duration.seconds/rate) 秒，\(rate)×，\(explicit ? "指定" : "系统")）")
                }
                let actual = try await first.load(.formatDescriptions)
                guard let desc = actual.first,
                      let before = CMAudioFormatDescriptionGetStreamBasicDescription(formats[0])?.pointee,
                      let after = CMAudioFormatDescriptionGetStreamBasicDescription(desc)?.pointee,
                      before.mSampleRate == after.mSampleRate, before.mChannelsPerFrame == after.mChannelsPerFrame else {
                    throw mediaError("系统改变了 AAC 采样率或声道数，已停止交付")
                }
                audioTracks[track.trackID] = audioURL
            }
        }
        let duration = try await asset.load(.duration)
        let target = try scaledTime(duration, rate: rate)
        status = "正在保留原视频码流、调整字幕和章节时钟"
        let renderMap = audioTracks
        let rewrite = Task.detached { try MovieTimeline.rewrite(source, output: output, rate: rate, audio: renderMap) }
        cancelTimeline = { rewrite.cancel() }
        defer { cancelTimeline = nil }
        try await rewrite.value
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

    private func renderAudio(_ composition: AVComposition, lane: AVAssetTrack,
                             sourceFormat: AudioStreamBasicDescription, changePitch: Bool, to url: URL) async throws {
        let channels = Int(sourceFormat.mChannelsPerFrame), sampleRate = sourceFormat.mSampleRate
        let reader = try AVAssetReader(asset: composition)
        let mix = AVAssetReaderAudioMixOutput(audioTracks: [lane], audioSettings: [
            AVFormatIDKey: kAudioFormatLinearPCM, AVSampleRateKey: sampleRate,
            AVNumberOfChannelsKey: channels, AVLinearPCMBitDepthKey: 16,
            AVLinearPCMIsFloatKey: false, AVLinearPCMIsBigEndianKey: false, AVLinearPCMIsNonInterleaved: false
        ])
        mix.audioTimePitchAlgorithm = changePitch ? .varispeed : .spectral
        guard reader.canAdd(mix) else { throw mediaError("无法按原始采样率与声道渲染音轨") }
        reader.add(mix)
        let writer = try AVAssetWriter(outputURL:url,fileType:.m4a)
        let settings: [String: Any] = [AVFormatIDKey:kAudioFormatMPEG4AAC, AVSampleRateKey:sampleRate,
                                       AVNumberOfChannelsKey:channels, AVEncoderBitRateKey: min(128_000*channels,Int(sampleRate)*channels*3)]
        guard writer.canApply(outputSettings:settings,forMediaType:.audio) else { throw mediaError("系统不支持原音轨的 AAC 参数") }
        let sound = AVAssetWriterInput(mediaType:.audio,outputSettings:settings)
        guard writer.canAdd(sound) else { throw mediaError("系统无法写入变速音轨") }
        writer.add(sound)
        defer {
            if writer.status == .writing { writer.cancelWriting() }
            if reader.status == .reading { reader.cancelReading() }
        }
        guard reader.startReading(), writer.startWriting() else { throw reader.error ?? writer.error ?? mediaError("无法启动音频处理") }
        writer.startSession(atSourceTime:.zero)
        while true {
            try checkCancellation()
            guard writer.status == .writing else { throw writer.error ?? mediaError("音轨写入中断") }
            if !sound.isReadyForMoreMediaData { try await Task.sleep(nanoseconds:2_000_000); continue }
            guard let sample = mix.copyNextSampleBuffer() else { break }
            if sample.numSamples > 0 && !sound.append(sample) { throw writer.error ?? mediaError("AAC 编码失败") }
            await Task.yield()
        }
        guard reader.status == .completed else { throw reader.error ?? mediaError("音频数据读取中断") }
        sound.markAsFinished()
        await writer.finishWriting()
        guard writer.status == .completed else { throw writer.error ?? mediaError("AAC 音轨未完整导出") }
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
                if before.mediaType == .text || before.mediaType == .subtitle {
                    guard l.count >= 2 else { throw mediaError("字幕样本不完整") }
                    let end = 2 + Int(l[0])*256 + Int(l[1])
                    guard end == l.count || (end+12 == l.count && l[end..<(end+8)].elementsEqual([0,0,0,12,0x65,0x6e,0x63,0x64])) else {
                        throw mediaError("字幕包含无法安全变速的内置时码或样式")
                    }
                }
            }
            await Task.yield()
        }
        guard original.status == .completed, candidate.status == .completed else { throw mediaError("轨道校验未读到结尾") }
    }
}
