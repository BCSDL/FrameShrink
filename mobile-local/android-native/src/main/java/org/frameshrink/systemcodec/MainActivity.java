package org.frameshrink.systemcodec;

import android.app.Activity;
import android.content.Intent;
import android.database.Cursor;
import android.graphics.Color;
import android.media.MediaCodecInfo;
import android.media.MediaCodecList;
import android.net.Uri;
import android.os.Build;
import android.os.Bundle;
import android.os.Handler;
import android.os.Looper;
import android.os.SystemClock;
import android.provider.OpenableColumns;
import android.text.InputType;
import android.util.Log;
import android.view.View;
import android.widget.*;

import androidx.media3.common.MediaItem;
import androidx.media3.common.MimeTypes;
import androidx.media3.common.C;
import androidx.media3.common.SpeedParameters;
import androidx.media3.common.audio.SpeedProvider;
import androidx.media3.common.util.Clock;
import androidx.media3.common.util.UnstableApi;
import androidx.media3.exoplayer.mediacodec.MediaCodecSelector;
import androidx.media3.transformer.*;

import java.io.*;
import java.math.BigDecimal;
import java.math.RoundingMode;
import java.util.ArrayList;
import java.util.Comparator;
import java.util.Locale;
import java.util.List;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.atomic.AtomicBoolean;
import org.json.JSONObject;

@UnstableApi
public final class MainActivity extends Activity {
    private static final String EXPORT_LOG = "FrameShrinkExport";
    private TextView selected, status;
    private EditText cap;
    private CheckBox npu;
    private Spinner operation, rotation, mirror;
    private LinearLayout sizeOptions, speedOptions, turnOptions, advanced;
    private EditText factor;
    private CheckBox changePitch;
    private TextView description;
    private Button advancedButton;
    private boolean cpuReference;
    // Only enable by default after controlled target-device evidence warrants it.
    private static final boolean NPU_DEFAULT_ON = false;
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
    private FolderWatch watch;
    private FolderWatch.Item automatic;
    private boolean foreground;

