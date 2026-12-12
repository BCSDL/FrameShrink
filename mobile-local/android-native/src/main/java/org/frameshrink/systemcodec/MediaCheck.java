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

/** Inspect every sample header; only copied AAC payloads are read into Java. */
final class MediaCheck {
    long durationUs, audioBytes, videoCount, audioCount, firstAudioUs;
    int width, height, rotation, sampleRate, channels;
    boolean audio;
    byte[] audioHash, timingHash;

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
    private static MediaCheck inspect(MediaExtractor ex, BooleanSupplier stopped) throws IOException {
        MediaCheck info = new MediaCheck();
        int video = -1, audio = -1;
        for (int i = 0; i < ex.getTrackCount(); i++) {
            MediaFormat fmt = ex.getTrackFormat(i);
            String mime = fmt.getString(MediaFormat.KEY_MIME);
            if ("video/avc".equals(mime) && video == -1) {
                video = i;
                info.durationUs = fmt.getLong(MediaFormat.KEY_DURATION);
                info.width = fmt.getInteger(MediaFormat.KEY_WIDTH);
                info.height = fmt.getInteger(MediaFormat.KEY_HEIGHT);
                info.rotation = fmt.getInteger(MediaFormat.KEY_ROTATION, 0);
                int transfer = fmt.getInteger(MediaFormat.KEY_COLOR_TRANSFER, 0);
                if (transfer == MediaFormat.COLOR_TRANSFER_ST2084 || transfer == MediaFormat.COLOR_TRANSFER_HLG ||
                        fmt.containsKey(MediaFormat.KEY_HDR_STATIC_INFO) || fmt.containsKey(MediaFormat.KEY_HDR10_PLUS_INFO))
                    throw new IOException("HDR 素材请使用桌面版。");
            } else if ("audio/mp4a-latm".equals(mime) && audio == -1) {
                audio = i;
                info.audio = true;
                info.channels = fmt.getInteger(MediaFormat.KEY_CHANNEL_COUNT);
                info.sampleRate = fmt.getInteger(MediaFormat.KEY_SAMPLE_RATE);
            } else throw new IOException("系统编码版支持一条 H.264 视频和至多一条 AAC 音轨。");
            ex.selectTrack(i);
        }
        if (video < 0 || info.durationUs <= 0) throw new IOException("缺少有效的视频轨或时长。");
        MessageDigest hash, timing;
        try { hash = MessageDigest.getInstance("SHA-256"); timing = MessageDigest.getInstance("SHA-256"); }
        catch (NoSuchAlgorithmException e) { throw new AssertionError(e); }
        ByteBuffer buf = ByteBuffer.allocateDirect(8192);
        ByteBuffer timestamp = ByteBuffer.allocate(8);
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
            } else info.videoCount++;
            if (!ex.advance()) break;
        }
        if (info.videoCount == 0 || (info.audio && info.audioCount == 0)) throw new IOException("轨道中没有有效的媒体包。");
        info.audioHash = hash.digest(); info.timingHash = timing.digest();
        return info;
    }
    void verify(MediaCheck other) throws IOException {
        boolean exact = width == other.width && height == other.height && rotation == other.rotation;
        boolean rotated = width == other.height && height == other.width && (rotation - other.rotation + 360) % 180 == 90;
        if (!exact && !rotated) throw new IOException("输出尺寸或旋转方向改变。");
        if (videoCount != other.videoCount)
            throw new IOException("视频帧数改变：" + videoCount + " → " + other.videoCount + "。");
        if (Math.abs(durationUs - other.durationUs) > 50000)
            throw new IOException("视频时长改变：" + durationUs + " → " + other.durationUs + " 微秒。");
        if (audio != other.audio || audioCount != other.audioCount || channels != other.channels || sampleRate != other.sampleRate)
            throw new IOException("音轨规格或音频包数改变：" + audioCount + " → " + other.audioCount + " 个包。");
        if (!Arrays.equals(audioHash, other.audioHash)) throw new IOException("原音轨包大小或内容改变。");
        if (Math.abs(firstAudioUs - other.firstAudioUs) > 25000 || !Arrays.equals(timingHash, other.timingHash))
            throw new IOException("音频包时间戳改变。");
    }
}
