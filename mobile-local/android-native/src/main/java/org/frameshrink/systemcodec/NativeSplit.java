package org.frameshrink.systemcodec;

import java.io.File;
import java.io.IOException;
import java.util.Locale;
import java.util.function.BooleanSupplier;
import java.util.function.IntConsumer;

/** The app supplies a private input copy and a freshly-created output directory. */
final class NativeSplit {
    private final BooleanSupplier stopped;
    private final IntConsumer progress;
    private int last = -1;

    private NativeSplit(BooleanSupplier stopped, IntConsumer progress) {
        this.stopped = stopped;
        this.progress = progress;
    }

    private boolean update(int percent) {
        if (stopped.getAsBoolean()) return true;
        if (percent > last) { last = percent; progress.accept(percent); }
        return false;
    }

    private static native int registered(String name);
    static String registry() {
        try{
            System.loadLibrary("frameshrink_split");
            StringBuilder text=new StringBuilder("\n\nFFmpeg 实际注册组件（导出还受封装与应用支持限制）");
            String[][] rows={{"H.264","h264","libx264"},{"HEVC","hevc","libx265"},{"AV1","av1","libaom-av1"},
                    {"VP9","vp9","libvpx-vp9"},{"AAC","aac"},{"AC-3","ac3"},{"E-AC-3","eac3"},
                    {"ALAC","alac"},{"FLAC","flac"},{"PCM Float","pcm_f32le"},{"WavPack","wavpack"},
                    {"MP3","mp3float","libmp3lame"},{"Opus","opus"},{"Vorbis","vorbis"},{"DTS","dca"},{"TrueHD","truehd"}};
            for(String[] row:rows){
                String encoder=row.length==3?row[2]:row[1];
                text.append("\n").append(row[0]).append("  解码 ").append((registered(row[1])&1)!=0?"有":"无");
                text.append("  编码 ").append((registered(encoder)&2)!=0?"有":"无");
            }
            return text.toString();
        }catch(LinkageError e){return "\n无法读取 FFmpeg 组件注册信息。";}
    }

    private native int process(String input, String folder, String resume, long bytes, long micros) throws IOException;
    private native int mergePaths(String[] inputs, String output) throws IOException;

    static void merge(String[] inputs, File output, BooleanSupplier stopped, IntConsumer progress)
            throws IOException {
        if (!android.os.Process.is64Bit() || inputs.length < 2 || output.exists())
            throw new IOException("请在 64 位应用中选择多段视频，并使用新的输出路径。");
        try {
            System.loadLibrary("frameshrink_split");
            int result=new NativeSplit(stopped,progress).mergePaths(inputs,output.getAbsolutePath());
            if(result!=0 || !output.isFile() || output.length()<=0)throw new IOException("合并结果未通过校验。");
        } catch (LinkageError e) {
            throw new IOException("无法加载原生 FFmpeg 合并引擎。",e);
        }
    }

    static File[] split(File input, File folder, File checkpoint, long bytes, long micros, BooleanSupplier stopped,
                        IntConsumer progress) throws IOException {
        if (!android.os.Process.is64Bit()) throw new IOException("原生拆分需要 64 位应用。");
        String name = input.getName();
        String ext = name.substring(name.lastIndexOf('.') + 1).toLowerCase(Locale.ROOT);
        if (!ext.matches("mp4|m4v|mov|mkv|webm") || !input.isFile() || input.length() == 0)
            throw new IOException("请选择本机 MP4、MOV、M4V、MKV 或 WebM 视频。");
        if (bytes < 0 || micros < 0 || (bytes == 0 && micros == 0) || bytes >= input.length())
            throw new IOException("请指定有效的分段时长或小于原片的单段大小。");
        String[] existing = folder.list();
        if (existing == null || existing.length != 0) throw new IOException("拆分需要新的临时目录。");
        int count;
        try {
            System.loadLibrary("frameshrink_split");
            count = new NativeSplit(stopped, progress).process(input.getAbsolutePath(),
                    folder.getAbsolutePath(), checkpoint==null?null:checkpoint.getAbsolutePath(), bytes, micros);
        } catch (LinkageError ex) {
            throw new IOException("无法加载原生 FFmpeg 拆分引擎。", ex);
        }
        String[] names = folder.list();
        if (count <= 0 || names == null || names.length != count) throw new IOException("拆分文件数量不符。");
        File[] parts = new File[count];
        for (int i=0; i<count; ++i) {
            if (stopped.getAsBoolean()) throw new IOException("已取消。");
            File part = new File(folder, String.format(Locale.ROOT, "part-%05d.%s", i+1, ext));
            if (!part.isFile() || part.length() <= 0 || (bytes > 0 && part.length() >= bytes))
                throw new IOException("拆分结果缺失或超过指定大小。");
            parts[i] = part;
        }
        return parts;
    }
}
