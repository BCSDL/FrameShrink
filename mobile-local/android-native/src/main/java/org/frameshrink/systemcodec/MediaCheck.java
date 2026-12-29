package org.frameshrink.systemcodec;

import android.content.Context;
import android.net.Uri;
import android.media.MediaExtractor;
import android.media.MediaFormat;
import java.io.File;
import java.io.IOException;
import java.nio.ByteBuffer;
import java.security.MessageDigest;
import java.security.NoSuchAlgorithmException;
import java.util.Arrays;
import java.util.function.BooleanSupplier;

/** Check compressed packets for late HDR events and hash copied AAC payloads. */
final class MediaCheck {
    long durationUs, audioBytes, videoCount, audioCount, firstAudioUs;
    int width, height, rotation, sampleRate, channels;
    boolean audio, hdr, tenBit;
    String videoMime;
    int transfer, color, range;
    byte[] audioHash, timingHash, staticHDR, staticSei;
    private static boolean main10(MediaFormat fmt) throws IOException {
        if(fmt.containsKey(MediaFormat.KEY_PROFILE))
            return DeviceCodecs.main10(fmt.getInteger(MediaFormat.KEY_PROFILE));
        ByteBuffer b=fmt.getByteBuffer("csd-0");
        if(b!=null) {
            for(int p=b.position();p+6<b.limit();p++) {
                // Annex B start code, HEVC SPS NAL header, SPS VPS id,
                // sub-layer fields and profile_tier_level.general_profile_idc.
                if(b.get(p)==0&&b.get(p+1)==0&&b.get(p+2)==1&&((b.get(p+3)&126)>>1)==33) {
                    int profile=b.get(p+6)&31;
                    if(profile==1||profile==2)return profile==2;
                }
            }
        }
        throw new IOException("无法核实 HEVC 位深。");
    }

