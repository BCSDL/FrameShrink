package org.frameshrink.systemcodec;

import android.app.Activity;
import android.content.Intent;
import android.database.Cursor;
import android.graphics.Color;
import android.media.MediaCodecInfo;
import android.media.MediaCodecList;
import android.net.Uri;
import android.os.Bundle;
import android.os.Handler;
import android.os.Looper;
import android.os.SystemClock;
import android.provider.OpenableColumns;
import android.text.InputType;
import android.view.View;
import android.widget.*;

import androidx.media3.common.MediaItem;
import androidx.media3.common.MimeTypes;
import androidx.media3.common.util.UnstableApi;
import androidx.media3.transformer.*;

import java.io.*;
import java.math.BigDecimal;
import java.math.RoundingMode;
import java.util.Locale;
import java.util.List;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.atomic.AtomicBoolean;

@UnstableApi
public final class MainActivity extends Activity {
    private TextView selected, status;
    private EditText cap;
    private Button pick, start, cancel, save;
    private ProgressBar bar;
    private Uri source;
    private String name = "";
    private long inputSize = -1;
    private File verified;
    private final Handler main = new Handler(Looper.getMainLooper());
    private final ExecutorService worker = Executors.newSingleThreadExecutor();
    private Job job;
    private Transformer transformer;
    private boolean busy;

