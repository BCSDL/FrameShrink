package org.frameshrink.systemcodec;

import android.content.Context;
import android.media.MediaCodecInfo;
import android.media.MediaCodecInfo.CodecCapabilities;
import android.media.MediaCodecInfo.CodecProfileLevel;
import android.media.MediaCodecList;
import android.media.MediaFormat;
import android.media.metrics.LogSessionId;
import android.os.Build;
import android.util.Log;
import androidx.media3.common.Format;
import androidx.media3.common.util.Clock;
import androidx.media3.common.util.MediaFormatUtil;
import androidx.media3.common.util.UnstableApi;
import androidx.media3.exoplayer.mediacodec.MediaCodecSelector;
import androidx.media3.transformer.*;
import com.google.common.collect.ImmutableList;
import java.io.IOException;
import java.util.ArrayList;
import java.util.List;

/** Query regular codecs only. A declared profile is a prerequisite, not a
 * promise that the vendor implementation handles every resolution or bitrate. */
@UnstableApi
final class DeviceCodecs {
    static final String AAC="audio/mp4a-latm";
    private static final String[][] FORMATS={
        {"H.264","video/avc"},{"HEVC","video/hevc"},{"HEVC Main 10","video/hevc","10"},
        {"AV1","video/av01"},{"VP9","video/x-vnd.on2.vp9"},{"VP8","video/x-vnd.on2.vp8"},
        {"杜比视界","video/dolby-vision"},{"AAC",AAC},{"MP3","audio/mpeg"},{"ALAC","audio/alac"},
        {"FLAC","audio/flac"},{"Opus","audio/opus"},{"Vorbis","audio/vorbis"},
        {"AC-3","audio/ac3"},{"E-AC-3","audio/eac3"},{"E-AC-3 JOC","audio/eac3-joc"},
        {"DTS","audio/vnd.dts"},{"DTS-HD","audio/vnd.dts.hd"},{"TrueHD","audio/true-hd"},
        {"AMR-NB","audio/3gpp"},{"AMR-WB","audio/amr-wb"},{"AC-4","audio/ac4"},
        {"MPEG-2","video/mpeg2"},{"MPEG-4 Part 2","video/mp4v-es"},{"H.263","video/3gpp"}
    };
    private static MediaCodecInfo[] devices() {
        return new MediaCodecList(MediaCodecList.REGULAR_CODECS).getCodecInfos();
    }
    static boolean main10(int p) {
        return p==CodecProfileLevel.HEVCProfileMain10 || p==CodecProfileLevel.HEVCProfileMain10HDR10 ||
                p==CodecProfileLevel.HEVCProfileMain10HDR10Plus;
    }
    private static boolean fits(MediaCodecInfo info,String mime,boolean ten,int w,int h,int rate,int channels) {
        try {
            CodecCapabilities cap=info.getCapabilitiesForType(mime);
            if(ten) {
                boolean present=false;
                for(CodecProfileLevel level:cap.profileLevels)if(main10(level.profile))present=true;
                if(!present)return false;
            }
            if(w>0&&!cap.getVideoCapabilities().isSizeSupported(w,h))return false;
            return rate==0||(cap.getAudioCapabilities().isSampleRateSupported(rate)&&
                    cap.getAudioCapabilities().getMaxInputChannelCount()>=channels);
        } catch(RuntimeException e) {return false;}
    }
    static String report() {
        StringBuilder result=new StringBuilder("按系统声明列出常规编解码器。能否导出还取决于封装、位深和分辨率。原音轨复制无需解码，浮点 PCM 可直接读取。\n");
        MediaCodecInfo[] all=devices();
        for(String[] row:FORMATS) {
            result.append("\n").append(row[0]);
            for(int direction=0;direction<2;direction++) {
                boolean hw=false,sw=false,unknown=false;
                for(MediaCodecInfo info:all) {
                    if(info.isEncoder()!=(direction==1)||!fits(info,row[1],row.length>2,0,0,0,0))continue;
                    hw|=info.isHardwareAccelerated();sw|=info.isSoftwareOnly();
                    unknown|=!info.isHardwareAccelerated()&&!info.isSoftwareOnly();
                }
                result.append(direction==0?"  解码 ":"  编码 ");
                result.append(hw&&sw?"硬件/CPU":hw?"硬件":sw?"CPU":unknown?"类型未知":"不支持");
            }
        }
        return result.toString();
    }
    private static boolean selected(MediaCodecInfo info,boolean cpu) {
        return cpu?info.isSoftwareOnly():info.isHardwareAccelerated();
    }
    static IOException unsupported(boolean cpu,String what) {
        return new IOException(cpu?"CPU 软件编解码器不支持该格式或位深（"+what+"）。":
                "该格式不支持硬件加速（"+what+"）。可勾选 CPU 软解软编后再试。");
    }
    static void checkUsed(String name,boolean cpu) throws IOException {
        for(MediaCodecInfo info:devices())
            if(selected(info,cpu)&&(info.getName().equals(name)||info.getCanonicalName().equals(name)))return;
        throw unsupported(cpu,"实际编解码器类型不符");
    }
    static void requireVideo(MediaCheck m,boolean cpu) throws IOException {
        for(int d=0;d<2;d++) {
            boolean ok=false;
            for(MediaCodecInfo info:devices()) {
                if(info.isEncoder()!=(d==1)||!selected(info,cpu))continue;
                if(fits(info,m.videoMime,m.tenBit,m.width,m.height,0,0)) {ok=true;break;}
            }
            if(!ok)throw unsupported(cpu,(m.tenBit?"HEVC Main 10":"视频")+(d==1?"编码":"解码"));
        }
        if(m.hdr && Build.VERSION.SDK_INT<31)
            throw new IOException("当前系统不能保留 HDR，请使用 Android 12 及以上支持 HDR 编辑的设备。");
    }
    static void requireAac(int rate,int channels,boolean cpu) throws IOException {
        aacEncoder(rate,channels,cpu);
        for(MediaCodecInfo info:devices())
            if(!info.isEncoder()&&selected(info,cpu)&&fits(info,AAC,false,0,0,rate,channels))return;
        throw unsupported(cpu,"AAC 解码");
    }
    static String aacEncoder(int rate,int channels,boolean cpu) throws IOException {
        for(MediaCodecInfo info:devices()) {
            if(!info.isEncoder()||!selected(info,cpu))continue;
            if(fits(info,AAC,false,0,0,rate,channels))return info.getName();
        }
        throw unsupported(cpu,"AAC 编码");
    }
    static List<MediaCodecInfo> videoEncoders(String mime,boolean cpu,MediaCheck source) {
        List<MediaCodecInfo> out=new ArrayList<>();
        // Never let a later Media3 query lose the preflight's depth and geometry.
        // Audio-only edits must not silently start a video encoder.
        if(source==null||!mime.equals(source.videoMime))return out;
        for(MediaCodecInfo info:devices())
            if(info.isEncoder()&&selected(info,cpu)&&
                    fits(info,mime,source.tenBit,source.width,source.height,0,0))out.add(info);
        return out;
    }
    static void configure(Context context,Transformer.Builder builder,boolean cpu,
                          VideoEncoderSettings video,int audioRate,MediaCheck source) {
        DefaultEncoderFactory.Builder factory=new DefaultEncoderFactory.Builder(context).setEnableFallback(false);
        if(video!=null)factory.setRequestedVideoEncoderSettings(video);
        factory.setVideoEncoderSelector(mime->ImmutableList.copyOf(videoEncoders(mime,cpu,source)));
        if(audioRate>0)factory.setRequestedAudioEncoderSettings(new AudioEncoderSettings.Builder()
                .setBitrate(audioRate).setProfile(CodecProfileLevel.AACObjectLC).build());
        DefaultEncoderFactory enc=factory.build();
        builder.setEncoderFactory(new ExplicitFactory(context,enc,audioRate,cpu));
        DefaultDecoderFactory decoder=new DefaultDecoderFactory.Builder(context)
                .setEnableDecoderFallback(false)
                .setListener((name,errors)->Log.i("FrameShrinkExport","decoder="+name))
                .setMediaCodecSelector((mime,secure,tunneling)->{
                    List<androidx.media3.exoplayer.mediacodec.MediaCodecInfo> infos=
                        new ArrayList<>(MediaCodecSelector.DEFAULT.getDecoderInfos(mime,secure,tunneling));
                    infos.removeIf(info->!(cpu?info.softwareOnly:info.hardwareAccelerated));
                    return infos;
                }).build();
        boolean kirin=!cpu&&Build.VERSION.SDK_INT==29&&"kirin980".equalsIgnoreCase(Build.HARDWARE);
        builder.setAssetLoaderFactory(new ExoPlayerAssetLoader.Factory(context,kirin?new KirinDecoder(decoder):decoder,Clock.DEFAULT));
    }