    static MediaCheck inspect(Context context, Uri uri, BooleanSupplier stopped) throws IOException {
        MediaExtractor ex = new MediaExtractor();
        try { ex.setDataSource(context, uri, null); return inspect(ex, stopped); }
        finally { ex.release(); }
    }
    static MediaCheck inspect(File file, BooleanSupplier stopped) throws IOException {
        MediaExtractor ex = new MediaExtractor();
        try { ex.setDataSource(file.getAbsolutePath()); return inspect(ex, stopped); }
        finally { ex.release(); }
    }
    static void requireEditableAac(File file, boolean cpu) throws IOException {
        MediaExtractor ex = new MediaExtractor();
        try {
            ex.setDataSource(file.getAbsolutePath());
            for(int i=0;i<ex.getTrackCount();i++) {
                MediaFormat f=ex.getTrackFormat(i);
                if(DeviceCodecs.AAC.equals(f.getString(MediaFormat.KEY_MIME))) {
                    DeviceCodecs.requireAac(f.getInteger(MediaFormat.KEY_SAMPLE_RATE),f.getInteger(MediaFormat.KEY_CHANNEL_COUNT),cpu);
                    return;
                }
            }
            throw new IOException("变速需要可读的 AAC 音轨。");
        } finally {ex.release();}
    }
    private static MediaCheck inspect(MediaExtractor ex, BooleanSupplier stopped) throws IOException {
        MediaCheck info = new MediaCheck();
        int video = -1, audio = -1;
        for (int i = 0; i < ex.getTrackCount(); i++) {
            MediaFormat fmt = ex.getTrackFormat(i);
            String mime = fmt.getString(MediaFormat.KEY_MIME);
            if (("video/avc".equals(mime)||"video/hevc".equals(mime)) && video == -1) {
                video = i;
                info.videoMime=mime;
                info.tenBit="video/hevc".equals(mime)&&main10(fmt);
                info.durationUs = fmt.getLong(MediaFormat.KEY_DURATION);
                info.width = fmt.getInteger(MediaFormat.KEY_WIDTH);
                info.height = fmt.getInteger(MediaFormat.KEY_HEIGHT);
                info.rotation = fmt.getInteger(MediaFormat.KEY_ROTATION, 0);
                info.transfer = fmt.getInteger(MediaFormat.KEY_COLOR_TRANSFER, 0);
                info.color = fmt.getInteger(MediaFormat.KEY_COLOR_STANDARD, 0);
                info.range = fmt.getInteger(MediaFormat.KEY_COLOR_RANGE, 0);
                if(fmt.containsKey(MediaFormat.KEY_HDR10_PLUS_INFO))throw new IOException("暂不支持 HDR10+ 动态元数据。");
                ByteBuffer hdr=fmt.getByteBuffer(MediaFormat.KEY_HDR_STATIC_INFO);
                if(hdr!=null){info.staticHDR=new byte[hdr.remaining()];hdr.get(info.staticHDR);}
                info.hdr = info.transfer == MediaFormat.COLOR_TRANSFER_ST2084 ||
                        info.transfer == MediaFormat.COLOR_TRANSFER_HLG || info.staticHDR!=null;
            } else if ("audio/mp4a-latm".equals(mime) && audio == -1) {
                audio = i;
                info.audio = true;
                info.channels = fmt.getInteger(MediaFormat.KEY_CHANNEL_COUNT);
                info.sampleRate = fmt.getInteger(MediaFormat.KEY_SAMPLE_RATE);
            } else throw new IOException("MP4 压缩支持一条 H.264 或 HEVC 视频和至多一条 AAC 音轨。");
            ex.selectTrack(i);
        }
        if (video < 0 || info.durationUs <= 0) throw new IOException("缺少有效的视频轨或时长。");
        MessageDigest hash, timing;
        try { hash = MessageDigest.getInstance("SHA-256"); timing = MessageDigest.getInstance("SHA-256"); }
        catch (NoSuchAlgorithmException e) { throw new AssertionError(e); }
        ByteBuffer buf = ByteBuffer.allocateDirect(8192);
        ByteBuffer timestamp = ByteBuffer.allocate(8);
        HdrGuard guard=new HdrGuard("video/hevc".equals(info.videoMime));
        ByteBuffer packet=ByteBuffer.allocate(65536);
        while (ex.getSampleTrackIndex() >= 0) {
            if (stopped.getAsBoolean()) throw new IOException("已取消。");
            if ((ex.getSampleFlags() & MediaExtractor.SAMPLE_FLAG_ENCRYPTED) != 0)
                throw new IOException("不支持加密媒体轨道。");
            if (ex.getSampleTrackIndex() == audio) {
                long size = ex.getSampleSize();
                if (size <= 0 || size > 4 * 1024 * 1024) throw new IOException("AAC 包大小异常。");
                if (buf.capacity() < size) buf = ByteBuffer.allocateDirect((int)size);
                buf.clear();
                if (ex.readSampleData(buf, 0) != size) throw new IOException("无法完整读取音频包。");
                buf.position(0); buf.limit((int)size);
                if (info.audioCount == 0) info.firstAudioUs = ex.getSampleTime();
                timestamp.clear(); timestamp.putLong((ex.getSampleTime() - info.firstAudioUs + 500) / 1000);
                timing.update(timestamp.array());
                timestamp.clear(); timestamp.putLong(size); hash.update(timestamp.array());
                hash.update(buf); info.audioCount++; info.audioBytes += size;
            } else {
                long size=ex.getSampleSize();
                if(size<=0||size>32*1024*1024)throw new IOException("视频包大小异常。");
                if(packet.capacity()<size)packet=ByteBuffer.allocate(Math.max((int)size,packet.capacity()*2));
                packet.clear();
                if(ex.readSampleData(packet,0)!=size)throw new IOException("无法核对视频包。");
                guard.annexB(packet.array(),(int)size);
                info.videoCount++;
            }
            if (!ex.advance()) break;
        }
        if (info.videoCount == 0 || (info.audio && info.audioCount == 0)) throw new IOException("轨道中没有有效的媒体包。");
        info.audioHash = hash.digest(); info.timingHash = timing.digest();
        info.staticSei=guard.staticMetadata();
        return info;
    }
    void verify(MediaCheck other,boolean reencodeAudio,boolean mkvBridge) throws IOException {
        // The MKV bridge reinserts the original static SEI at remux time.
        if(!mkvBridge && staticSei!=null && !Arrays.equals(staticSei,other.staticSei))
            throw new IOException("视频包中的 HDR 静态元数据改变。");
        if(!videoMime.equals(other.videoMime)||tenBit!=other.tenBit||hdr!=other.hdr)
            throw new IOException("输出视频编码、位深或 HDR 状态改变。");
        if((hdr||tenBit)&&(transfer!=other.transfer||color!=other.color||range!=other.range||
                !Arrays.equals(staticHDR,other.staticHDR)))
            throw new IOException("输出 HDR 或色彩元数据改变。");
        boolean exact = width == other.width && height == other.height && rotation == other.rotation;
        boolean rotated = width == other.height && height == other.width && (rotation - other.rotation + 360) % 180 == 90;
        if (!exact && !rotated) throw new IOException("输出尺寸或旋转方向改变。");
        if (videoCount != other.videoCount)
            throw new IOException("视频帧数改变：" + videoCount + " → " + other.videoCount + "。");
        if (Math.abs(durationUs - other.durationUs) > 50000)
            throw new IOException("视频时长改变：" + durationUs + " → " + other.durationUs + " 微秒。");
        if (audio != other.audio || (!reencodeAudio&&audioCount != other.audioCount) || channels != other.channels || sampleRate != other.sampleRate)
            throw new IOException("音轨规格或音频包数改变：" + audioCount + " → " + other.audioCount + " 个包。");
        if(reencodeAudio) {
            if(Math.abs(firstAudioUs-other.firstAudioUs)>50000 || Math.abs(audioCount-other.audioCount)>3)
                throw new IOException("AAC 转码后时长或起始位置改变。");
            return;
        }
        if (!Arrays.equals(audioHash, other.audioHash)) throw new IOException("原音轨包大小或内容改变。");
        if (Math.abs(firstAudioUs - other.firstAudioUs) > 25000 || !Arrays.equals(timingHash, other.timingHash))
            throw new IOException("音频包时间戳改变。");
    }
}
