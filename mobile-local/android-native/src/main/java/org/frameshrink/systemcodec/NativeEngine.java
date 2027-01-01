package org.frameshrink.systemcodec;

import com.arthenica.ffmpegkit.Packages;
import com.arthenica.ffmpegkit.FFmpegKitConfig;
import com.arthenica.ffmpegkit.FFmpegSession;
import com.arthenica.ffmpegkit.FFprobeKit;
import com.arthenica.ffmpegkit.FFprobeSession;
import com.arthenica.ffmpegkit.LogRedirectionStrategy;
import com.arthenica.ffmpegkit.ReturnCode;
import org.json.JSONException;
import org.json.JSONObject;
import java.io.File;
import java.io.IOException;
import java.util.ArrayList;
import java.util.Arrays;
import java.util.List;
import java.util.Locale;
import java.util.function.BooleanSupplier;
import java.util.function.IntConsumer;

/**
 * Local CPU backend. File arguments always point into private cache and
 * demuxers are explicit. No SAF path or user text becomes a command line.
 */
final class NativeEngine {
    // The pinned FFmpegKit library ships ARM64 and x86_64 only. A 32-bit
    // process on a 64-bit phone must also stay on the MediaCodec path.
    static final boolean INCLUDED = android.os.Process.is64Bit();
    private volatile FFmpegSession running;

    static String load() throws IOException {
        if (!INCLUDED) throw new IOException("32 位进程仅支持系统编解码器。");
        try {
            String version = FFmpegKitConfig.getFFmpegVersion();
            FFmpegKitConfig.setLogRedirectionStrategy(LogRedirectionStrategy.NEVER_PRINT_LOGS);
            FFmpegKitConfig.setSessionHistorySize(4);
            if (!Packages.getExternalLibraries().contains("x265"))
                throw new IOException("原生引擎未包含 x265。");
            return version;
        } catch (Error e) {
            if (e instanceof LinkageError || e.getCause() instanceof LinkageError)
                throw new IOException("此设备无法加载 FFmpeg 原生引擎。", e);
            throw e;
        }
    }

    static String report() {
        if (!INCLUDED) return "\n\n当前为 32 位进程，仅使用系统编解码器。";
        try {
            return "\n\n附带的原生引擎 · FFmpeg " + load() +
                    "\nCPU 软解软编 · H.264 / HEVC 逐行 4:2:0，8 位或 10 位。" +
                    "\nMKV、非分片 MP4 / MOV / M4V 多轨复制。转码支持 AAC、AC-3、E-AC-3。" +
                    "\nMP4 / MOV 还可编码 ALAC，MP4 可编码 FLAC。音频选项受采样率、声道和封装限制。" +
                    "\n本应用使用 GPLv3 组件，许可及来源见 APK 的 assets/ENGINE-NOTICE.txt。"+NativeSplit.registry();
        } catch (IOException | RuntimeException e) {
            return "\n\nFFmpeg 原生引擎不可用。";
        }
    }

    void cancel() {
        FFmpegSession session = running;
        if (session != null) session.cancel();
    }

    private static final String FIELDS = "codec_name,profile,pix_fmt,width,height,color_range," +
            "color_space,color_primaries,color_transfer,chroma_location,field_order";


    static JSONObject inspect(String... args) throws IOException {
        FFprobeSession probe = FFprobeKit.executeWithArguments(args);
        if (!ReturnCode.isSuccess(probe.getReturnCode())) throw new IOException("FFmpeg 无法读取媒体规格。");
        try { return new JSONObject(probe.getOutput()); }
        catch (JSONException e) { throw new IOException("FFmpeg 未返回完整媒体规格。",e); }
    }

    static void requireVideo(JSONObject v) throws IOException {
        String fields = v.optString("field_order","unknown");
        String codec = v.optString("codec_name");
        String pix = v.optString("pix_fmt");
        if (!("hevc".equals(codec) || "h264".equals(codec)) ||
                !("yuv420p10le".equals(pix) || "yuv420p".equals(pix) || "yuvj420p".equals(pix)) ||
                !("progressive".equals(fields) || "unknown".equals(fields)))
            throw new IOException("原生 CPU 编码要求逐行 H.264 或 HEVC、8/10 位 4:2:0。检测到 " +
                    codec + " / " + v.optString("profile") + " / " + pix + " / " + fields);
    }

    private static JSONObject probe(File video) throws IOException {
        try {
            JSONObject v = inspect("-v","error","-protocol_whitelist","file","-f","mov","-i",video.getAbsolutePath(),
                    "-show_entries","stream=" + FIELDS,"-of","json").getJSONArray("streams").getJSONObject(0);
            requireVideo(v);
            return v;
        } catch (JSONException e) { throw new IOException("FFmpeg 未返回完整视频规格。", e); }
    }