    private static final class Job {
        final AtomicBoolean stopped = new AtomicBoolean();
        final Uri source;
        final long cap, start = SystemClock.elapsedRealtime();
        final File temp;
        MediaCheck before;
        long inputBytes;
        int bitrate, attempt;
        Job(Uri src, long limit, File tmp) { source = src; cap = limit; temp = tmp; }
    }
    @Override public void onCreate(Bundle b) {
        super.onCreate(b);
        ScrollView scroll = new ScrollView(this);
        scroll.setFillViewport(true);
        LinearLayout layout = new LinearLayout(this);
        layout.setOrientation(LinearLayout.VERTICAL);
        int pad = (int)(20 * getResources().getDisplayMetrics().density);
        layout.setPadding(pad,pad,pad,pad); scroll.addView(layout);
        scroll.setOnApplyWindowInsetsListener((v,i) -> {
            v.setPadding(i.getSystemWindowInsetLeft(),i.getSystemWindowInsetTop(),
                    i.getSystemWindowInsetRight(),i.getSystemWindowInsetBottom()); return i;
        });
        setContentView(scroll);
        TextView title = text(layout, "帧度 · 系统编码"); title.setTextSize(26);
        text(layout, "MP4 兼容导出 · H.264 SDR，可带一条 AAC 音轨。系统编码器可重写视频配置与容器标签。优先采用设备提供的硬件编码器。");
        pick = button(layout,"选择原视频", v -> {
            Intent intent = new Intent(Intent.ACTION_OPEN_DOCUMENT).addCategory(Intent.CATEGORY_OPENABLE).setType("video/mp4");
            startActivityForResult(intent,1);
        });
        selected = text(layout,"尚未选择文件");
        text(layout, "最终大小上限（MiB）");
        cap = new EditText(this); cap.setSingleLine(); cap.setText("8");
        cap.setInputType(InputType.TYPE_CLASS_NUMBER | InputType.TYPE_NUMBER_FLAG_DECIMAL); layout.addView(cap);
        start = button(layout,"开始兼容导出",v -> begin());
        cancel = button(layout,"取消当前任务",v -> stopJob());
        bar = new ProgressBar(this,null,android.R.attr.progressBarStyleHorizontal); bar.setMax(100); layout.addView(bar);
        status = text(layout,"原片小于上限时按字节复制。");
        save = button(layout,"选择保存位置",v -> {
            Intent create = new Intent(Intent.ACTION_CREATE_DOCUMENT).addCategory(Intent.CATEGORY_OPENABLE)
                    .setType("video/mp4").putExtra(Intent.EXTRA_TITLE,name.replaceFirst("(?i)\\.mp4$", "") + "_export.mp4");
            startActivityForResult(create,2);
        });
        layout.setFocusableInTouchMode(true); layout.requestFocus();
        updateControls();
    }
    private TextView text(LinearLayout parent,String value) {
        TextView t = new TextView(this); t.setText(value); t.setTextSize(16); t.setTextColor(Color.rgb(27,56,48));
        t.setPadding(0,10,0,12); parent.addView(t); return t;
    }
    private Button button(LinearLayout parent,String value,View.OnClickListener click) {
        Button b = new Button(this); b.setText(value); b.setOnClickListener(click); parent.addView(b); return b;
    }
    private void updateControls() {
        pick.setEnabled(!busy); cap.setEnabled(!busy); start.setEnabled(source != null && !busy);
        cancel.setVisibility(job == null ? View.GONE : View.VISIBLE);
        bar.setVisibility(job == null ? View.GONE : View.VISIBLE);
        save.setVisibility(verified == null ? View.GONE : View.VISIBLE); save.setEnabled(!busy);
    }
    @Override protected void onActivityResult(int code,int result,Intent data) {
        super.onActivityResult(code,result,data);
        if (result != RESULT_OK || data == null || data.getData() == null) return;
        Uri uri = data.getData();
        if (!"content".equals(uri.getScheme())) return;
        if (code == 1 && !busy) {
            source = uri; clearVerified(); name = "video.mp4"; inputSize = -1;
            try (Cursor c = getContentResolver().query(uri,new String[]{OpenableColumns.DISPLAY_NAME,OpenableColumns.SIZE},null,null,null)) {
                if (c != null && c.moveToFirst()) {
                    if (!c.isNull(0)) name = c.getString(0);
                    if (!c.isNull(1)) inputSize = c.getLong(1);
                }
            } catch (RuntimeException ignored) { }
            selected.setText(name); status.setText("可开始兼容导出。"); updateControls();
        } else if (code == 2 && verified != null && !busy) {
            if (uri.equals(source)) { status.setText("请选择另一个文件，原片和成品不能共用目标。"); return; }
            final File ready = verified; busy = true; updateControls();
            worker.execute(() -> {
                try (InputStream in = new FileInputStream(ready); OutputStream out = getContentResolver().openOutputStream(uri, "wt")) {
                    if (out == null || copy(in, out, () -> false) != ready.length()) throw new IOException("保存长度不一致。");
                } catch (Exception ex) { main.post(() -> saved("保存失败，目标可能不完整。"+ex.getMessage())); return; }
                main.post(() -> saved("已保存 " + ready.length() + " 字节。"));
            });
        }
    }
    private void saved(String message) { if (!isDestroyed()) { busy = false; status.append("\n"+message); updateControls(); } }
    private interface Stop { boolean stopped(); }
    private static long copy(InputStream in,OutputStream out,Stop stop) throws IOException {
        if (in == null) throw new IOException("无法打开视频。");
        byte[] block = new byte[256*1024]; long count=0;
        for (int n; (n = in.read(block)) != -1;) {
            if (stop.stopped()) throw new IOException("已取消。");
            out.write(block,0,n); count += n;
        }
        return count;
    }
    private static long capBytes(String value) {
        long bytes = new BigDecimal(value.trim()).multiply(BigDecimal.valueOf(1048576))
                .setScale(0,RoundingMode.DOWN).longValueExact();
        if (bytes <= 0) throw new IllegalArgumentException();
        return bytes;
    }
    private void begin() {
        if (busy || source == null) return;
        try {
            long bytes = capBytes(cap.getText().toString());
            clearVerified(); job = new Job(source,bytes,File.createTempFile("fs-native-", ".mp4", getCacheDir()));
        } catch (IllegalArgumentException | ArithmeticException e) { status.setText("请输入有效的正大小。"); return; }
        catch (IOException e) { status.setText(e.toString()); return; }
        Job j = job; busy = true; updateControls();
        status.setText("读取轨道与音频体积…"); bar.setIndeterminate(true);
        worker.execute(() -> {
            try {
                j.inputBytes = inputSize;
                if (j.inputBytes < 0 || j.inputBytes < j.cap) {
                    // Providers can omit or misreport size; count the actual stream before accepting it.
                    try (InputStream in=getContentResolver().openInputStream(j.source); OutputStream out=new FileOutputStream(j.temp)) {
                        j.inputBytes=copy(in,out,j.stopped::get);
                    }
                    if (j.inputBytes == 0) throw new IOException("原文件为空。");
                    if (j.inputBytes < j.cap) { main.post(() -> finish(j,"原片已低于上限，按字节复制")); return; }
                }
                j.before = MediaCheck.inspect(this,j.source,j.stopped::get);
                double budget = Math.floor(j.cap * .978) - 4096 - j.before.audioBytes;
                j.bitrate = (int)Math.min(Integer.MAX_VALUE,Math.floor(budget * 8000000d / j.before.durationUs));
                if (j.bitrate < 8000) throw new IOException("保留音轨后留给视频的空间不足。");
                main.post(() -> encode(j));
            } catch(Exception e) { main.post(() -> fail(j,e)); }
        });
    }
    private boolean active(Job j) { return job == j && !j.stopped.get() && !isDestroyed(); }
    private void encode(Job j) {
        if (!active(j)) return;
        try {
            if (j.temp.exists() && !j.temp.delete()) throw new IOException("无法创建编码目标。");
            j.attempt++; bar.setIndeterminate(false); bar.setProgress(0);
            status.setText("系统编码 · 第 " + j.attempt + " 轮 · " + j.bitrate/1000 + " kb/s");
            // VBR on Android may enforce a quality floor that ignores a small byte budget.
            // Prefer CBR only when a preferred encoder advertises it for this MIME type.
            VideoEncoderSettings.Builder requested = new VideoEncoderSettings.Builder().setBitrate(j.bitrate);
            List<MediaCodecInfo> encoders = EncoderSelector.DEFAULT.selectEncoderInfos(MimeTypes.VIDEO_H264);
            if (!encoders.isEmpty() && encoders.get(0).getCapabilitiesForType(MimeTypes.VIDEO_H264)
                    .getEncoderCapabilities().isBitrateModeSupported(MediaCodecInfo.EncoderCapabilities.BITRATE_MODE_CBR))
                requested.setBitrateMode(MediaCodecInfo.EncoderCapabilities.BITRATE_MODE_CBR);
            VideoEncoderSettings settings = requested.build();
            DefaultEncoderFactory factory = new DefaultEncoderFactory.Builder(this)
                    .setRequestedVideoEncoderSettings(settings).setEnableFallback(true).build();
            transformer = new Transformer.Builder(this).setVideoMimeType(MimeTypes.VIDEO_H264).setEncoderFactory(factory)
                    .addListener(new Transformer.Listener() {
                        @Override public void onCompleted(Composition comp,ExportResult result) {
                            if (!active(j)) return;
                            transformer=null; long size=j.temp.length();
                            if (size <= 0) { fail(j,new IOException("系统未生成有效文件。")); return; }
                            if (size >= j.cap) {
                                if (j.attempt >= 3) { fail(j,new IOException("三次测量仍超出上限，最近一次 "+size+" 字节，请提高上限。")); return; }
                                double allowed = j.cap - (double)j.before.audioBytes - 4096;
                                // Short clips can overshoot badly even at the codec's lowest supported rate.
                                // Permit a decisive final correction instead of repeating a near-identical export.
                                double stepLimit = j.attempt == 1 ? .80 : .25;
                                j.bitrate = (int)(j.bitrate * Math.min(stepLimit, .95*allowed/Math.max(1,size-j.before.audioBytes)));
                                if (j.bitrate < 8000) { fail(j,new IOException("当前系统编码器无法满足此上限。")); return; }
                                encode(j); return;
                            }
                            status.setText("核对帧数、规格和原音轨…");
                            final String actual = codecLabel(result.videoEncoderName);
                            worker.execute(() -> {
                                try {
                                    if (result.audioEncoderName != null || result.videoEncoderName == null)
                                        throw new IOException("系统未采用要求的视频编码与音轨复制路径。");
                                    j.before.verify(MediaCheck.inspect(j.temp,j.stopped::get));
                                    main.post(() -> finish(j,"编码器 " + actual));
                                } catch(Exception e) { main.post(() -> fail(j,e)); }
                            });
                        }
                        @Override public void onError(Composition comp,ExportResult result,ExportException e) { fail(j,e); }
                    }).build();
            transformer.start(MediaItem.fromUri(j.source),j.temp.toString()); updateProgress(j);
        } catch(Exception e) { fail(j,e); }
    }
    private static String codecLabel(String name) {
        if(name == null) return "未知";
        for (MediaCodecInfo info : new MediaCodecList(MediaCodecList.ALL_CODECS).getCodecInfos())
            if (info.getName().equals(name) || info.getCanonicalName().equals(name))
                return name+(info.isHardwareAccelerated() ? "（系统标记为硬件）" : "（系统标记为软件）");
        return name+"（系统未提供类型）";
    }
    private void updateProgress(Job j) {
        if (active(j) && transformer != null) {
            ProgressHolder p = new ProgressHolder();
            if (transformer.getProgress(p)==Transformer.PROGRESS_STATE_AVAILABLE) bar.setProgress(p.progress);
            main.postDelayed(() -> updateProgress(j),500);
        }
    }
    private void finish(Job j,String message) {
        if (!active(j)) return;
        if (j.temp.length() <= 0 || j.temp.length() >= j.cap) { fail(j,new IOException("成品大小未通过校验。")); return; }
        verified=j.temp; job=null; busy=false;
        status.setText(String.format(Locale.ROOT,"%s\n校验通过 · %,d 字节 · %.1f 秒",message,verified.length(),
                (SystemClock.elapsedRealtime()-j.start)/1000.0)); updateControls();
    }
    private void fail(Job j,Exception ex) {
        if (!active(j)) return;
        transformer=null; job=null; busy=false; j.temp.delete();
        status.setText("导出失败 · "+ex.getMessage()); updateControls();
    }
    private void stopJob() {
        Job j = job; if(j == null) return;
        j.stopped.set(true); if(transformer!=null) transformer.cancel();
        transformer=null; job=null; busy=false; worker.execute(j.temp::delete);
        status.setText("已取消。"); updateControls();
    }
    private void clearVerified() { if (verified != null) { verified.delete(); verified=null; } }
    @Override protected void onDestroy() {
        stopJob();
        if (verified != null) { File f = verified; verified = null; worker.execute(f::delete); }
        main.removeCallbacksAndMessages(null); worker.shutdown(); super.onDestroy();
    }
}
