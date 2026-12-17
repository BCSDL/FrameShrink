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
import java.util.function.BooleanSupplier;
import java.util.function.IntConsumer;

/**
 * Local CPU backend for HEVC Main 10. Only the two private, video-only MP4
 * files produced/consumed by FSBridge are ever passed to the native library.
 * No SAF path or user supplied text becomes a command line.
 */
final class NativeEngine {
    // The pinned FFmpegKit library ships ARM64 and x86_64 only. A 32-bit
    // process on a 64-bit phone must also stay on the MediaCodec path.
    static final boolean INCLUDED = android.os.Process.is64Bit();
    private volatile FFmpegSession running;

    private static String load() throws IOException {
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
                    "\nCPU 软解软编 · MKV 中的 HEVC Main 10（4:2:0），保留 HDR10 静态信息。" +
                    "\n本应用使用 GPLv3 组件，许可及来源见 APK 的 assets/ENGINE-NOTICE.txt。";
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

    private static JSONObject probe(File video) throws IOException {
        FFprobeSession probe = FFprobeKit.executeWithArguments(new String[]{
            "-v", "error", "-protocol_whitelist", "file", "-f", "mov", "-i", video.getAbsolutePath(),
            "-show_entries", "stream=" + FIELDS, "-of", "json"
        });
        if (!ReturnCode.isSuccess(probe.getReturnCode())) throw new IOException("FFmpeg 无法读取视频规格。");
        try {
            JSONObject v = new JSONObject(probe.getOutput()).getJSONArray("streams").getJSONObject(0);
            // Some embedded ffprobe builds return AV_PROFILE_HEVC_MAIN_10 (2)
            // instead of the profile name. Require the exact pixel format too.
            String profile = v.optString("profile");
            String fields = v.optString("field_order", "unknown");
            if (!"hevc".equals(v.optString("codec_name")) || !("Main 10".equals(profile) || "2".equals(profile))
                    || !"yuv420p10le".equals(v.optString("pix_fmt")) ||
                    !("progressive".equals(fields) || "unknown".equals(fields)))
                throw new IOException("原生 CPU 编码要求逐行 HEVC Main 10、10 位 4:2:0。检测到 " +
                        v.optString("codec_name") + " / " + v.optString("profile") + " / " +
                        v.optString("pix_fmt") + " / " + v.optString("field_order", "未标记"));
            return v;
        } catch (JSONException e) {
            throw new IOException("FFmpeg 未返回完整视频规格。", e);
        }
    }

    void encode(MkvJob input, MediaCheck before, int bitrate, BooleanSupplier stopped,
                IntConsumer progress) throws IOException {
        load();
        if (stopped.getAsBoolean()) throw new IOException("已取消。");
        JSONObject original = probe(input.video);
        // No B-frames or rate conversion. Keep the bridge's presentation
        // time base and require the decoder's 10-bit planar format exactly.
        String[] args = {
            "-hide_banner", "-nostdin", "-v", "error", "-xerror", "-n",
            "-protocol_whitelist", "file", "-noautorotate", "-hwaccel", "none",
            "-threads", "3", "-c:v", "hevc", "-f", "mov", "-i", input.video.getAbsolutePath(),
            // A missing field-order label is common. Keep only actually progressive
            // decoded frames and require an exact count and PTS match before delivery.
            "-map", "0:v:0", "-an", "-sn", "-dn", "-vf", "select=not(interlace_type)",
            "-c:v", "libx265", "-preset", "veryfast",
            "-pix_fmt", "+yuv420p10le", "-profile:v", "main10", "-bf", "0", "-b:v", Integer.toString(bitrate),
            "-fps_mode", "passthrough", "-enc_time_base", "-1", "-tag:v", "hvc1",
            "-x265-params", "bframes=0:open-gop=0:pools=4:frame-threads=2:log-level=error",
            "-f", "mp4", input.encoded.getAbsolutePath()
        };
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
            String details = session.getAllLogsAsString().replace(input.folder.getAbsolutePath(), "…").trim();
            throw new IOException("FFmpeg 软编失败 · " + details.substring(0, Math.min(270, details.length())));
        }
        JSONObject output = probe(input.encoded);
        for (String key : FIELDS.split(",")) {
            if (key.equals("field_order") || key.equals("profile")) continue; // Both validated by probe().
            if (!original.optString(key).equals(output.optString(key)))
                throw new IOException("FFmpeg 改变了视频规格（" + key + " " +
                        original.optString(key) + " → " + output.optString(key) + "），已停止交付。");
        }
    }
}
