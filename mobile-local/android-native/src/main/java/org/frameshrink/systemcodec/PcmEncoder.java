package org.frameshrink.systemcodec;

import android.media.MediaCodec;
import android.media.MediaCodecInfo;
import android.media.MediaFormat;
import android.media.MediaMuxer;
import java.io.BufferedInputStream;
import java.io.DataInputStream;
import java.io.File;
import java.io.FileInputStream;
import java.io.IOException;
import java.nio.ByteBuffer;
import java.nio.ByteOrder;
import java.util.function.BooleanSupplier;

/** Only used when the user has requested audio re-encoding. The copy path
 * never decodes PCM, including out-of-range float values and NaNs. */
final class PcmEncoder {
    static long encode(File raw, File output, int rate, int channels, int bitrate,
                       boolean cpu, BooleanSupplier cancelled) throws IOException {
        if(raw.length()==0 || raw.length()%(channels*4)!=0)
            throw new IOException("PCM 数据长度与声道数不符。");
        MediaFormat format=MediaFormat.createAudioFormat("audio/mp4a-latm",rate,channels);
        format.setInteger(MediaFormat.KEY_AAC_PROFILE,MediaCodecInfo.CodecProfileLevel.AACObjectLC);
        format.setInteger(MediaFormat.KEY_BIT_RATE,bitrate);
        MediaCodec codec=MediaCodec.createByCodecName(DeviceCodecs.aacEncoder(rate,channels,cpu));
        try {
            codec.configure(format,null,null,MediaCodec.CONFIGURE_FLAG_ENCODE);
            codec.start();
            MediaMuxer mux=new MediaMuxer(output.getPath(),MediaMuxer.OutputFormat.MUXER_OUTPUT_MPEG_4);
            try (DataInputStream input=new DataInputStream(new BufferedInputStream(new FileInputStream(raw)))) {
                byte[] samples=new byte[4096*channels];
                ByteBuffer pcm=ByteBuffer.wrap(samples).order(ByteOrder.LITTLE_ENDIAN);
                MediaCodec.BufferInfo info=new MediaCodec.BufferInfo();
                int track=-1, stalls=0;
                long frames=0, remaining=raw.length(), bytes=0, packets=0;
                long total=remaining/(4L*channels);
                // Some Android 10 AAC encoders drop a partial final block and do
                // not flush priming delay on EOS. Flush with silence, keeping
                // only the AUs needed for the source plus the signalled delay.
                long padded=(total+1023)/1024*1024+8192;
                int delay=1024;
                boolean ended=false;
                while(true) {
                    if(cancelled.getAsBoolean())throw new IOException("已取消。");
                    if(++stalls>1000)throw new IOException("AAC 编码器未响应。");
                    int index=ended?-1:codec.dequeueInputBuffer(10000);
                    if(index>=0) {
                        ByteBuffer buf=codec.getInputBuffer(index);
                        if(buf==null)throw new IOException("无法写入编码器。");
                        buf.clear();buf.order(ByteOrder.nativeOrder());
                        int count=(int)Math.min(Math.min(samples.length,(padded-frames)*channels*4),buf.capacity()/(2*channels)*4*channels);
                        ended=frames==padded;
                        if(!ended && count==0)throw new IOException("AAC 编码器缓冲区过小。");
                        int available=(int)Math.min(count,remaining);
                        input.readFully(samples,0,available);
                        java.util.Arrays.fill(samples,available,count,(byte)0);
                        pcm.rewind();
                        for(int p=0;p<count;p+=4) {
                            float v=pcm.getFloat();
                            if(!Float.isFinite(v))throw new IOException("无法转码损坏的浮点音频。");
                            buf.putShort((short)Math.max(-32768,Math.min(32767,Math.round(v*32768f))));
                        }
                        codec.queueInputBuffer(index,0,count/2,frames*1000000L/rate,ended?MediaCodec.BUFFER_FLAG_END_OF_STREAM:0);
                        frames+=count/(channels*4);
                        remaining-=available;
                        stalls=0;
                    }
                    index=codec.dequeueOutputBuffer(info,ended||index<0?10000:0);
                    if(index==MediaCodec.INFO_OUTPUT_FORMAT_CHANGED) {
                        MediaFormat actual=codec.getOutputFormat();
                        if(track!=-1||actual.getInteger(MediaFormat.KEY_SAMPLE_RATE)!=rate||
                                actual.getInteger(MediaFormat.KEY_CHANNEL_COUNT)!=channels)
                            throw new IOException("AAC 编码器改变了采样率或声道数。");
                        delay=actual.getInteger(MediaFormat.KEY_ENCODER_DELAY,1024);
                        if(delay<0||delay>8192)throw new IOException("无法核实 AAC 编码器的延迟。");
                        track=mux.addTrack(actual);mux.start();
                    } else if(index>=0) {
                        boolean done=(info.flags&MediaCodec.BUFFER_FLAG_END_OF_STREAM)!=0;
                        if(info.size>0&&(info.flags&MediaCodec.BUFFER_FLAG_CODEC_CONFIG)==0&&packets*1024<total+delay) {
                            ByteBuffer data=codec.getOutputBuffer(index);
                            if(track<0||data==null)throw new IOException("未收到有效的 AAC 配置。");
                            info.presentationTimeUs=packets++*1024L*1000000L/rate;
                            mux.writeSampleData(track,data,info);
                            bytes+=info.size;
                        }
                        codec.releaseOutputBuffer(index,false);
                        stalls=0;
                        if(done)break;
                    }
                }
                if(!ended||bytes==0||remaining!=0||packets*1024<total+delay)
                    throw new IOException("音频转码未完整结束（输入 "+total+"，编码 "+packets+" 包，延迟 "+delay+"）。");
                mux.stop();
                File skip=new File(output.getParentFile(),output.getName().replace(".m4a",".skip"));
                java.nio.file.Files.write(skip.toPath(),Integer.toString(delay).getBytes(java.nio.charset.StandardCharsets.US_ASCII));
                return bytes;
            } finally {mux.release();}
        } finally {codec.release();}
    }
}
