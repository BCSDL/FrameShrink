import AVFoundation
import VideoToolbox

/// Explicit VideoToolbox selection. Raw compressed frames arrive in decode
/// order, so establish presentation order with a bounded *compressed* lookahead.
final class FrameDecoder {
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
                guard let packet = lane.copyNextSampleBuffer() else { finished = true; break }
                guard packet.numSamples == 1, packet.presentationTimeStamp.isNumeric else {
                    throw ExportError.message("无法确定视频帧的播放时刻")
                }
                lookahead.append(packet)
            }
            if let first = ready.first, lookahead.allSatisfy({ $0.presentationTimeStamp > first.time }) {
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
            guard status == noErr, result.status == noErr, let frame = result.frame,
                  frame.time == sample.presentationTimeStamp else {
                throw ExportError.message(cpu ? "CPU 软解失败或丢帧，已停止" :
                    "硬件解码失败或丢帧，请尝试强制 CPU 软解软编")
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
