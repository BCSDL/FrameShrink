import AVFoundation
import VideoToolbox
import AudioToolbox

enum CodecSupport {
    static func audio(_ id: AudioFormatID, encoding: Bool) -> Set<UInt32> {
        var key = id
        var size: UInt32 = 0
        let property = encoding ? kAudioFormatProperty_Encoders : kAudioFormatProperty_Decoders
        let bytes = UInt32(MemoryLayout<AudioFormatID>.size)
        let step = MemoryLayout<AudioClassDescription>.stride
        guard AudioFormatGetPropertyInfo(property, bytes, &key, &size) == noErr,
              size > 0, size < 65536, Int(size) % step == 0 else { return [] }
        var values = Array(repeating: AudioClassDescription(mType: 0, mSubType: 0, mManufacturer: 0),
                           count: Int(size) / step)
        let status = values.withUnsafeMutableBytes {
            AudioFormatGetProperty(property, bytes, &key, &size, $0.baseAddress!)
        }
        guard status == noErr else { return [] }
        return Set(values.filter { $0.mSubType == id }.map(\.mManufacturer))
    }

    static func softwareOnly(_ codec: AudioFormatID, encoding: Bool) -> Bool {
        if codec == kAudioFormatLinearPCM { return true }
        return audio(codec, encoding: encoding) == [kAppleSoftwareAudioCodecManufacturer]
    }

    static var softwareAACOnly: Bool {
        softwareOnly(kAudioFormatMPEG4AAC, encoding: false) && softwareOnly(kAudioFormatMPEG4AAC, encoding: true)
    }

    private static func describe(_ id: AudioFormatID, _ encode: Bool) -> String {
        let ids = audio(id, encoding: encode)
        var names = [String]()
        if ids.contains(kAppleHardwareAudioCodecManufacturer) { names.append("硬件") }
        if ids.contains(kAppleSoftwareAudioCodecManufacturer) { names.append("CPU") }
        return names.isEmpty ? (ids.isEmpty ? "未检出" : "系统") : names.joined(separator: "/")
    }

    static var cpuHint: String {
        if NativeEngine.available {
            return "MP4、M4V、MOV、MKV 支持 H.264 8 位和 HEVC 8/10 位（逐行 4:2:0），使用内置 FFmpeg 解码，libx264 或 libx265 编码。原样复制音轨无需解码。"
        }
        return "仅使用系统软件编解码器。缺少对应组件时停止，原样复制音轨无需解码。"
    }

    static func encoderStatus(prepared: Bool, hardware: Bool?) -> String {
        guard prepared else { return "不可用或正忙" }
        guard let hardware else { return "无法确认" }
        return hardware ? "支持" : "未使用硬件"
    }

    @available(iOS 17.4, *)
    private static func encoderProbe(_ codec: CMVideoCodecType, main10: Bool = false) -> String {
        var session: VTCompressionSession?
        let spec = [kVTVideoEncoderSpecification_RequireHardwareAcceleratedVideoEncoder as String: true]
        let pixels = [kCVPixelBufferPixelFormatTypeKey as String: kCVPixelFormatType_420YpCbCr10BiPlanarVideoRange]
        let attributes: CFDictionary? = main10 ? (pixels as CFDictionary) : nil
        let result = VTCompressionSessionCreate(allocator: nil, width: 1920, height: 1080, codecType: codec,
            encoderSpecification: spec as CFDictionary, imageBufferAttributes: attributes,
            compressedDataAllocator: nil, outputCallback: nil, refcon: nil, compressionSessionOut: &session)
        defer { if let session { VTCompressionSessionInvalidate(session) } }
        guard result == noErr, let encoder = session else {
            return encoderStatus(prepared: false, hardware: nil)
        }
        if main10 && VTSessionSetProperty(encoder, key: kVTCompressionPropertyKey_ProfileLevel,
                                         value: kVTProfileLevel_HEVC_Main10_AutoLevel) != noErr {
            return encoderStatus(prepared: false, hardware: nil)
        }
        guard VTCompressionSessionPrepareToEncodeFrames(encoder) == noErr else {
            return encoderStatus(prepared: false, hardware: nil)
        }
        var property: CFTypeRef?
        let status = withUnsafeMutablePointer(to: &property) {
            VTSessionCopyProperty(encoder, key: kVTCompressionPropertyKey_UsingHardwareAcceleratedVideoEncoder,
                                  allocator: nil, valueOut: UnsafeMutableRawPointer($0))
        }
        return encoderStatus(prepared: true, hardware: status == noErr ? (property as? NSNumber)?.boolValue : nil)
    }

    static func summary() -> String {
        var lines = ["视频 · 硬解 / 硬编（1080p 探测）"]
        for (name, code) in [("H.264", kCMVideoCodecType_H264), ("HEVC", kCMVideoCodecType_HEVC),
                             ("AV1", kCMVideoCodecType_AV1)] {
            var enc = "无法确认"
            if #available(iOS 17.4, *) { enc = encoderProbe(code) }
            lines.append(name + "  " + (VTIsHardwareDecodeSupported(code) ? "支持" : "不支持") + " / " + enc)
        }
        if #available(iOS 17.4, *) {
            lines.append("HEVC Main 10 硬编初始化 · " + encoderProbe(kCMVideoCodecType_HEVC, main10: true))
        }
        lines.append("\n视频 · 强制 CPU\n" + cpuHint)
        if NativeEngine.available {
            lines.append("\n音频 · 强制 CPU\nFFmpeg 支持 AAC、AC-3、E-AC-3、FLAC、ALAC、MP3、PCM 等解码。可转为 AAC、AC-3 或 E-AC-3。整数音频还可选择 ALAC 或 MP4 内的 FLAC，取决于系统容器支持。仅转换符合声道、采样率和连续时间要求的音轨。")
        }
        lines.append("\n音频 · 系统解码 / 编码")
        let formats: [(String, AudioFormatID)] = [("AAC", kAudioFormatMPEG4AAC), ("ALAC", kAudioFormatAppleLossless),
            ("FLAC", kAudioFormatFLAC), ("MP3", kAudioFormatMPEGLayer3), ("Opus", kAudioFormatOpus),
            ("AC-3", kAudioFormatAC3), ("E-AC-3", kAudioFormatEnhancedAC3)]
        for (name, id) in formats {
            lines.append(name + "  " + describe(id, false) + " → " + describe(id, true))
        }
        lines.append("PCM · 未压缩\n系统能力独立于本应用的格式支持。实际运行还会按源片尺寸、位深和配置检查。")
        return lines.joined(separator: "\n")
    }
}