    private static final class Job {
        final AtomicBoolean stopped = new AtomicBoolean();
        Uri source;
        final long cap, start = SystemClock.elapsedRealtime();
        final File temp;
        File editFile, audioFile, audioInput;
        MediaCheck before;
        long inputBytes, analysisStart, roundStart;
        int bitrate, attempt;
        final boolean usePlanner;
        String backend = "off";
        long trialStartMs;
        Job(Uri src, long limit, File tmp, boolean usePlanner) {
            source = src; cap = limit; temp = tmp; this.usePlanner = usePlanner;
        }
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
        operation = choice(layout, "处理方式", "指定大小压缩", "仅变速", "旋转与镜像", "压缩并变速");
        description = text(layout, "");
        pick = button(layout,"选择原视频", v -> {
            Intent intent = new Intent(Intent.ACTION_OPEN_DOCUMENT).addCategory(Intent.CATEGORY_OPENABLE).setType("video/mp4");
            startActivityForResult(intent,1);
        });
        selected = text(layout,"尚未选择文件");
        sizeOptions = group(layout);
        text(sizeOptions, "最终大小上限（MiB）");
        cap = new EditText(this); cap.setSingleLine(); cap.setText("8");
        cap.setInputType(InputType.TYPE_CLASS_NUMBER | InputType.TYPE_NUMBER_FLAG_DECIMAL); sizeOptions.addView(cap);
        cpuReference = getIntent().getBooleanExtra("frameshrink_cpu_reference", false);
        npu = new CheckBox(this);
        npu.setText(cpuReference ? "CPU 参考算法（实验对照）" : "NPU 辅助首轮码率（实验）");
        npu.setChecked(NPU_DEFAULT_ON && kirin980() && !cpuReference);
        sizeOptions.addView(npu);
        speedOptions = group(layout);
        text(speedOptions, "播放倍数");
        factor = new EditText(this); factor.setSingleLine(); factor.setText("2"); factor.setContentDescription("播放倍数"); speedOptions.addView(factor);
        advancedButton = button(speedOptions,"高级设置", v -> advanced.setVisibility(advanced.getVisibility()==View.VISIBLE ? View.GONE : View.VISIBLE));
        advanced = group(speedOptions); advanced.setVisibility(View.GONE);
        changePitch = new CheckBox(this); changePitch.setText("音高随倍速变化"); advanced.addView(changePitch);
        turnOptions = group(layout);
        rotation = choice(turnOptions, "顺时针旋转", "0°","90°","180°","270°");
        mirror = choice(turnOptions, "旋转后的镜像", "不镜像","左右镜像","上下镜像");
        start = button(layout,"开始兼容导出",v -> begin());
        cancel = button(layout,"取消当前任务",v -> stopJob());
        bar = new ProgressBar(this,null,android.R.attr.progressBarStyleHorizontal); bar.setMax(100); layout.addView(bar);
        status = text(layout,"原片小于上限时按字节复制。");
        save = button(layout,"选择保存位置",v -> {
            Intent create = new Intent(Intent.ACTION_CREATE_DOCUMENT).addCategory(Intent.CATEGORY_OPENABLE)
                    .setType("video/mp4").putExtra(Intent.EXTRA_TITLE,name.replaceFirst("(?i)\\.mp4$", "") + "_export.mp4");
            startActivityForResult(create,2);
        });
        watch = new FolderWatch(this, layout);
        Intent offline = getPackageManager().getLaunchIntentForPackage("org.frameshrink.local");
        if (offline != null) button(layout, "打开本机离线编辑器",v->{if(!busy)startActivity(offline);});
        operation.setOnItemSelectedListener(new AdapterView.OnItemSelectedListener() {
            public void onNothingSelected(AdapterView<?> a) { }
            public void onItemSelected(AdapterView<?> a, View v, int p, long id) {
                if(!busy){clearVerified();status.setText("");updateControls();}
            }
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
    private LinearLayout group(LinearLayout parent) {
        LinearLayout g=new LinearLayout(this);g.setOrientation(LinearLayout.VERTICAL);parent.addView(g);return g;
    }
    private Spinner choice(LinearLayout parent,String label,String... choices) {
        text(parent,label);Spinner s=new Spinner(this);s.setContentDescription(label);
        s.setAdapter(new ArrayAdapter<>(this, android.R.layout.simple_spinner_dropdown_item,choices));parent.addView(s);return s;
    }
    private void updateControls() {
        int op=operation.getSelectedItemPosition();
        sizeOptions.setVisibility(op==0||op==3?View.VISIBLE:View.GONE);
        speedOptions.setVisibility(op==1||op==3?View.VISIBLE:View.GONE);
        turnOptions.setVisibility(op==2?View.VISIBLE:View.GONE);
        for(View v:new View[]{operation,rotation,mirror,factor,changePitch,advancedButton})v.setEnabled(!busy);
        start.setText(op==0?"开始兼容导出":"开始导出");
        description.setText(op==2?"修改 MP4 显示方向标记。原视频、HDR、音轨、字幕和章节保留。显示效果取决于播放器。":
                op==1?"按原片播放速度变速。原视频包全部保留，AAC 跟随变速并默认保持音高。支持普通 MP4 文本字幕及章节。":
                op==3?"先变速，再使用系统编码器压缩至大小上限。兼容压缩支持一条 H.264 SDR 视频和最多一条 AAC。":
                "系统硬件兼容导出 · H.264 SDR，可带一条 AAC。编码器可能重写视频配置与容器标签。");
        pick.setEnabled(!busy); cap.setEnabled(!busy); start.setEnabled(source != null && !busy);
        npu.setEnabled(!busy && (kirin980() || cpuReference));
        cancel.setVisibility(job == null ? View.GONE : View.VISIBLE);
        bar.setVisibility(job == null ? View.GONE : View.VISIBLE);
        save.setVisibility(verified == null ? View.GONE : View.VISIBLE); save.setEnabled(!busy);
    }
    @Override protected void onActivityResult(int code,int result,Intent data) {
        super.onActivityResult(code,result,data);
        if (watch != null && watch.receiveTree(code,result,data)) return;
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
    JSONObject watchPreset() throws Exception {
        int op = operation.getSelectedItemPosition();
        if (op == 0 || op == 3) capBytes(cap.getText().toString());
        if (op == 1 || op == 3) Mp4Edit.Rate.parse(factor.getText().toString());
        return new JSONObject().put("op", op).put("limit", cap.getText().toString())
                .put("factor", factor.getText().toString()).put("angle", rotation.getSelectedItemPosition()*90)
                .put("mirror", mirror.getSelectedItemPosition()).put("pitch", changePitch.isChecked())
                .put("npu", npu.isChecked());
    }
    boolean watchReady() { return foreground && !busy && automatic == null && verified == null && !isDestroyed(); }
    boolean watchConfigurable() { return !busy && automatic == null && !isDestroyed(); }
    void beginWatched(FolderWatch.Item entry, JSONObject preset) {
        if (!watchReady()) return;
        automatic = entry;
        begin(entry.uri, entry.size, preset);
    }
    private void begin() {
        if (busy || source == null) return;
        try { begin(source, inputSize, watchPreset()); }
        catch(Exception e) { status.setText("请输入有效的大小或倍速。"); }
    }
    private void begin(Uri input, long reportedBytes, JSONObject settings) {
        final boolean automated = automatic != null;
        try {
            int op=settings.getInt("op");
            long bytes = (op==0||op==3)?capBytes(settings.getString("limit")):Long.MAX_VALUE;
            Mp4Edit.Rate speed=(op==1||op==3)?Mp4Edit.Rate.parse(settings.getString("factor")):new Mp4Edit.Rate(1,1);
            clearVerified(); job = new Job(input,bytes,File.createTempFile("fs-native-", ".mp4", getCacheDir()), settings.getBoolean("npu"));
            if(op!=0) {
                startEdit(job,op,speed,settings.getInt("angle"),settings.getInt("mirror"),settings.getBoolean("pitch"));
                return;
            }
        } catch (Exception e) { status.setText("无法启动任务：" + e.getMessage()); watchFailed(e.getMessage()); return; }
        Job j = job; busy = true; updateControls();
        Log.i(EXPORT_LOG, "job_start npu_requested=" + (j.usePlanner && !cpuReference)
                + " cpu_reference=" + (j.usePlanner && cpuReference) + " cap_bytes=" + j.cap);
        status.setText("读取轨道与音频体积…"); bar.setIndeterminate(true);
        worker.execute(() -> {
            try {
                j.inputBytes = reportedBytes;
                if (j.inputBytes < 0 || j.inputBytes < j.cap) {
                    // Providers can omit or misreport size; count the actual stream before accepting it.
                    try (InputStream in=getContentResolver().openInputStream(j.source); OutputStream out=new FileOutputStream(j.temp)) {
                        j.inputBytes=copy(in,out,j.stopped::get);
                    }
                    if (j.inputBytes == 0) throw new IOException("原文件为空。");
                    if (automated && j.inputBytes < j.cap) new Mp4Edit(j.temp);
                    if (j.inputBytes < j.cap) { main.post(() -> finish(j,"原片已低于上限，按字节复制")); return; }
                }
                j.before = MediaCheck.inspect(this,j.source,j.stopped::get);
                double budget = Math.floor(j.cap * .978) - 4096 - j.before.audioBytes;
                j.bitrate = (int)Math.min(Integer.MAX_VALUE,Math.floor(budget * 8000000d / j.before.durationUs));
                if (j.bitrate < 8000) throw new IOException("保留音轨后留给视频的空间不足。");
                prepareFirstRound(j);
            } catch(Exception e) { main.post(() -> fail(j,e)); }
        });
    }
    private void startEdit(Job j,int op,Mp4Edit.Rate speed,int degrees,int mirrorMode,boolean pitch) {
        busy=true;updateControls();bar.setIndeterminate(true);status.setText("读取原片，准备本机处理…");
        worker.execute(()->{
            try {
                try(InputStream in=getContentResolver().openInputStream(j.source);OutputStream out=new FileOutputStream(j.temp)){
                    if(copy(in,out,j.stopped::get)<=0)throw new IOException("原片为空。");
                }
                Mp4Edit movie=new Mp4Edit(j.temp);
                if(op==2){
                    movie.orient(degrees,mirrorMode);
                    main.post(()->finish(j,"显示矩阵校验通过，原媒体轨道原样复制"));return;
                }
                boolean audio=movie.prepare(speed,j.stopped::get);
                if(audio && (speed.value()<0.1 || speed.value()>8))throw new IOException("系统音频处理支持 0.1 至 8 倍。");
                if(audio) {
                    if(movie.hasDelayedAudio()){
                        j.audioInput=File.createTempFile("fs-native-aac-input-",".mp4",getCacheDir());
                        movie.writeUndelayedAudio(j.audioInput,j.stopped::get);
                    }
                    j.audioFile=File.createTempFile("fs-native-audio-",".mp4",getCacheDir());
                    if(!j.audioFile.delete())throw new IOException("无法创建临时音轨。");
                    main.post(()->encodeEditedAudio(j,movie,speed,pitch,op==3));
                } else completeEdit(j,movie,speed,op==3);
            } catch(Exception e){main.post(()->fail(j,e));}
        });
    }
    private void encodeEditedAudio(Job j,Mp4Edit movie,Mp4Edit.Rate speed,boolean pitch,boolean compress) {
        if(!active(j))return;
        try {
            status.setText(pitch?"正在变速并调整音高…":"正在变速并保持音高…");
            SpeedProvider provider=new SpeedProvider(){
                public float getSpeed(long timeUs){return (float)speed.value();}
                public long getNextSpeedChangeTimeUs(long timeUs){return C.TIME_UNSET;}
            };
            MediaItem.Builder sourceItem=new MediaItem.Builder().setUri(Uri.fromFile(j.audioInput==null?j.temp:j.audioInput));
            EditedMediaItem item=new EditedMediaItem.Builder(sourceItem.build()).setRemoveVideo(true)
                    .setSpeed(new SpeedParameters(provider,!pitch)).build();
            transformer=new Transformer.Builder(this).setAudioMimeType(MimeTypes.AUDIO_AAC).addListener(new Transformer.Listener(){
                public void onCompleted(Composition c,ExportResult r){
                    if(!active(j))return;transformer=null;
                    if(r.audioEncoderName==null){fail(j,new IOException("系统未执行音频变速编码。"));return;}
                    worker.execute(()->{try{completeEdit(j,movie,speed,compress);}catch(Exception e){main.post(()->fail(j,e));}});
                }
                public void onError(Composition c,ExportResult r,ExportException ex){fail(j,ex);}
            }).build();
            transformer.start(item,j.audioFile.getAbsolutePath());
        }catch(Exception e){fail(j,e);}
    }
    private void completeEdit(Job j,Mp4Edit movie,Mp4Edit.Rate speed,boolean compress)throws IOException{
        movie.retime(speed,j.audioFile,j.stopped::get);
        if(j.audioFile!=null)j.audioFile.delete();
        if(!compress || j.temp.length()<j.cap){main.post(()->finish(j,"变速时间轴已校验，保留原视频包"));return;}
        if(!movie.plainAvForCompression())throw new IOException("系统兼容压缩不能保留额外轨道或章节，请使用仅变速。");
        j.editFile=File.createTempFile("fs-native-retimed-",".mp4",getCacheDir());
        if(!j.temp.renameTo(j.editFile))throw new IOException("无法暂存变速文件。");
        j.source=Uri.fromFile(j.editFile);
        j.before=MediaCheck.inspect(j.editFile,j.stopped::get);
        double videoBudget=Math.floor(j.cap*.978)-4096-j.before.audioBytes;
        j.bitrate=(int)Math.min(Integer.MAX_VALUE,Math.floor(videoBudget*8000000d/j.before.durationUs));
        if(j.bitrate<8000)throw new IOException("保留音轨后视频空间不足。");
        prepareFirstRound(j);
    }
    private static void cleanInputs(Job j){if(j.editFile!=null)j.editFile.delete();if(j.audioFile!=null)j.audioFile.delete();if(j.audioInput!=null)j.audioInput.delete();}
    private boolean active(Job j) { return job == j && !j.stopped.get() && !isDestroyed(); }
    private static boolean kirin980() {
        return Build.VERSION.SDK_INT == 29 && "LYA-AL10".equalsIgnoreCase(Build.MODEL) &&
                "kirin980".equalsIgnoreCase(Build.HARDWARE);
    }
    private void prepareFirstRound(Job j) {
        j.analysisStart = SystemClock.elapsedRealtime();
        if (j.usePlanner && j.before.durationUs >= 60_000_000) {
            main.post(() -> { if (active(j)) status.setText("分析抽样画面，选择码率校准窗口…"); });
            try {
                NpuPlanner.Window window = NpuPlanner.choose(this, j.source, j.before.durationUs, cpuReference, j.stopped::get);
                j.trialStartMs = window.startMs;
                j.backend = cpuReference ? "cpu_reference" : "ipuadaptor";
                Log.i(EXPORT_LOG, "sample_window backend=" + j.backend + " start_ms=" + j.trialStartMs
                        + " score=" + window.score + " thumbnails=" + NpuPlanner.WINDOWS * 2);
                main.post(() -> encode(j, true));
                return;
            } catch (Exception | LinkageError error) {
                j.backend = "unavailable";
                Log.w(EXPORT_LOG, "npu_skip reason=" + error.getClass().getSimpleName());
            }
        } else if (j.usePlanner) j.backend = "short_clip";
        logPlan(j, j.bitrate, 0);
        main.post(() -> encode(j, false));
    }
    private void logPlan(Job j, int base, int samples) {
        Log.i(EXPORT_LOG, "npu_plan backend=" + j.backend + " samples=" + samples + " analysis_ms="
                + (SystemClock.elapsedRealtime()-j.analysisStart) + " base_bitrate=" + base + " bitrate=" + j.bitrate);
    }
    private void trialFailed(Job j, Exception error) {
        if (!active(j)) return;
        Log.w(EXPORT_LOG, "trial_skip reason=" + error.getClass().getSimpleName());
        j.backend = "trial_failed";
        logPlan(j, j.bitrate, 0);
        encode(j, false);
    }
    private void encode(Job j, boolean trial) {
        if (!active(j)) return;
        try {
            if (j.temp.exists() && !j.temp.delete()) throw new IOException("无法创建编码目标。");
            bar.setIndeterminate(false); bar.setProgress(0);
            if (trial) {
                status.setText("试编 10 秒样片以校准首轮码率…");
            } else {
                j.attempt++; j.roundStart = SystemClock.elapsedRealtime();
                Log.i(EXPORT_LOG, "encoding attempt=" + j.attempt + " bitrate=" + j.bitrate);
                status.setText("系统编码 · 第 " + j.attempt + " 轮 · " + j.bitrate/1000 + " kb/s · " + j.backend);
            }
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
            Transformer.Builder builder = new Transformer.Builder(this)
                    .setVideoMimeType(MimeTypes.VIDEO_H264).setEncoderFactory(factory);
            // The LYA-AL10 API 29 AVC decoder lost four frames on a 180-frame file.
            // Select a platform software decoder on the verified configuration. Encoding still uses the hardware.
            if (kirin980()) {
                DefaultDecoderFactory decoder = new DefaultDecoderFactory.Builder(this)
                        .setMediaCodecSelector((mime, secure, tunneling) -> {
                            List<androidx.media3.exoplayer.mediacodec.MediaCodecInfo> infos =
                                    new ArrayList<>(MediaCodecSelector.DEFAULT.getDecoderInfos(mime, secure, tunneling));
                            if (MimeTypes.VIDEO_H264.equals(mime))
                                infos.sort(Comparator.comparing(info -> !info.softwareOnly));
                            return infos;
                        }).build();
                builder.setAssetLoaderFactory(new ExoPlayerAssetLoader.Factory(this, decoder, Clock.DEFAULT));
            }
            transformer = builder
                    .addListener(new Transformer.Listener() {
                        @Override public void onCompleted(Composition comp,ExportResult result) {
                            if (!active(j)) return;
                            transformer=null; long size=j.temp.length();
                            if (trial) {
                                worker.execute(() -> {
                                    try {
                                        if (result.videoEncoderName == null) throw new IOException("样片未重新编码");
                                        int base = j.bitrate;
                                        j.bitrate = NpuPlanner.calibratedRate(j.temp, base, j.stopped::get);
                                        Log.i(EXPORT_LOG, "trial_encoder=" + result.videoEncoderName);
                                        logPlan(j, base, NpuPlanner.WINDOWS * 2);
                                        main.post(() -> encode(j, false));
                                    } catch (Exception e) { main.post(() -> trialFailed(j, e)); }
                                });
                                return;
                            }
                            Log.i(EXPORT_LOG, "round_result attempt=" + j.attempt + " bytes=" + size
                                    + " bitrate=" + j.bitrate + " elapsed_ms=" + (SystemClock.elapsedRealtime()-j.roundStart)
                                    + " encoder=" + result.videoEncoderName);
                            if (size <= 0) { fail(j,new IOException("系统未生成有效文件。")); return; }
                            if (size >= j.cap) {
                                if (j.attempt >= 3) { fail(j,new IOException("三次测量仍超出上限，最近一次 "+size+" 字节，请提高上限。")); return; }
                                double allowed = j.cap - (double)j.before.audioBytes - 4096;
                                // Short clips can overshoot badly even at the codec's lowest supported rate.
                                // Permit a decisive final correction instead of repeating a near-identical export.
                                double stepLimit = j.attempt == 1 ? .80 : .25;
                                j.bitrate = (int)(j.bitrate * Math.min(stepLimit, .95*allowed/Math.max(1,size-j.before.audioBytes)));
                                if (j.bitrate < 8000) { fail(j,new IOException("当前系统编码器无法满足此上限。")); return; }
                                encode(j, false); return;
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
                        @Override public void onError(Composition comp,ExportResult result,ExportException e) {
                            if (trial) trialFailed(j, e); else fail(j,e);
                        }
                    }).build();
            MediaItem.Builder item = new MediaItem.Builder().setUri(j.source);
            if (trial) item.setClippingConfiguration(new MediaItem.ClippingConfiguration.Builder()
                    .setStartPositionMs(j.trialStartMs).setEndPositionMs(j.trialStartMs + NpuPlanner.TRIAL_MS).build());
            transformer.start(item.build(),j.temp.toString()); updateProgress(j, transformer);
        } catch(Exception e) { if (trial) trialFailed(j, e); else fail(j,e); }
    }
    private static String codecLabel(String name) {
        if(name == null) return "未知";
        for (MediaCodecInfo info : new MediaCodecList(MediaCodecList.ALL_CODECS).getCodecInfos())
            if (info.getName().equals(name) || info.getCanonicalName().equals(name))
                return name+(info.isHardwareAccelerated() ? "（系统标记为硬件）" : "（系统标记为软件）");
        return name+"（系统未提供类型）";
    }
    private void updateProgress(Job j, Transformer run) {
        if (active(j) && transformer == run) {
            ProgressHolder p = new ProgressHolder();
            if (transformer.getProgress(p)==Transformer.PROGRESS_STATE_AVAILABLE) bar.setProgress(p.progress);
            main.postDelayed(() -> updateProgress(j, run),500);
        }
    }
    private void finish(Job j,String message) {
        if (!active(j)) return;
        if (j.temp.length() <= 0 || j.temp.length() >= j.cap) { fail(j,new IOException("成品大小未通过校验。")); return; }
        cleanInputs(j);verified=j.temp; job=null; busy=false;
        Log.i(EXPORT_LOG, "verified bytes=" + verified.length() + " attempts=" + j.attempt + " total_ms="
                + (SystemClock.elapsedRealtime()-j.start) + " " + message);
        status.setText(String.format(Locale.ROOT,"%s\n校验通过 · %,d 字节 · %.1f 秒",message,verified.length(),
                (SystemClock.elapsedRealtime()-j.start)/1000.0));
        if (automatic != null) {
            FolderWatch.Item item = automatic;
            File product = verified;
            verified = null; busy = true;
            worker.execute(() -> {
                String outcome;
                try { outcome = "已自动保存 · " + watch.saveChecked(item,product); }
                catch (Exception e) { outcome = "自动保存失败 · " + e.getMessage(); watch.recordFailure(item, outcome); }
                product.delete();
                final String result = outcome;
                main.post(() -> {
                    if (isDestroyed()) return;
                    automatic = null; busy = false; watch.note(result); updateControls();
                });
            });
        }
        updateControls();
    }
    private void fail(Job j,Exception ex) {
        if (!active(j)) return;
        transformer=null; job=null; busy=false; j.temp.delete();cleanInputs(j);
        Log.w(EXPORT_LOG, "failed attempts=" + j.attempt + " exception=" + ex.getClass().getSimpleName());
        status.setText("导出失败 · "+ex.getMessage()); watchFailed(ex.getMessage()); updateControls();
    }
    private void watchFailed(String reason) {
        if (automatic == null) return;
        FolderWatch.Item item = automatic; automatic = null;
        watch.recordFailure(item,reason);
        watch.note("自动任务未交付 · " + item.name + " · " + reason);
    }
    private void stopJob() {
        Job j = job; if(j == null) return;
        j.stopped.set(true); if(transformer!=null) transformer.cancel();
        transformer=null; job=null; busy=false; worker.execute(()->{j.temp.delete();cleanInputs(j);});
        if (automatic != null && !isFinishing() && !isDestroyed()) watchFailed("已取消");
        status.setText("已取消。"); updateControls();
    }
    private void clearVerified() { if (verified != null) { verified.delete(); verified=null; } }
    @Override protected void onResume() {
        super.onResume(); foreground = true;
        if (watch != null) watch.resume();
    }
    @Override protected void onPause() {
        foreground = false; if (watch != null) watch.pause();
        super.onPause();
    }
    @Override protected void onDestroy() {
        automatic = null;
        if (watch != null) watch.close();
        stopJob();
        if (verified != null) { File f = verified; verified = null; worker.execute(f::delete); }
        main.removeCallbacksAndMessages(null); worker.shutdown(); super.onDestroy();
    }
}
