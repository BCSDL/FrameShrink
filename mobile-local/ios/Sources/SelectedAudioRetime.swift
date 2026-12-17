import AVFoundation

/// Explicitly select the AAC components. AVFoundation's time-pitch stage
/// receives and produces linear PCM only, so it cannot pick a different AAC codec.
enum SelectedAudioRetime {
    private static func decode(_ isolated: URL, to output: URL, rate: Int, channels: Int,
                               hardware: Bool) throws {
        guard let pcm = AVAudioFormat(commonFormat: .pcmFormatFloat32, sampleRate: Double(rate),
                                      channels: AVAudioChannelCount(channels), interleaved: true) else {
            throw ExportError.message("无法准备变速所需的浮点 PCM")
        }
        let file = try AVAudioFile(forWriting: output, settings: pcm.settings,
                                   commonFormat: .pcmFormatFloat32, interleaved: true)
        try AudioStrategy.decodeAudio(isolated, rate: rate, channels: channels, hardware: hardware) { bytes in
            try Task.checkCancellation()
            let frames = bytes.count / (channels * 4)
            guard frames > 0, frames * channels * 4 == bytes.count,
                  let buffer = AVAudioPCMBuffer(pcmFormat: pcm, frameCapacity: AVAudioFrameCount(frames)) else {
                throw ExportError.message("变速解码样本未对齐")
            }
            buffer.frameLength = AVAudioFrameCount(frames)
            let storage = buffer.mutableAudioBufferList.pointee.mBuffers
            guard storage.mDataByteSize >= bytes.count, let pointer = storage.mData else {
                throw ExportError.message("PCM 音频缓冲区不足")
            }
            bytes.copyBytes(to: pointer.assumingMemoryBound(to: UInt8.self), count: bytes.count)
            try file.write(from: buffer)
        }
    }

    static func render(source: URL, id: Int32, output: URL, sourceFormat: AudioStreamBasicDescription,
                       duration: CMTime, speed: Double, changePitch: Bool, cpu: Bool) async throws {
        let channels = Int(sourceFormat.mChannelsPerFrame)
        guard let rate = Int(exactly: sourceFormat.mSampleRate), (8000...96000).contains(rate),
              (1...2).contains(channels), duration.isNumeric && duration.seconds > 0 else {
            throw ExportError.message("此 AAC 音轨无法安全变速")
        }
        let dir = output.deletingLastPathComponent()
        let compressed = dir.appendingPathComponent(UUID().uuidString + ".m4a")
        let pcm = dir.appendingPathComponent(UUID().uuidString + ".caf")
        defer {
            try? FileManager.default.removeItem(at: compressed)
            try? FileManager.default.removeItem(at: pcm)
        }
        try MovieTimeline.extractAudio(source, id: id, output: compressed)
        try decode(compressed, to: pcm, rate: rate, channels: channels, hardware: !cpu)
        let asset = AVURLAsset(url: pcm)
        let composition = AVMutableComposition()
        guard let input = try await asset.loadTracks(withMediaType: .audio).first,
              let lane = composition.addMutableTrack(withMediaType: .audio, preferredTrackID: kCMPersistentTrackID_Invalid) else {
            throw ExportError.message("无法读取已解码的变速音轨")
        }
        let time = try await input.load(.timeRange)
        let scale = Int32(rate)
        let count = CMTimeConvertScale(time.duration, timescale: scale, method: .default)
        guard count.isNumeric, count.value > 0 else { throw ExportError.message("无法确定解码后的样本数") }
        let playable = try MovieTimeline.decodedAACWindow(compressed, samples: count.value, rate: rate)
        let range = CMTimeRange(start: CMTimeAdd(time.start, CMTime(value: playable.start, timescale: scale)),
                                duration: CMTime(value: playable.count, timescale: scale))
        guard abs(range.duration.seconds - duration.seconds) <= 0.1 else {
            throw ExportError.message("音频解码后时长不符（\(range.duration.seconds) / \(duration.seconds) 秒）")
        }
        let target = CMTime(seconds: range.duration.seconds / speed, preferredTimescale: scale)
        guard target.isNumeric && target.value > 0 else { throw ExportError.message("无效的变速时长") }
        try lane.insertTimeRange(range, of: input, at: .zero)
        lane.scaleTimeRange(CMTimeRange(start: .zero, duration: range.duration), toDuration: target)
        let reader = try AVAssetReader(asset: composition)
        reader.timeRange = CMTimeRange(start: .zero, duration: target)
        let mix = AVAssetReaderAudioMixOutput(audioTracks: [lane], audioSettings: [
            AVFormatIDKey: kAudioFormatLinearPCM, AVSampleRateKey: rate, AVNumberOfChannelsKey: channels,
            AVLinearPCMBitDepthKey: 32, AVLinearPCMIsFloatKey: true, AVLinearPCMIsBigEndianKey: false,
            AVLinearPCMIsNonInterleaved: false
        ])
        mix.audioTimePitchAlgorithm = changePitch ? .varispeed : .spectral
        guard reader.canAdd(mix) else { throw ExportError.message("系统不支持当前变速参数") }
        reader.add(mix)
        guard reader.startReading() else { throw reader.error ?? ExportError.message("无法开始音频变速") }
        defer { if reader.status == .reading { reader.cancelReading() } }
        var written: Int64 = 0
        try AudioStrategy.encodeAAC(output, rate: rate, channels: channels,
                                    bitrate: min(128000 * channels, rate * channels * 3), hardware: !cpu) {
            guard written < target.value else { return nil }
            while let sample = mix.copyNextSampleBuffer() {
                try Task.checkCancellation()
                guard sample.numSamples > 0 else { continue }
                let block = try AudioStrategy.pcmBlock(sample, rate: rate, channels: channels)
                let used = min(Int64(sample.numSamples), target.value - written)
                written += used
                return block.prefix(Int(used) * 4 * channels)
            }
            guard reader.status == .completed else { throw reader.error ?? ExportError.message("音频变速未完成") }
            throw ExportError.message("音频变速后样本不足（\(written)/\(target.value)，\(speed)×）")
        }
    }
}