    static int bitrate(long available, long durationUs) throws IOException {
        if (available < 4096 || durationUs <= 0) throw new IOException("视频可用空间或时长不足。");
        double seconds = durationUs / 1e6;
        double margin = Math.max(.01, Math.min(.03, .10 / seconds));
        long room = available - Math.min(available / 10,Math.max(2048,(long)(available*margin)));
        int rate = (int)Math.min(Integer.MAX_VALUE,room*8.0/seconds);
        if (rate < 8000) throw new IOException("保留音轨后视频空间不足。");
        return rate;
    }

    static void videoOptions(List<String> args, JSONObject v, long durationUs, int bitrate, String hdr) {
        boolean hevc = "hevc".equals(v.optString("codec_name"));
        String pix = v.optString("pix_fmt");
        String params = "bframes=0:open-gop=0:" + (hevc
                ? "pools=4:frame-threads=2:rc-lookahead=8:log-level=error" + hdr : "threads=4");
        // Bound ABR drift across cuts with a two-second VBV. Initial credit
        // stays below one second and 0.84% of total runtime, as on iOS.
        double seconds = durationUs / 1e6;
        if (seconds >= 30) {
            int kbps = bitrate / 1000;
            int initial = seconds >= 120 ? 500 : (int)(seconds * (500.0 / 120.0));
            params += String.format(Locale.ROOT,":vbv-maxrate=%d:vbv-bufsize=%d:vbv-init=0.%03d",
                    kbps,2*kbps,initial);
        }
        // No rescaling or frame-rate conversion. Reject interlaced frames
        // through the exact packet count check if field_order was absent.
        args.addAll(Arrays.asList("-vf","select=not(interlace_type)",
                "-c:v",hevc?"libx265":"libx264","-preset","veryfast","-pix_fmt","+"+pix,
                "-bf","0","-b:v",Integer.toString(bitrate),"-fps_mode","passthrough","-enc_time_base","-1",
                hevc?"-x265-params":"-x264-params",params));
        if(!v.has("color_range")||"unknown".equals(v.optString("color_range")))
            args.addAll(Arrays.asList("-color_range","unknown"));
        if (hevc) args.addAll(Arrays.asList("-profile:v",pix.equals("yuv420p10le")?"main10":"main"));
    }

    void encode(MkvJob input, MediaCheck before, int bitrate, BooleanSupplier stopped,
                File checkpoint, SegmentEncoder.Gate gate, IntConsumer progress) throws IOException {
        load();
        if (stopped.getAsBoolean()) throw new IOException("已取消。");
        JSONObject original = probe(input.video);
        boolean hevc = "hevc".equals(original.optString("codec_name"));
        List<String> args = new ArrayList<>(Arrays.asList(
            "-hide_banner","-nostdin","-v","error","-xerror","-n",
            "-protocol_whitelist","file","-noautorotate","-hwaccel","none",
            "-threads","3","-c:v",hevc?"hevc":"h264","-f","mov"));
        List<String> options=new ArrayList<>(Arrays.asList("-map","0:v:0","-an","-sn","-dn"));
        videoOptions(options,original,before.durationUs,bitrate,"");
        options.addAll(Arrays.asList("-tag:v",hevc?"hvc1":"avc1"));
        if(checkpoint==null){
            args.addAll(Arrays.asList("-i",input.video.getAbsolutePath()));
            args.addAll(options);
            args.addAll(Arrays.asList("-f","mp4",input.encoded.getAbsolutePath()));
            execute(input.folder,args.toArray(new String[0]),stopped,progress);
        }else{
            SegmentEncoder encoder=new SegmentEncoder(checkpoint,input.video,input.encoded,stopped,progress,
                    (command,listener)->execute(input.folder,command.toArray(new String[0]),stopped,listener));
            encoder.run(args,options,gate);
        }
        verifyVideo(original,probe(input.encoded));
    }

    static void verifyVideo(JSONObject original, JSONObject output) throws IOException {
        requireVideo(output);
        for (String key : FIELDS.split(",")) {
            if (key.equals("field_order") || key.equals("profile")) continue;
            if (!original.optString(key).equals(output.optString(key)))
                throw new IOException("FFmpeg 改变了视频规格（" + key + " " +
                        original.optString(key) + " → " + output.optString(key) + "），已停止交付。");
        }
    }

    void execute(File folder, String[] args, BooleanSupplier stopped, IntConsumer progress) throws IOException {
        FFmpegSession session = FFmpegSession.create(args, null, null,
                s -> progress.accept(s.getVideoFrameNumber()), LogRedirectionStrategy.NEVER_PRINT_LOGS);
        running = session;
        try {
            if (stopped.getAsBoolean()) throw new IOException("已取消。");
            // Synchronous on the export worker. Cleanup must never race a writer.
            FFmpegKitConfig.ffmpegExecute(session);
        } finally {
            running = null;
        }
        if (stopped.getAsBoolean()) throw new IOException("已取消。");
        if (!ReturnCode.isSuccess(session.getReturnCode())) {
            String details = session.getAllLogsAsString().replace(folder.getAbsolutePath(), "…").trim();
            throw new IOException("FFmpeg 软编失败 · " + details.substring(0, Math.min(270, details.length())));
        }
    }
}