    // Media3's video selector does not apply to AAC. Select the encoder
    // by exact component name for both MP4 re-encoding and pitch-preserving edits.
    private static final class ExplicitFactory implements Codec.EncoderFactory {
        final Context context;
        final DefaultEncoderFactory delegate;
        final int audioRate;
        final boolean cpu;
        ExplicitFactory(Context c,DefaultEncoderFactory d,int rate,boolean sw){context=c;delegate=d;audioRate=rate;cpu=sw;}
        public boolean videoNeedsEncoding(){return delegate.videoNeedsEncoding();}
        public boolean audioNeedsEncoding(){return delegate.audioNeedsEncoding();}
        public boolean isVideoFormatSupported(Format f){return delegate.isVideoFormatSupported(f);}
        public Codec createForVideoEncoding(Format f,LogSessionId session)throws ExportException {
            return delegate.createForVideoEncoding(f,session);
        }
        public Codec createForAudioEncoding(Format f,LogSessionId session)throws ExportException {
            try {
                if(!AAC.equals(f.sampleMimeType))throw new IOException("音频重编仅支持 AAC。");
                String name=aacEncoder(f.sampleRate,f.channelCount,cpu);
                Format actual=f.buildUpon().setAverageBitrate(audioRate>0?audioRate:131072).build();
                MediaFormat fmt=MediaFormatUtil.createMediaFormatFromFormat(actual);
                fmt.setInteger(MediaFormat.KEY_AAC_PROFILE,CodecProfileLevel.AACObjectLC);
                return new DefaultCodec(context,actual,fmt,name,false,null);
            } catch(IOException ex) {throw ExportException.createForUnexpected(ex);}
        }
    }
}
