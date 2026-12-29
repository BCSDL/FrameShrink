import AVFoundation
import VideoToolbox

/// Explicit VideoToolbox selection. Raw compressed frames arrive in decode
/// order, so establish presentation order with a bounded *compressed* lookahead.
final class FrameDecoder {
    /// Compressed track output may emit empty edit markers and may group
    /// several samples in a buffer. Feed exactly one coded sample per decode.
    final class Packets {
        private var group: CMSampleBuffer?
        private var index = 0

        func next(_ lane: AVAssetReaderTrackOutput) throws -> CMSampleBuffer? {
            while group == nil {
                try Task.checkCancellation()
                guard let packet = lane.copyNextSampleBuffer() else { return nil }
                if packet.numSamples == 0 && CMSampleBufferGetTotalSampleSize(packet) == 0 { continue }
                guard packet.numSamples > 0 else { throw ExportError.message("压缩视频包含无效的样本组") }
                group = packet
                index = 0
            }
            guard let packet = group else { return nil }
            let frame: CMSampleBuffer
            if packet.numSamples == 1 {
                frame = packet
            } else {
                var item: CMSampleBuffer?
                let status = CMSampleBufferCopySampleBufferForRange(allocator: nil, sampleBuffer: packet,
                    sampleRange: CFRange(location: index, length: 1), sampleBufferOut: &item)
                guard status == noErr, let item else {
                    throw ExportError.message("无法分离压缩视频帧（\(index + 1)/\(packet.numSamples)，\(status)）")
                }
                frame = item
            }
            index += 1
            if index == packet.numSamples { group = nil }
            guard frame.numSamples == 1, CMSampleBufferGetOutputPresentationTimeStamp(frame).isNumeric,
                  CMSampleBufferGetTotalSampleSize(frame) > 0 else {
                throw ExportError.message("压缩视频缺少有效样本或播放时间（\(index)/\(packet.numSamples)）")
            }
            return frame
        }
    }

    private let packets = Packets()
    private var lengthWidth: Int = 0
    private(set) var hdr = StaticHDR()

    // Only read HEVC NAL headers and SEI payloads, never copy a large slice.
    private func readHDR(_ sample: CMSampleBuffer) throws {
        guard let block = sample.dataBuffer else { throw ExportError.message("缺少 HEVC 数据") }
        let size = CMBlockBufferGetDataLength(block)
        func bytes(_ offset: Int, _ count: Int) throws -> Data {
            guard count > 0, count <= 4_194_304, offset <= size-count else {
                throw ExportError.message("HEVC 元数据长度无效")
            }
            var data = Data(count:count)
            let code = data.withUnsafeMutableBytes {
                CMBlockBufferCopyDataBytes(block,atOffset:offset,dataLength:count,destination:$0.baseAddress!)
            }
            guard code == noErr else { throw ExportError.message("无法读取 HEVC 元数据") }
            return data
        }
        var pos = 0
        while pos < size {
            let header = try bytes(pos,lengthWidth+2)
            let count = header.prefix(lengthWidth).reduce(0) { ($0 << 8) + Int($1) }
            pos += lengthWidth
            guard count >= 2, count <= size-pos else { throw ExportError.message("HEVC 视频帧损坏") }
            switch (header[lengthWidth] >> 1) & 63 {
            case 62,63: throw ExportError.message("无法原样保留杜比视界增强数据，请使用原码流")
            case 39,40: try hdr.readSEI(bytes(pos+2,count-2))
            default: break
            }
            pos += count
        }
    }

    struct Frame {
        let pixel: CVPixelBuffer
        let time: CMTime
        let duration: CMTime
    }
    private final class Output: @unchecked Sendable {
        var frame: Frame?
        var status: OSStatus = noErr
    }
    private var session: VTDecompressionSession?
    private var lookahead = [CMSampleBuffer]()
    private var ready = [Frame]()
    private var finished = false
    private let cpu: Bool
    private var verified = false
    var compressed: Bool { session != nil }

    init(_ description: CMFormatDescription, pixels: OSType, cpu: Bool) throws {
        self.cpu = cpu
        if CMFormatDescriptionGetMediaSubType(description) == kCMVideoCodecType_HEVC,
           let props = CMFormatDescriptionGetExtensions(description) as NSDictionary?,
           let atoms = props[kCMFormatDescriptionExtension_SampleDescriptionExtensionAtoms] as? NSDictionary,
           let hevc = atoms["hvcC"] as? Data, hevc.count >= 23 {
            lengthWidth = Int(hevc[21] & 3)+1
        }
        #if !targetEnvironment(simulator)
        guard #available(iOS 17.0, *) else {
            guard !cpu, VTIsHardwareDecodeSupported(CMFormatDescriptionGetMediaSubType(description))
            else { throw ExportError.message("此系统无法确认该格式硬解或强制使用 CPU") }
            return
        }
        let key = cpu ? kVTVideoDecoderSpecification_EnableHardwareAcceleratedVideoDecoder :
                        kVTVideoDecoderSpecification_RequireHardwareAcceleratedVideoDecoder
        let properties = [key as String: !cpu]
        let attributes = [kCVPixelBufferPixelFormatTypeKey as String: pixels]
        let code = VTDecompressionSessionCreate(allocator: nil, formatDescription: description,
            decoderSpecification: properties as CFDictionary, imageBufferAttributes: attributes as CFDictionary,
            outputCallback: nil, decompressionSessionOut: &session)
        guard code == noErr && session != nil else {
            throw ExportError.message(cpu ? "该格式不支持 CPU 软解（\(code)）" :
                "该格式不支持硬件解码或解码器忙，请尝试强制 CPU 软解软编（\(code)）")
        }
        #endif
    }

    deinit { if let session { VTDecompressionSessionInvalidate(session) } }

    func next(_ lane: AVAssetReaderTrackOutput) throws -> Frame? {
        guard let session else {
            guard let sample = lane.copyNextSampleBuffer() else { return nil }
            guard let pixel = sample.imageBuffer else { throw ExportError.message("解码器未返回图像") }
            return Frame(pixel: pixel, time: sample.presentationTimeStamp, duration: sample.duration)
        }
        while true {
            while !finished && lookahead.count < 17 {
                guard let packet = try packets.next(lane) else { finished = true; break }
                if lengthWidth > 0 { try readHDR(packet) }
                lookahead.append(packet)
            }
            // The VT callback uses the output PTS, including edit-list offsets.
            // Mixing media PTS with output PTS can release a B-frame too early.
            if let first = ready.first, lookahead.allSatisfy({ CMSampleBufferGetOutputPresentationTimeStamp($0) > first.time }) {
                return ready.removeFirst()
            }
            if lookahead.isEmpty { return nil }
            guard ready.count < 17 else { throw ExportError.message("超出视频重排上限") }
            let sample = lookahead.removeFirst()
            let result = Output()
            // Empty flags request synchronous output with no temporal buffering.
            let status = VTDecompressionSessionDecodeFrame(session, sampleBuffer: sample, flags: [], infoFlagsOut: nil) {
                code, flags, pixel, time, duration in
                result.status = code
                if let pixel, !flags.contains(.frameDropped) {
                    result.frame = Frame(pixel: pixel, time: time, duration: duration)
                }
            }
            let expected = CMSampleBufferGetOutputPresentationTimeStamp(sample)
            guard status == noErr, result.status == noErr, let frame = result.frame else {
                let detail = "（\(status)/\(result.status)，\(expected.seconds) 秒）"
                throw ExportError.message(cpu ? "CPU 软解失败或丢帧" + detail :
                    "硬件解码失败或丢帧" + detail + "，请尝试强制 CPU 软解软编")
            }
            guard frame.time == expected else {
                throw ExportError.message("解码器返回的播放时间不匹配（\(frame.time.seconds) / \(expected.seconds) 秒）")
            }
            if #available(iOS 17.0, *), !verified {
                var value: CFTypeRef?
                let code = withUnsafeMutablePointer(to: &value) {
                    VTSessionCopyProperty(session, key: kVTDecompressionPropertyKey_UsingHardwareAcceleratedVideoDecoder,
                                          allocator: nil, valueOut: UnsafeMutableRawPointer($0))
                }
                guard code == noErr, let flag = value as? NSNumber, flag.boolValue != cpu else {
                    throw ExportError.message(cpu ? "无法验证 CPU 软解" : "该格式不支持已验证的硬解，请尝试 CPU")
                }
                verified = true
            }
            ready.insert(frame, at: ready.firstIndex(where: { $0.time > frame.time }) ?? ready.count)
        }
    }
}
