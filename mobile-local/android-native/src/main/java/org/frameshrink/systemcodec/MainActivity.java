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
import org.json.JSONObject;

@UnstableApi
public final class MainActivity extends Activity {
    private static final String EXPORT_LOG = "FrameShrinkExport";
    private TextView selected, status;
    private EditText cap;
    private CheckBox npu;
    private Spinner operation, rotation, mirror, audioPolicy;
    private CheckBox cpu;
    private TextView cpuHint;
    private LinearLayout splitOptions, splitBySize, splitByTime, audioEncoderOptions;
    private Spinner splitMode, audioEncoder;
    private EditText partSize, partSeconds;
    private SplitFiles verifiedParts;
    private LinearLayout sizeOptions, speedOptions, turnOptions, advanced;
    private EditText factor;
    private CheckBox changePitch;
    private TextView description;
    private Button advancedButton;
    private boolean cpuReference;
    // Only enable by default after controlled target-device evidence warrants it.
    private static final boolean NPU_DEFAULT_ON = false;
    private Button pick, start, cancel, save, waiting;
    private CheckBox coolStart, chargingStart, resumeCpu;
    private CheckpointStore checkpoints;
    private PendingExport pending;
    private File pendingDir;
    private Button pickMerge;
    private LinearLayout mergePanel, mergeList;
    private CheckBox mergeThen;
    private final List<Uri> clips=new java.util.ArrayList<>();
    private final List<String> clipNames=new java.util.ArrayList<>();
    private Uri verifiedSource;
    private java.util.Set<String> protectedInputs=java.util.Collections.emptySet();
    private String exportName;
    private final java.util.Set<String> pendingKeys=new java.util.HashSet<>();
    private boolean selectingDestination;
    private ProgressBar bar;
    private Uri source;
    private String name = "";
    private long inputSize = -1;
    private File verified;
    private final Handler main = new Handler(Looper.getMainLooper());
    private static final ExecutorService worker = Executors.newSingleThreadExecutor();
    private Job job;
    private Transformer transformer;
    private boolean busy;
    private FolderWatch watch;
    private FolderWatch.Item automatic;
    private boolean foreground;
    private UpdatePanel updates;

    private static final class Job {
        final AtomicBoolean stopped = new AtomicBoolean();
        Uri source;
        final long cap, start = SystemClock.elapsedRealtime();
        final File temp;
        File editFile, audioFile, audioInput, checkpoint;
        final List<File> replacementAudio=new java.util.ArrayList<>();
        final java.util.Set<String> inputs=new java.util.HashSet<>();
        File merged;
        String mergedName;
        byte[] identity;
        final boolean resumeCpu;
        MkvJob mkv;
        SplitFiles parts;
        Runnable revoke;
        final int audioEncoder;
        NativeEngine nativeEngine,packetEngine;
        final int policy;
        final boolean cpu;
        AudioPolicy planned;
        long reserved;
        int audioRate;
        MediaCheck before;
        long inputBytes, analysisStart, roundStart, firstBytes;
        int bitrate, attempt;
        final boolean usePlanner;
        String backend = "off";
        long trialStartMs;
        Job(Uri src, long limit, File tmp, JSONObject settings) {
            source = src; cap = limit; temp = tmp;
            policy=settings.optInt("audio",AudioPolicy.COPY);
            resumeCpu=settings.optBoolean("resumeCpu");
            cpu=settings.optBoolean("cpu",false);
            audioEncoder=cpu&&policy!=AudioPolicy.COPY&&NativeEngine.INCLUDED?settings.optInt("audioEncoder",0):0;
            usePlanner=settings.optBoolean("npu",false)&&!cpu;
        }
        File encodingTarget(){return mkv==null?temp:mkv.encoded;}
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
        TextView title = text(layout, "帧度"); title.setTextSize(26);
        operation = choice(layout, "处理方式", "指定大小压缩", "仅变速", "旋转与镜像", "压缩并变速", "原码流拆分");
        description = text(layout, "");
        pick = button(layout,"选择原视频", v -> {
            Intent intent = new Intent(Intent.ACTION_OPEN_DOCUMENT).addCategory(Intent.CATEGORY_OPENABLE).setType("video/*")
                    .putExtra(Intent.EXTRA_MIME_TYPES,new String[]{"video/mp4","video/x-matroska","video/matroska","video/quicktime","video/x-m4v","video/webm"});
            startActivityForResult(intent,1);
        });
        pickMerge=button(layout,"合并视频…",v->{
            Intent intent=new Intent(Intent.ACTION_OPEN_DOCUMENT).addCategory(Intent.CATEGORY_OPENABLE)
                    .setType("video/*").putExtra(Intent.EXTRA_ALLOW_MULTIPLE,true);
            try{startActivityForResult(intent,5);}
            catch(RuntimeException e){status.setText("无法打开系统文件面板。");}
        });
        selected = text(layout,"尚未选择文件");
        mergePanel=group(layout);
        text(mergePanel,"同规格合并 · 按下列顺序复制原码流。规格不同会停止整组任务，请预留临时空间。");
        mergeList=group(mergePanel);
        mergeThen=new CheckBox(this);
        mergeThen.setText("合并后继续处理");
        mergePanel.addView(mergeThen);
        mergeThen.setOnCheckedChangeListener((v,on)->{if(!busy){clearVerified();updateControls();}});
        text(mergePanel,"部分播放器忽略时间戳，AAC 接缝可能有少量填充音频。组合任务不支持断点续作。");
        button(mergePanel,"退出合并",v->{if(!busy)clearMerge();});
        sizeOptions = group(layout);
        text(sizeOptions, "最终大小上限（MiB）");
        cap = new EditText(this); cap.setSingleLine(); cap.setText("8");
        cap.setInputType(InputType.TYPE_CLASS_NUMBER | InputType.TYPE_NUMBER_FLAG_DECIMAL); sizeOptions.addView(cap);
        cpuReference = getIntent().getBooleanExtra("frameshrink_cpu_reference", false);
        npu = new CheckBox(this);
        npu.setText(cpuReference ? "CPU 参考算法（实验对照）" : "NPU 辅助首轮码率（实验）");
        npu.setChecked(NPU_DEFAULT_ON && kirin980() && !cpuReference);
        sizeOptions.addView(npu);
        audioPolicy=choice(sizeOptions,"音频策略",AudioPolicy.LABELS);
        text(sizeOptions,"自动判断可能仅保留默认音轨。若要保留所有原始音频包，请用默认策略。");
        audioEncoderOptions=group(sizeOptions);
        audioEncoder=choice(audioEncoderOptions,"原生音频编码器","按策略降至 AAC","AAC","AC-3","E-AC-3","ALAC（MP4 / MOV）","FLAC（MP4）");
        text(audioEncoderOptions,"仅在所选策略要求音轨转码时生效。无损编码可能无法满足空间预算。");
        splitOptions=group(layout);
        splitMode=choice(splitOptions,"拆分方式","按大小","按时长","组合 · 先到为准");
        splitBySize=group(splitOptions);
        partSize=decimal(splitBySize,"每段大小（MiB）","256");
        splitByTime=group(splitOptions);
        partSeconds=decimal(splitByTime,"每段时长（秒）","60");
        cpu=new CheckBox(this);cpu.setText("CPU 软解软编");layout.addView(cpu);
        cpuHint=text(layout, NativeEngine.INCLUDED
                ? "指定大小时，CPU 模式使用内置 FFmpeg 处理 H.264、HEVC 和多音轨。软件编码可能较慢。"
                : "当前为 32 位进程。勾选后仅使用系统软件编解码器，缺少对应组件时会提示。");
        cpu.setOnCheckedChangeListener((view,checked)->updateControls());
        TextView profile=new TextView(this);
        profile.setVisibility(View.GONE);
        profile.setTextSize(15);
        profile.setContentDescription("编解码能力详情");
        button(layout,"查看本机音视频编解码能力",v->{
            if(profile.getVisibility()==View.VISIBLE){profile.setVisibility(View.GONE);return;}
            v.setEnabled(false);
            worker.execute(()->{
                String capabilities;
                try {capabilities=DeviceCodecs.report()+NativeEngine.report();}
                catch(RuntimeException e){capabilities="无法读取系统编解码器列表。";}
                String text=capabilities;
                main.post(()->{
                    if(isDestroyed()||isFinishing())return;
                    v.setEnabled(true);
                    profile.setText(text);
                    profile.setVisibility(View.VISIBLE);
                });
            });
        });
        layout.addView(profile);
        speedOptions = group(layout);
        text(speedOptions, "播放倍数");
        factor = new EditText(this); factor.setSingleLine(); factor.setText("2"); factor.setContentDescription("播放倍数"); speedOptions.addView(factor);
        advancedButton = button(speedOptions,"高级设置", v -> advanced.setVisibility(advanced.getVisibility()==View.VISIBLE ? View.GONE : View.VISIBLE));
        advanced = group(speedOptions); advanced.setVisibility(View.GONE);
        changePitch = new CheckBox(this); changePitch.setText("音高随倍速变化"); advanced.addView(changePitch);
        turnOptions = group(layout);
        rotation = choice(turnOptions, "顺时针旋转", "0°","90°","180°","270°");
        mirror = choice(turnOptions, "旋转后的镜像", "不镜像","左右镜像","上下镜像");
        LinearLayout power=group(layout);
        power.setVisibility(View.GONE);
        Button powerButton=new Button(this);
        powerButton.setText("电量、温控与断点续作");
        powerButton.setOnClickListener(v->power.setVisibility(power.getVisibility()==View.VISIBLE?View.GONE:View.VISIBLE));
        layout.addView(powerButton,layout.indexOfChild(power));
        coolStart=new CheckBox(this);
        coolStart.setText("电量低于 20% 且未充电，或系统严重过热时暂缓启动");
        chargingStart=new CheckBox(this);chargingStart.setText("仅在充电时启动任务");
        android.content.SharedPreferences energy=getSharedPreferences("energy",0);
        coolStart.setChecked(energy.getBoolean("thermal",true));
        chargingStart.setChecked(energy.getBoolean("charging",false));
        coolStart.setOnCheckedChangeListener((v,b1)->energy.edit().putBoolean("thermal",b1).apply());
        chargingStart.setOnCheckedChangeListener((v,b1)->energy.edit().putBoolean("charging",b1).apply());
        power.addView(coolStart);power.addView(chargingStart);
        checkpoints=new CheckpointStore(getNoBackupFilesDir());
        text(power,"原码流拆分自动保留已完成分段。中断后重新选择相同原片和设置即可续作。");
        resumeCpu=new CheckBox(this);
        resumeCpu.setText("长 MKV 压缩分段续作 · 硬件或 CPU（需额外成品空间）");
        resumeCpu.setChecked(energy.getBoolean("resumeCpu",false));
        resumeCpu.setOnCheckedChangeListener((v,b1)->energy.edit().putBoolean("resumeCpu",b1).apply());
        if(NativeEngine.INCLUDED)power.addView(resumeCpu);
        button(power,"清理中断任务的断点",v->new android.app.AlertDialog.Builder(this)
                .setMessage("删除所有中断任务的断点？待保存成品与原文件会保留。")
                .setNegativeButton("返回",null).setPositiveButton("删除断点",(dialog,which)->{
                    if(busy||selectingDestination){status.setText("请在当前任务结束后清理。");return;}
                    worker.execute(()->{
                        try{checkpoints.clear();main.post(()->{if(!busy)status.setText("已清理断点。");});}
                        catch(IOException e){main.post(()->{if(!busy)status.setText("断点清理失败。");});}
                    });
                }).show());
        text(power,"监视队列会等待条件恢复。系统温度状态变化时，新的压缩续作分段也会等待。");
        start = button(layout,"开始兼容导出",v -> begin());
        cancel = button(layout,"取消当前任务",v -> stopJob());
        bar = new ProgressBar(this,null,android.R.attr.progressBarStyleHorizontal); bar.setMax(100); layout.addView(bar);
        status = text(layout,"原片小于上限时按字节复制。");status.setContentDescription("处理进度");
        save = button(layout,"选择保存位置",v -> chooseDestination());
        pendingDir=new File(getNoBackupFilesDir(),"deliveries");
        waiting=button(layout,"待保存成品",v->showPending());
        refreshPending();
        watch = new FolderWatch(this, layout);
        updates = new UpdatePanel(this,layout);
        Intent offline = getPackageManager().getLaunchIntentForPackage("org.frameshrink.local");
        if (offline != null) button(layout, "打开本机离线编辑器",v->{if(!busy)startActivity(offline);});
        operation.setOnItemSelectedListener(new AdapterView.OnItemSelectedListener() {
            public void onNothingSelected(AdapterView<?> a) { }
            public void onItemSelected(AdapterView<?> a, View v, int p, long id) {
                if(!busy&&!selectingDestination){clearVerified();updateControls();}
            }
        });
        AdapterView.OnItemSelectedListener selectedOption=new AdapterView.OnItemSelectedListener() {
            public void onNothingSelected(AdapterView<?> a) { }
            public void onItemSelected(AdapterView<?> a, View v, int p, long id) { updateControls(); }
        };
        splitMode.setOnItemSelectedListener(selectedOption);
        audioPolicy.setOnItemSelectedListener(selectedOption);
        layout.setFocusableInTouchMode(true); layout.requestFocus();
        restoreControls();
        shared(getIntent());
        if(b!=null && b.getString("saving")!=null)for(PendingExport item:PendingExport.list(pendingDir))
            if(item.media.getName().equals(b.getString("saving"))) {
                try{restore(item);selectingDestination=true;}catch(IOException ignored){}
            }
        updateControls();
    }
    private void restoreControls() {
        android.content.SharedPreferences prefs = getSharedPreferences("manual-controls",0);
        Spinner[] options = {operation,rotation,mirror,audioPolicy,audioEncoder,splitMode};
        String[] keys = {"operation","rotation","mirror","audioPolicy","audioEncoder","splitMode"};
        for (int i=0;i<keys.length;i++) {
            int position=prefs.getInt(keys[i],0);
            if(position>=0 && position<options[i].getCount())options[i].setSelection(position);
        }
        cap.setText(prefs.getString("cap","8"));
        factor.setText(prefs.getString("factor","2"));
        partSize.setText(prefs.getString("partSize","256"));
        partSeconds.setText(prefs.getString("partSeconds","60"));
        changePitch.setChecked(prefs.getBoolean("pitch",false));
        cpu.setChecked(prefs.getBoolean("cpu",false));
        if(!cpuReference && kirin980())npu.setChecked(prefs.getBoolean("npu",NPU_DEFAULT_ON));
    }

    private void storeControls() {
        android.content.SharedPreferences.Editor prefs = getSharedPreferences("manual-controls",0).edit();
        prefs.putInt("operation",operation.getSelectedItemPosition())
            .putInt("rotation",rotation.getSelectedItemPosition())
            .putInt("mirror",mirror.getSelectedItemPosition())
            .putInt("audioPolicy",audioPolicy.getSelectedItemPosition())
            .putInt("audioEncoder",audioEncoder.getSelectedItemPosition())
            .putInt("splitMode",splitMode.getSelectedItemPosition())
            .putString("cap",cap.getText().toString())
            .putString("factor",factor.getText().toString())
            .putString("partSize",partSize.getText().toString())
            .putString("partSeconds",partSeconds.getText().toString())
            .putBoolean("pitch",changePitch.isChecked())
            .putBoolean("cpu",cpu.isChecked());
        if(!cpuReference && kirin980())prefs.putBoolean("npu",npu.isChecked());
        prefs.apply();
    }
    private EditText decimal(LinearLayout parent,String title,String value) {
        text(parent,title);
        EditText field=new EditText(this);
        field.setContentDescription(title);field.setSingleLine();field.setText(value);
        field.setInputType(InputType.TYPE_CLASS_NUMBER | InputType.TYPE_NUMBER_FLAG_DECIMAL);
        parent.addView(field);
        return field;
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
        boolean merging=!clips.isEmpty(), onlyMerge=merging&&!mergeThen.isChecked();
        int op=onlyMerge?-1:operation.getSelectedItemPosition();
        mergePanel.setVisibility(merging?View.VISIBLE:View.GONE);
        pickMerge.setEnabled(!busy);
        pickMerge.setText(merging?"继续添加视频…":"合并视频…");
        selected.setVisibility(merging?View.GONE:View.VISIBLE);
        pick.setVisibility(merging?View.GONE:View.VISIBLE);
        mergeThen.setEnabled(!busy);
        operation.setEnabled(!busy&&!onlyMerge);
        for(int i=0;i<mergeList.getChildCount();i++){
            View v=mergeList.getChildAt(i);
            if(v instanceof LinearLayout){
                LinearLayout row=(LinearLayout)v;
                for(int k=0;k<row.getChildCount();k++)row.getChildAt(k).setEnabled(!busy);
            }
        }
        sizeOptions.setVisibility(op==0||op==3?View.VISIBLE:View.GONE);
        speedOptions.setVisibility(op==1||op==3?View.VISIBLE:View.GONE);
        turnOptions.setVisibility(op==2?View.VISIBLE:View.GONE);
        cpu.setVisibility(op==2||op==4||onlyMerge?View.GONE:View.VISIBLE);
        cpuHint.setVisibility(cpu.getVisibility());
        splitOptions.setVisibility(op==4?View.VISIBLE:View.GONE);
        splitBySize.setVisibility(splitMode.getSelectedItemPosition()==1?View.GONE:View.VISIBLE);
        splitByTime.setVisibility(splitMode.getSelectedItemPosition()==0?View.GONE:View.VISIBLE);
        audioEncoderOptions.setVisibility(cpu.isChecked()&&NativeEngine.INCLUDED&&audioPolicy.getSelectedItemPosition()!=AudioPolicy.COPY?View.VISIBLE:View.GONE);
        for(View v:new View[]{rotation,mirror,factor,changePitch,advancedButton,audioPolicy,cpu,
                audioEncoder,splitMode,partSize,partSeconds})v.setEnabled(!busy);
        start.setText(merging?(onlyMerge?"开始合并":"合并并继续处理"):op==0?"开始兼容导出":op==4?"开始拆分":"开始导出");
        description.setText(onlyMerge?"仅合并，不执行其他处理。支持 MKV、MP4、M4V、MOV 或 WebM。":
                op==4?"按独立关键帧拆分 MKV、MP4、M4V、MOV 或 WebM，复制原码流。切点可能提前。完成后选择保存目录。":
                op==2?"修改 MP4、MOV 或 M4V 的显示方向标记。原视频、HDR、音轨、字幕和章节保留。显示效果取决于播放器。":
                op==1?"按原片播放速度变速。原视频包全部保留，AAC 跟随变速并默认保持音高。支持普通 MP4 / MOV / M4V 文本字幕及章节。64 位 CPU 模式支持多条 AAC。":
                op==3?"先变速，再压缩 H.264 或 HEVC。系统模式支持 MP4 单条 AAC，64 位 CPU 模式还支持 MOV / M4V 和多条 AAC。":
                cpu.isChecked()&&NativeEngine.INCLUDED?"H.264 或 HEVC。支持 MKV、MP4、MOV 和 M4V，保留原音轨。":
                "MKV 或 MP4，支持 H.264 和 HEVC。默认使用硬件编解码。MKV 保留多轨，MP4 支持一条 AAC。");
        pick.setEnabled(!busy); cap.setEnabled(!busy); start.setEnabled((merging?clips.size()>1:source!=null) && !busy);
        npu.setEnabled(!busy && !cpu.isChecked() && (kirin980() || cpuReference));
        cancel.setVisibility(job == null ? View.GONE : View.VISIBLE);
        bar.setVisibility(job == null ? View.GONE : View.VISIBLE);
        save.setVisibility(verified == null&&verifiedParts==null ? View.GONE : View.VISIBLE); save.setEnabled(!busy);
        save.setText(verifiedParts==null?"选择保存位置":"选择分段保存目录");
        waiting.setEnabled(!busy&&!selectingDestination);
        if(updates!=null)updates.refresh();
    }
    String startRestriction() {
        return PowerPolicy.reason(this,coolStart.isChecked(),chargingStart.isChecked());
    }
    @Override protected void onNewIntent(Intent intent) {
        super.onNewIntent(intent);
        if(!Intent.ACTION_SEND.equals(intent.getAction()))return;
        if (busy || selectingDestination) {
            Toast.makeText(this,"正在处理任务，请完成后再分享。",Toast.LENGTH_LONG).show();
            return;
        }
        shared(intent);
    }
    private void shared(Intent intent) {
        if(!Intent.ACTION_SEND.equals(intent.getAction()))return;
        try {
            Uri uri=Build.VERSION.SDK_INT>=33 ? intent.getParcelableExtra(Intent.EXTRA_STREAM,Uri.class) :
                    intent.getParcelableExtra(Intent.EXTRA_STREAM);
            if(uri==null && intent.getClipData()!=null && intent.getClipData().getItemCount()==1)
                uri=intent.getClipData().getItemAt(0).getUri();
            if(uri==null || !"content".equals(uri.getScheme()) ||
                    (intent.getFlags() & Intent.FLAG_GRANT_READ_URI_PERMISSION)==0)
                throw new IllegalArgumentException();
            selectSource(uri);
        } catch (RuntimeException e) { status.setText("无法读取分享的视频，请使用系统文件面板选择原片。"); }
    }
    private void selectSource(Uri uri) {
        if(!clips.isEmpty())clearMerge();
        source=uri;clearVerified();name="video.mp4";inputSize=-1;
        try (Cursor c = getContentResolver().query(uri,new String[]{OpenableColumns.DISPLAY_NAME,OpenableColumns.SIZE},null,null,null)) {
            if (c!=null && c.moveToFirst()) {
                if (!c.isNull(0))name=safeName(c.getString(0));
                if (!c.isNull(1))inputSize=c.getLong(1);
            }
        } catch (RuntimeException ignored) { }
        selected.setText(name);status.setText("已选择原片，请核对处理方式。");updateControls();
    }
    private void clearMerge(){
        clips.clear();clipNames.clear();mergeList.removeAllViews();
        mergeThen.setChecked(false);clearVerified();updateControls();
        status.setText(source==null?"请选择视频。":"已退出合并。");
    }
    private void addClips(Intent data) {
        List<Uri> added=new java.util.ArrayList<>();
        android.content.ClipData list=data.getClipData();
        if(list!=null)for(int i=0;i<list.getItemCount();i++)added.add(list.getItemAt(i).getUri());
        else if(data.getData()!=null)added.add(data.getData());
        List<String> names=new java.util.ArrayList<>();
        try{
            String ext=clips.isEmpty()?null:SplitFiles.extension(clipNames.get(0));
            for(Uri input:added){
                if(input==null||!"content".equals(input.getScheme()))throw new IOException("请选择系统文件面板中的视频。");
                try(Cursor c=getContentResolver().query(input,new String[]{OpenableColumns.DISPLAY_NAME},null,null,null)){
                    if(c==null||!c.moveToFirst()||c.isNull(0))throw new IOException("无法确认原片扩展名。");
                    String title=safeName(c.getString(0));
                    String next=SplitFiles.extension(title);
                    if(ext!=null&&!ext.equals(next))throw new IOException("封装扩展名不同，无法合并。");
                    names.add(title);ext=next;
                }
            }
        }catch(Exception e){status.setText("无法添加视频 · "+e.getMessage());return;}
        clips.addAll(added);clipNames.addAll(names);showClips();
    }
    private void showClips(){
        clearVerified();mergeList.removeAllViews();
        if(clips.isEmpty()){clearMerge();return;}
        for(int i=0;i<clips.size();i++){
            final int n=i;
            text(mergeList,(i+1)+" · "+clipNames.get(i));
            LinearLayout row=group(mergeList);row.setOrientation(LinearLayout.HORIZONTAL);
            if(i>0)button(row,"上移",v->moveClip(n,n-1)).setContentDescription("上移第"+(i+1)+"段");
            if(i+1<clips.size())button(row,"下移",v->moveClip(n,n+1)).setContentDescription("下移第"+(i+1)+"段");
            button(row,"移除",v->{if(!busy){clips.remove(n);clipNames.remove(n);showClips();}});
            for(int k=0;k<row.getChildCount();k++)
                row.getChildAt(k).setLayoutParams(new LinearLayout.LayoutParams(0,LinearLayout.LayoutParams.WRAP_CONTENT,1));
        }
        status.setText(clips.size()==1?"请再添加一段视频。":"已选择 "+clips.size()+" 段。开始后将逐段检查规格。");
        updateControls();
    }
    private void moveClip(int from,int to){
        if(busy)return;
        java.util.Collections.swap(clips,from,to);java.util.Collections.swap(clipNames,from,to);
        showClips();
    }
    private static String safeName(String title){
        title=title.replace('/','_').replace((char)92,'_').replaceAll("[\\p{Cntrl}]","_");
        return title.length()>180?title.substring(title.length()-180):title;
    }
    boolean hasPending(String key){return pendingKeys.contains(key);}
    private void refreshPending(){
        List<PendingExport> entries=PendingExport.list(pendingDir);
        pendingKeys.clear();
        for(PendingExport item:entries)if(!item.watchKey.isEmpty())pendingKeys.add(item.watchKey);
        waiting.setVisibility(entries.isEmpty()?View.GONE:View.VISIBLE);
        waiting.setText("待保存成品 · "+entries.size()+" 项（可重启后另存）");
    }
    private void restore(PendingExport item)throws IOException{
        clearVerified();
        pending=item;verifiedSource=Uri.parse(item.sourceUri);exportName=item.name;
        protectedInputs=item.sourceUris;
        if(item.count>0)verifiedParts=new SplitFiles(item);
        else verified=item.media;
    }
    private void showPending(){
        List<PendingExport> entries=PendingExport.list(pendingDir);
        String[] titles=new String[entries.size()];
        for(int i=0;i<entries.size();i++){
            PendingExport x=entries.get(i);
            titles[i]=safeName(x.name)+" · "+(x.count>0?x.count+" 段 · ":"")+
                    String.format(Locale.ROOT,"%.2f MiB",x.bytes/1048576d);
        }
        new android.app.AlertDialog.Builder(this).setTitle("已校验 · 待保存")
            .setItems(titles,(dlg,index)->{
                PendingExport entry=entries.get(index);
                new android.app.AlertDialog.Builder(this).setTitle(titles[index])
                    .setMessage("可直接选择新的保存位置，无需重新编码。另存成功后将清除本机暂存。")
                    .setPositiveButton("另存",(d,n)->{
                        if(busy || selectingDestination)return;
                        try {restore(entry);updateControls();chooseDestination();}
                        catch(IOException e){status.setText(e.getMessage());}
                    })
                    .setNeutralButton("放弃暂存",(d,n)->new android.app.AlertDialog.Builder(this)
                        .setMessage("确认删除这份待保存成品？原视频保留。")
                        .setNegativeButton("取消",null).setPositiveButton("删除",(d2,k)->{
                            if(busy || selectingDestination)return;
                            try {
                                if(pending!=null && pending.media.equals(entry.media))clearVerified();
                                entry.remove();refreshPending();updateControls();
                            } catch(IOException e){status.setText(e.getMessage());}
                        }).show())
                    .setNegativeButton("返回",null).show();
            }).setNegativeButton("关闭",null).show();
    }
    private void chooseDestination(){
        if(busy||selectingDestination||(verifiedParts==null&&verified==null))return;
        selectingDestination=true;
        try{
            if(verifiedParts!=null) {
                startActivityForResult(new Intent(Intent.ACTION_OPEN_DOCUMENT_TREE)
                        .addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION | Intent.FLAG_GRANT_WRITE_URI_PERMISSION),3);
            } else {
                String ext=verified.getName().substring(verified.getName().lastIndexOf('.')+1);
                Intent create=new Intent(Intent.ACTION_CREATE_DOCUMENT).addCategory(Intent.CATEGORY_OPENABLE)
                        .setType(SplitFiles.mime(ext)).putExtra(Intent.EXTRA_TITLE,
                        safeName(exportName).replaceFirst("(?i)[.](mp4|mkv|mov|m4v|webm)$","")+"_export."+ext);
                startActivityForResult(create,2);
            }
        }catch(RuntimeException e){selectingDestination=false;status.setText("无法打开系统保存面板。");}
    }
    @Override protected void onSaveInstanceState(Bundle out){
        super.onSaveInstanceState(out);
        if(selectingDestination&&pending!=null)out.putString("saving",pending.media.getName());
    }
    @Override protected void onActivityResult(int code,int result,Intent data) {
        super.onActivityResult(code,result,data);
        if(updates!=null && updates.returned(code))return;
        if(watch!=null && watch.receiveTree(code,result,data))return;
        if(code==2||code==3){selectingDestination=false;updateControls();}
        if(code==5&&!busy&&result==RESULT_OK&&data!=null){addClips(data);return;}
        if(result!=RESULT_OK||data==null||data.getData()==null)return;
        Uri uri=data.getData();
        if(!"content".equals(uri.getScheme()))return;
        if(code==1&&!busy){selectSource(uri);return;}
        if(busy||!(code==2&&verified!=null || code==3&&verifiedParts!=null))return;
        if(uri.equals(verifiedSource) || uri.equals(source) || protectedInputs.contains(uri.toString())){
            status.setText("请选择另一个文件，原片和成品不能共用目标。");return;
        }
        final PendingExport item=pending;
        final File ready=verified;
        final SplitFiles parts=verifiedParts;
        final String original=safeName(exportName);
        busy=true;updateControls();
        worker.execute(()->{
            String message;
            try{
                if(parts!=null && item!=null)item.check();
                if(parts!=null){
                    String output=parts.save(getContentResolver(),uri,original,
                            count->main.post(()->{if(!isDestroyed())status.setText("已保存并回读 "+count+" 段…");}));
                    message="已保存全部分段 · "+output;
                }else{
                    java.security.MessageDigest hash=PendingExport.sha();
                    try(InputStream in=new java.security.DigestInputStream(new FileInputStream(ready),hash);
                        OutputStream out=getContentResolver().openOutputStream(uri,"wt")){
                        if(out==null||copy(in,out,()->false)!=ready.length() )
                            throw new IOException("保存长度或内容不一致。");
                    }
                    byte[] expected=hash.digest();
                    if(item!=null&&!item.matches(expected))throw new IOException("待保存文件内容改变，无法交付。");
                    try(InputStream back=getContentResolver().openInputStream(uri)){
                        if(back==null||!java.util.Arrays.equals(expected,PendingExport.digest(back,()->false)))
                            throw new IOException("保存后回读校验失败。");
                    }
                    message="已保存 "+ready.length()+" 字节。";
                }
                if(item!=null){watch.completeManual(item);item.remove();}
                final String done=message;
                main.post(()->{if(!isDestroyed()){clearVerified();refreshPending();saved(done);}});
            } catch(Exception e){main.post(()->saved("保存失败，请选择其他位置重试。"+e.getMessage()));}
        });
    }
    private void saved(String message) {
        if (isDestroyed())return;
        busy=false;
        String current=status.getText().toString();
        int failure=current.indexOf("\n保存失败");
        if(failure>=0)status.setText(current.substring(0,failure));
        status.append("\n"+message);
        updateControls();
    }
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
        if (op == 4) throw new IOException("请手动开始拆分，文件夹监视暂不支持多段输出。");
        if (op == 0 || op == 3) capBytes(cap.getText().toString());
        if (op == 1 || op == 3) Mp4Edit.Rate.parse(factor.getText().toString());
        return new JSONObject().put("op", op).put("limit", cap.getText().toString())
                .put("factor", factor.getText().toString()).put("angle", rotation.getSelectedItemPosition()*90)
                .put("mirror", mirror.getSelectedItemPosition()).put("pitch", changePitch.isChecked())
                .put("resumeCpu",resumeCpu.isChecked()).put("audio",audioPolicy.getSelectedItemPosition()).put("cpu",cpu.isChecked())
                .put("audioEncoder",audioEncoder.getSelectedItemPosition()).put("npu", npu.isChecked());
    }
    boolean updateReady() {
        return foreground && !busy && job==null && automatic==null && !selectingDestination &&
                (pending!=null || (verified==null && verifiedParts==null)) &&
                !ExportService.processing() && (updates==null || !updates.waiting()) && !isFinishing() && !isDestroyed();
    }
    boolean watchReady() { return foreground && (updates==null || !updates.waiting()) && !busy && clips.isEmpty() && !selectingDestination && automatic == null && verified == null && verifiedParts == null && !isDestroyed(); }
    boolean watchConfigurable() { return !busy && automatic == null && !isDestroyed(); }
    void beginWatched(FolderWatch.Item entry, JSONObject preset) {
        if (!watchReady()) return;
        automatic = entry;
        begin(entry.uri, entry.size, preset);
    }
    private void begin() {
        if (busy || selectingDestination || (clips.isEmpty()&&source==null) || updates.waiting()) return;
        storeControls();
        String reason=startRestriction();
        if(!reason.isEmpty()){status.setText(reason+"。可在电量与温控中修改启动条件。");return;}
        if(!clips.isEmpty()){beginMerge();return;}
        if (operation.getSelectedItemPosition()==4) {beginSplit();return;}
        try { begin(source, inputSize, watchPreset()); }
        catch(Exception e) { status.setText("请输入有效的大小或倍速。"); }
    }
    private void keepRunning(Job j) {
        j.revoke=()->{
            if(!active(j))return;
            stopJob();status.setText("导出失败 · 系统已结束后台任务，请返回前台重试。");
        };
        if (!ExportService.begin(this,j.revoke)) {
            j.revoke=null;
            Toast.makeText(this,"无法申请后台处理，请保持前台。",Toast.LENGTH_LONG).show();
        }
    }
    private void beginMerge(){
        if(!NativeEngine.INCLUDED){status.setText("原码流合并需要 64 位设备。");return;}
        if(clips.size()<2){status.setText("请至少选择两段视频。");return;}
        final int op=mergeThen.isChecked()?operation.getSelectedItemPosition():-1;
        final String ext;
        final long limit,us;
        final JSONObject settings;
        final Mp4Edit.Rate speed;
        final List<Uri> inputs=new java.util.ArrayList<>(clips);
        try{
            ext=SplitFiles.extension(clipNames.get(0));
            int mode=splitMode.getSelectedItemPosition();
            limit=op==4&&mode!=1?capBytes(partSize.getText().toString()):0;
            us=op==4&&mode!=0?SplitFiles.durationUs(partSeconds.getText().toString()):0;
            settings=op<0||op==4?new JSONObject():watchPreset().put("resumeCpu",false);
            if(op>=0&&op!=4)checkMode(ext,op,settings);
            long bytes=op==0||op==3?capBytes(settings.getString("limit")):Long.MAX_VALUE;
            speed=op==1||op==3?Mp4Edit.Rate.parse(settings.getString("factor")):new Mp4Edit.Rate(1,1);
            File cache=CheckpointStore.cache(getCacheDir());
            File merged=new File(cache,"fs-merged-"+java.util.UUID.randomUUID()+"."+ext);
            clearVerified();
            job=new Job(Uri.fromFile(merged),bytes,File.createTempFile("fs-result-","."+ext,cache),settings);
            job.merged=merged;
            job.mergedName=clipNames.get(0).replaceFirst("(?i)[.](mp4|mkv|mov|m4v|webm)$","")+"_merged."+ext;
            for(Uri input:inputs)job.inputs.add(input.toString());
        }catch(Exception e){status.setText("无法启动合并 · 请核对参数。"+e.getMessage());return;}
        Job j=job;busy=true;keepRunning(j);updateControls();
        status.setText("读取合并素材…");bar.setIndeterminate(true);
        worker.execute(()->{
            try{
                File dir=java.nio.file.Files.createTempDirectory(j.temp.getParentFile().toPath(),"fs-clips-").toFile();
                try{
                    String[] paths=new String[inputs.size()];
                    for(int i=0;i<paths.length;i++){
                        if(j.stopped.get())throw new IOException("已取消。");
                        report(j,"读取合并素材 · "+(i+1)+" / "+paths.length);
                        File clip=new File(dir,i+"."+ext);
                        try(InputStream in=getContentResolver().openInputStream(inputs.get(i));
                            OutputStream out=new FileOutputStream(clip)){
                            if(copy(in,out,j.stopped::get)==0)throw new IOException("第 "+(i+1)+" 段为空。");
                        }
                        paths[i]=clip.getAbsolutePath();
                    }
                    NativeSplit.merge(paths,j.merged,j.stopped::get,p->main.post(()->{
                        if(!active(j))return;
                        bar.setIndeterminate(false);bar.setProgress(p);status.setText("规格检查与原码流合并 · "+p+"%");
                    }));
                }finally{CheckpointStore.removeTree(dir);}
                if(j.stopped.get())return;
                if(op<0){
                    java.nio.file.Files.move(j.merged.toPath(),j.temp.toPath(),java.nio.file.StandardCopyOption.REPLACE_EXISTING);
                    main.post(()->finish(j,"原码流合并完成 · "+inputs.size()+" 段"));return;
                }
                main.post(()->{
                    if(!active(j))return;
                    if(op==4)runSplit(j,ext,limit,us);
                    else if(op==0)startCompression(j,j.merged.length(),false);
                    else startEdit(j,op,speed,settings.optInt("angle"),settings.optInt("mirror"),settings.optBoolean("pitch"));
                });
            }catch(Exception e){main.post(()->fail(j,e));}
        });
    }
    private void beginSplit() {
        if (!NativeEngine.INCLUDED) {status.setText("原码流拆分需要 64 位设备。");return;}
        final long limit,us;
        final String ext;
        try {
            int mode=splitMode.getSelectedItemPosition();
            limit=mode==1?0:capBytes(partSize.getText().toString());
            us=mode==0?0:SplitFiles.durationUs(partSeconds.getText().toString());
            ext=SplitFiles.extension(name);
            clearVerified();
            job=new Job(source,Long.MAX_VALUE,File.createTempFile("fs-split-","."+ext,CheckpointStore.cache(getCacheDir())),new JSONObject());
        } catch(Exception e){status.setText("导出失败 · 请核对封装、每段大小或时长。");return;}
        Job j=job;busy=true;keepRunning(j);updateControls();
        runSplit(j,ext,limit,us);
    }
    private void runSplit(Job j,String ext,long limit,long us){
        status.setText("读取原片，准备拆分…");bar.setIndeterminate(true);
        worker.execute(()->{
            try {
                if(j.merged==null){
                    if(readSource(j,j.temp,true)==0)throw new IOException("原文件为空。");
                    j.checkpoint=checkpoints.open(j.identity,"split-1:"+ext+":"+limit+":"+us);
                }
                j.parts=new SplitFiles(j.temp.getParentFile(),ext);
                int count=j.parts.create(j.merged==null?j.temp:j.merged,j.checkpoint,limit,us,j.stopped::get,
                        p->main.post(()->{
                            if(!active(j))return;
                            bar.setIndeterminate(false);bar.setProgress(p);status.setText("原码流拆分与校验 · "+p+"%");
                        }));
                j.temp.delete();
                main.post(()->finishReady(j,"",count));
            } catch(Exception e){main.post(()->fail(j,e));}
              catch(LinkageError e){main.post(()->fail(j,new IOException("无法加载原生拆分引擎。")));}
        });
    }
    private long readSource(Job j,File target,boolean identify)throws IOException{
        if(j.merged!=null&&!identify){
            java.nio.file.Files.move(j.merged.toPath(),target.toPath(),java.nio.file.StandardCopyOption.REPLACE_EXISTING);
            return target.length();
        }
        try(InputStream in=getContentResolver().openInputStream(j.source);
            OutputStream out=new FileOutputStream(target)){
            if(in==null)throw new IOException("无法打开视频。");
            if(!identify)return copy(in,out,j.stopped::get);
            java.security.MessageDigest sha=PendingExport.sha();
            long size=copy(new java.security.DigestInputStream(in,sha),out,j.stopped::get);
            j.identity=sha.digest();
            return size;
        }
    }
    private static void checkMode(String extension,int op,JSONObject settings)throws IOException{
        boolean mkv=extension.equals("mkv");
        boolean iso=extension.equals("mov")||extension.equals("m4v");
        if(!mkv&&!extension.equals("mp4")&&!(iso&&(op==2||op==1||settings.optBoolean("cpu")&&NativeEngine.INCLUDED)))
            throw new IOException("此操作不支持当前封装。MOV 和 M4V 指定大小请勾选 CPU。");
        if(mkv&&op!=0)throw new IOException("MKV 目前仅支持合并、指定大小压缩或拆分。");
    }
    private void begin(Uri input, long reportedBytes, JSONObject settings) {
        final boolean automated = automatic != null;
        try {
            int op=settings.getInt("op");
            long bytes = (op==0||op==3)?capBytes(settings.getString("limit")):Long.MAX_VALUE;
            Mp4Edit.Rate speed=(op==1||op==3)?Mp4Edit.Rate.parse(settings.getString("factor")):new Mp4Edit.Rate(1,1);
            String sourceName=automated?automatic.name:name;
            String extension=SplitFiles.extension(sourceName);
            checkMode(extension,op,settings);
            clearVerified(); job = new Job(input,bytes,File.createTempFile("fs-native-","."+extension, CheckpointStore.cache(getCacheDir())),settings);
            keepRunning(job);
            if(op!=0) {
                startEdit(job,op,speed,settings.getInt("angle"),settings.getInt("mirror"),settings.getBoolean("pitch"));
                return;
            }
        } catch (Exception e) { status.setText("无法启动任务：" + e.getMessage()); watchFailed(e.getMessage()); return; }
        startCompression(job,reportedBytes,automated);
    }
    private void startCompression(Job j,long reportedBytes,boolean automated){
        busy = true; updateControls();
        Log.i(EXPORT_LOG, "job_start npu_requested=" + (j.usePlanner && !cpuReference)
                + " cpu_reference=" + (j.usePlanner && cpuReference) + " cap_bytes=" + j.cap);
        status.setText("读取轨道与音频体积…"); bar.setIndeterminate(true);
        worker.execute(() -> {
            try {
                j.inputBytes = reportedBytes;
                if(j.temp.getName().endsWith(".mkv")) {
                    j.mkv=new MkvJob(CheckpointStore.cache(getCacheDir()),j.cpu,j.stopped::get);
                    boolean identify=j.resumeCpu&&NativeEngine.INCLUDED;
                    if(j.mkv.readDirect(getContentResolver(),j.source,j.cap,reportedBytes)){
                        report(j,"只读访问原片 · 省去 MKV 临时副本");
                        if(identify)try(InputStream stream=new FileInputStream(j.mkv.source)){
                            j.identity=PendingExport.digest(stream,j.stopped::get);
                        }
                    }else j.inputBytes=readSource(j,j.mkv.source,identify);
                    if(j.inputBytes==0)throw new IOException("原文件为空。");
                    if(j.inputBytes<j.cap) {
                        java.nio.file.Files.move(j.mkv.source.toPath(),j.temp.toPath(),java.nio.file.StandardCopyOption.REPLACE_EXISTING);
                        main.post(()->finish(j,"原片已低于上限，按字节复制"));return;
                    }
                    j.mkv.extract();
                    j.source=Uri.fromFile(j.mkv.video);
                    j.before=MediaCheck.inspect(j.mkv.video,j.stopped::get);
                    prepareCompression(j);
                    return;
                }
                boolean nativeMovie=j.cpu&&NativeEngine.INCLUDED;
                if (nativeMovie || j.inputBytes < 0 || j.inputBytes < j.cap) {
                    // Providers can omit or misreport size; count the actual stream before accepting it.
                    j.inputBytes=readSource(j,j.temp,false);
                    if (j.inputBytes == 0) throw new IOException("原文件为空。");
                    if (automated && j.inputBytes < j.cap) new Mp4Edit(j.temp);
                    if (j.inputBytes < j.cap) { main.post(() -> finish(j,"原片已低于上限，按字节复制")); return; }
                }
                if(nativeMovie) {
                    j.editFile=File.createTempFile("fs-native-movie-",".mp4",CheckpointStore.cache(getCacheDir()));
                    java.nio.file.Files.move(j.temp.toPath(),j.editFile.toPath(),java.nio.file.StandardCopyOption.REPLACE_EXISTING);
                    encodeMovie(j); return;
                }
                j.before = MediaCheck.inspect(this,j.source,j.stopped::get);
                prepareCompression(j);
            } catch(Exception e) { main.post(() -> fail(j,e)); }
        });
    }
    private void report(Job j,String text) {
        main.post(()->{if(active(j))status.setText(text);});
    }
    private void encodeMovie(Job j)throws IOException{
        j.nativeEngine=new NativeEngine();
        j.backend="ffmpeg_cpu";
        j.analysisStart=SystemClock.elapsedRealtime();
        NativeMovie movie=new NativeMovie(j.editFile,j.temp,j.nativeEngine,j.stopped::get,j.cap,j.policy,j.audioEncoder);
        j.bitrate=movie.bitrate;
        logPlan(j,j.bitrate,0);
        String result=movie.run(msg->report(j,msg),frames->main.post(()->{
            if(!active(j))return;
            bar.setIndeterminate(false);
            bar.setProgress((int)Math.min(99,frames*100L/movie.frames()));
            status.setText("FFmpeg · "+movie.label+" · 第 "+movie.attempt+" 轮\n"+frames+" / "+movie.frames()+" 帧");
        }));
        j.attempt=movie.attempt;
        j.firstBytes=movie.firstBytes;
        main.post(()->finish(j,result));
    }
    private void prepareCompression(Job j)throws IOException {
        if (NativeEngine.INCLUDED && j.cpu && j.mkv != null) {
            j.nativeEngine = new NativeEngine();
            j.backend = "ffmpeg_cpu";
        } else DeviceCodecs.requireVideo(j.before,j.cpu);
        if(j.mkv!=null){
            j.mkv.prepare(j.policy,j.cap,j.nativeEngine,j.audioEncoder,j.before.durationUs,msg->report(j,msg));
            j.reserved=j.mkv.reserved();
        }
        else {
            j.planned=new AudioPolicy(j.policy,j.before.audioBytes,j.inputBytes,j.cap,4096);
            j.reserved=4096+Math.min(j.before.audioBytes,j.planned.budget);
            if(j.before.audioBytes>j.planned.budget) {
                DeviceCodecs.requireAac(j.before.sampleRate,j.before.channels,j.cpu);
                j.audioRate=AudioPolicy.bitrate(j.planned.budget,j.before.durationUs,j.before.sampleRate,j.before.channels);
            }
        }
        // Repeated MediaCodec startup on the Mate 20 Pro spent ~3% above
        // the requested AVC payload. Keep a further 0.8% for mux overhead.
        boolean kirinClips=kirin980()&&!j.cpu&&j.mkv!=null&&j.identity!=null&&
                j.before.durationUs>=120_000_000L&&"video/avc".equals(j.before.videoMime);
        double videoBudget=Math.floor((j.cap-j.reserved)*(kirinClips?.962:.978));
        j.bitrate=j.nativeEngine!=null?NativeEngine.bitrate(j.cap-j.reserved,j.before.durationUs):
                (int)Math.min(Integer.MAX_VALUE,Math.floor(videoBudget*8000000d/j.before.durationUs));
        if(j.bitrate<8000)throw new IOException("保留音轨后视频空间不足。");
        prepareFirstRound(j);
    }
    private void startEdit(Job j,int op,Mp4Edit.Rate speed,int degrees,int mirrorMode,boolean pitch) {
        busy=true;updateControls();bar.setIndeterminate(true);status.setText("读取原片，准备本机处理…");
        worker.execute(()->{
            try {
                if(readSource(j,j.temp,false)<=0)throw new IOException("原片为空。");
                Mp4Edit movie=new Mp4Edit(j.temp);
                if(op==2){
                    movie.orient(degrees,mirrorMode);
                    main.post(()->finish(j,"显示矩阵校验通过，原媒体轨道原样复制"));return;
                }
                boolean nativeAudio=j.cpu&&NativeEngine.INCLUDED;
                boolean audio=movie.prepare(speed,j.stopped::get,nativeAudio);
                if(audio && (speed.value()<0.1 || speed.value()>8))throw new IOException("系统音频处理支持 0.1 至 8 倍。");
                if(audio&&nativeAudio){
                    report(j,"FFmpeg · 同步变速 "+movie.audio.size()+" 条音轨");
                    j.nativeEngine=new NativeEngine();
                    NativeAudio.retime(j.nativeEngine,j.temp,movie.audio.size(),speed,pitch,j.replacementAudio,j.stopped::get);
                    completeEdit(j,movie,speed,op==3);
                }else if(audio) {
                    MediaCheck.requireEditableAac(j.temp,j.cpu);
                    if(movie.hasDelayedAudio()){
                        j.audioInput=File.createTempFile("fs-native-aac-input-",".mp4",CheckpointStore.cache(getCacheDir()));
                        movie.writeUndelayedAudio(j.audioInput,j.stopped::get);
                    }
                    j.audioFile=File.createTempFile("fs-native-audio-",".mp4",CheckpointStore.cache(getCacheDir()));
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
            Transformer.Builder builder=new Transformer.Builder(this).setAudioMimeType(MimeTypes.AUDIO_AAC);
            DeviceCodecs.configure(this,builder,j.cpu,null,0,null);
            transformer=builder.addListener(new Transformer.Listener(){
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
        if(j.audioFile!=null)j.replacementAudio.add(j.audioFile);
        movie.retime(speed,j.replacementAudio,j.stopped::get);
        for(File item:j.replacementAudio)item.delete();
        j.replacementAudio.clear();
        if(!compress || j.temp.length()<j.cap){main.post(()->finish(j,"变速时间轴已校验，保留原视频包"));return;}
        if(!movie.plainAvForCompression())throw new IOException("系统兼容压缩不能保留额外轨道或章节，请使用仅变速。");
        j.editFile=File.createTempFile("fs-native-retimed-",".mp4",CheckpointStore.cache(getCacheDir()));
        if(!j.temp.renameTo(j.editFile))throw new IOException("无法暂存变速文件。");
        j.source=Uri.fromFile(j.editFile);
        if(j.cpu && NativeEngine.INCLUDED){encodeMovie(j);return;}
        j.before=MediaCheck.inspect(j.editFile,j.stopped::get);
        j.inputBytes=j.editFile.length();
        prepareCompression(j);
    }
    private static void cleanInputs(Job j){if(j.parts!=null)j.parts.clear();cleanSingleInputs(j);}
    private static void cleanSingleInputs(Job j){
        for(File item:j.replacementAudio)item.delete();
        if(j.mkv!=null)j.mkv.close();
        if(j.editFile!=null)j.editFile.delete();
        if(j.audioFile!=null)j.audioFile.delete();
        if(j.audioInput!=null)j.audioInput.delete();
        if(j.merged!=null)j.merged.delete();
    }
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
            File target=j.encodingTarget();
            if (target.exists() && !target.delete()) throw new IOException("无法创建编码目标。");
            bar.setIndeterminate(false); bar.setProgress(0);
            if (trial) {
                status.setText("试编 10 秒样片以校准首轮码率…");
            } else {
                j.attempt++; j.roundStart = SystemClock.elapsedRealtime();
                Log.i(EXPORT_LOG, "encoding attempt=" + j.attempt + " bitrate=" + j.bitrate);
                String encoder = j.nativeEngine == null ? "系统编码" : "FFmpeg · CPU";
                status.setText(encoder + " · 第 " + j.attempt + " 轮 · " + j.bitrate/1000 + " kb/s · " + j.backend);
            }
            if (j.nativeEngine != null) {
                if (trial || !j.cpu || j.mkv == null) throw new IOException("原生编码任务配置无效。");
                encodeNative(j);
                return;
            }
            // VBR on Android may enforce a quality floor that ignores a small byte budget.
            // Prefer CBR only when a preferred encoder advertises it for this MIME type.
            VideoEncoderSettings.Builder requested = new VideoEncoderSettings.Builder().setBitrate(j.bitrate).setMaxBFrames(0);
            String mime=j.before.videoMime;
            List<MediaCodecInfo> encoders = DeviceCodecs.videoEncoders(mime,j.cpu,j.before);
            if (!encoders.isEmpty() && encoders.get(0).getCapabilitiesForType(mime)
                    .getEncoderCapabilities().isBitrateModeSupported(MediaCodecInfo.EncoderCapabilities.BITRATE_MODE_CBR))
                requested.setBitrateMode(MediaCodecInfo.EncoderCapabilities.BITRATE_MODE_CBR);
            VideoEncoderSettings settings = requested.build();
            if(!trial && !j.cpu && j.identity!=null && j.mkv!=null && j.before.durationUs>=120_000_000L){
                encodeHardwareParts(j,settings);
                return;
            }
            Transformer.Builder builder = new Transformer.Builder(this).setVideoMimeType(mime);
            if(j.audioRate>0)builder.setAudioMimeType(MimeTypes.AUDIO_AAC);
            DeviceCodecs.configure(this,builder,j.cpu,settings,j.audioRate,j.before);
            transformer = builder
                    .addListener(new Transformer.Listener() {
                        @Override public void onCompleted(Composition comp,ExportResult result) {
                            if (!active(j)) return;
                            transformer=null;
                            if (trial) {
                                worker.execute(() -> {
                                    try {
                                        if (result.videoEncoderName == null) throw new IOException("样片未重新编码");
                                        int base = j.bitrate;
                                        j.bitrate = NpuPlanner.calibratedRate(target, base, j.stopped::get);
                                        Log.i(EXPORT_LOG, "trial_encoder=" + result.videoEncoderName);
                                        logPlan(j, base, NpuPlanner.WINDOWS * 2);
                                        main.post(() -> encode(j, false));
                                    } catch (Exception e) { main.post(() -> trialFailed(j, e)); }
                                });
                                return;
                            }
                            status.setText("核对帧数、规格和原音轨…");
                            final String actual = codecLabel(result.videoEncoderName);
                            worker.execute(() -> {
                                try {
                                    if ((result.audioEncoderName!=null)!=(j.audioRate>0) || result.videoEncoderName == null)
                                        throw new IOException("系统未采用要求的视频或音频处理路径。");
                                    DeviceCodecs.checkUsed(result.videoEncoderName,j.cpu);
                                    if(j.audioRate>0)DeviceCodecs.checkUsed(result.audioEncoderName,j.cpu);
                                    MediaCheck after=MediaCheck.inspect(target,j.stopped::get);
                                    if(!j.cpu&&j.before.videoCount!=after.videoCount)
                                        throw new IOException("硬件编解码后帧数改变 "+j.before.videoCount+" → "+after.videoCount+"，已停止交付。可勾选 CPU 软解软编后再试。");
                                    j.before.verify(after,j.audioRate>0,j.mkv!=null);
                                    if(j.mkv!=null)j.mkv.remux(j.temp,msg->report(j,msg));
                                    main.post(()->checkSize(j,actual,after));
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
            transformer.start(item.build(),target.toString()); updateProgress(j, transformer);
        } catch(Exception e) { if (trial) trialFailed(j, e); else fail(j,e); }
    }
    private void awaitPower(Job j)throws IOException{
        android.content.SharedPreferences settings=getSharedPreferences("energy",0);
        String previous="";
        while(!j.stopped.get()){
            String reason=PowerPolicy.reason(this,settings.getBoolean("thermal",true),settings.getBoolean("charging",false));
            if(reason.isEmpty())return;
            if(!previous.equals(reason)){report(j,"已保留断点 · "+reason);previous=reason;}
            SystemClock.sleep(1000);
        }
        throw new IOException("已取消。");
    }
    // Media3 requires start/cancel on its application looper. Only the worker
    // waits, checking cancellation even if a revoked export never calls back.
    private String hardwareClip(Job j,VideoEncoderSettings settings,long from,long to,int n,int total,File out)
            throws IOException{
        java.util.concurrent.CompletableFuture<String> done=new java.util.concurrent.CompletableFuture<>();
        main.post(()->{
            if(!active(j))return;
            try{
                status.setText("硬件续作 · 分段 "+n+" / "+total+" · 第 "+j.attempt+" 轮");
                Transformer.Builder builder=new Transformer.Builder(this).setVideoMimeType(j.before.videoMime);
                DeviceCodecs.configure(this,builder,false,settings,0,j.before);
                transformer=builder.addListener(new Transformer.Listener(){
                    @Override public void onCompleted(Composition comp,ExportResult result){
                        if(!active(j))return;
                        transformer=null;
                        if(result.videoEncoderName==null || result.audioEncoderName!=null)
                            done.completeExceptionally(new IOException("分段未采用指定硬件视频编码器。"));
                        else done.complete(result.videoEncoderName);
                    }
                    @Override public void onError(Composition comp,ExportResult result,ExportException e){
                        if(!active(j))return;
                        transformer=null;done.completeExceptionally(e);
                    }
                }).build();
                MediaItem.ClippingConfiguration.Builder range=new MediaItem.ClippingConfiguration.Builder()
                        .setStartPositionUs(from);
                if(to>=0)range.setEndPositionUs(to);
                MediaItem item=new MediaItem.Builder().setUri(j.source).setClippingConfiguration(range.build()).build();
                transformer.start(item,out.getAbsolutePath());
            }catch(Exception e){transformer=null;done.completeExceptionally(e);}
        });
        while(!j.stopped.get()){
            try{return done.get(250,java.util.concurrent.TimeUnit.MILLISECONDS);}
            catch(java.util.concurrent.TimeoutException ignored){}
            catch(InterruptedException e){Thread.currentThread().interrupt();throw new IOException("已中断。",e);}
            catch(java.util.concurrent.ExecutionException e){throw new IOException("分段编码失败 · "+e.getCause().getMessage(),e);}
        }
        throw new IOException("已取消。");
    }

    private void encodeHardwareParts(Job j,VideoEncoderSettings settings){
        j.packetEngine=new NativeEngine();
        worker.execute(()->{
            try{
                String key="mkv-hw-1:"+j.cap+":"+j.policy+":"+Build.FINGERPRINT+":"+NativeEngine.load();
                j.checkpoint=checkpoints.open(j.identity,key);
                File parts=new File(j.checkpoint,"rate-"+j.bitrate);
                java.nio.file.Files.createDirectories(parts.toPath());
                java.util.concurrent.atomic.AtomicReference<String> name=new java.util.concurrent.atomic.AtomicReference<>();
                SegmentEncoder encoder=new SegmentEncoder(parts,j.mkv.video,j.mkv.encoded,j.stopped::get,
                        frames->main.post(()->{
                            if(!active(j))return;
                            bar.setProgress((int)Math.min(99,frames*100L/j.before.videoCount));
                            status.setText("已核验 "+frames+" / "+j.before.videoCount+" 帧");
                        }),
                        (command,listener)->j.packetEngine.execute(parts,command.toArray(new String[0]),j.stopped::get,listener));
                encoder.hardware((from,to,n,total,out)->{
                    String used=hardwareClip(j,settings,from,to,n,total,out);
                    DeviceCodecs.checkUsed(used,false);
                    String last=name.getAndSet(used);
                    if(last!=null&&!last.equals(used))throw new IOException("分段硬件编码器不一致。");
                    Log.i(EXPORT_LOG,"hardware_segment="+n+"/"+total+" encoder="+used);
                },()->awaitPower(j));
                MediaCheck after=MediaCheck.inspect(j.mkv.encoded,j.stopped::get);
                j.before.verify(after,false,true);
                j.mkv.remux(j.temp,msg->report(j,msg));
                String label=name.get()==null?"硬件断点复用":codecLabel(name.get());
                main.post(()->checkSize(j,label,after));
            }catch(Exception e){main.post(()->fail(j,e));}
        });
    }

    private void encodeNative(Job j) {
        int attempt = j.attempt;
        String codec = "video/hevc".equals(j.before.videoMime)?"libx265":"libx264";
        String heading = "FFmpeg · CPU · " + codec + " · 第 " + attempt + " 轮";
        status.setText(heading);
        worker.execute(() -> {
            try {
                File parts=null;
                if(j.resumeCpu && j.identity!=null && j.before.durationUs>=120_000_000L){
                    j.checkpoint=checkpoints.open(j.identity,"mkv-cpu-1:"+j.cap+":"+j.policy+":"+j.audioEncoder+
                            ":"+NativeEngine.load()+":"+android.os.Build.SUPPORTED_ABIS[0]);
                    parts=new File(j.checkpoint,"rate-"+j.bitrate);
                    java.nio.file.Files.createDirectories(parts.toPath());
                }
                j.nativeEngine.encode(j.mkv,j.before,j.bitrate,j.stopped::get,parts,()->awaitPower(j),frames -> main.post(() -> {
                    if (!active(j) || j.attempt != attempt) return;
                    bar.setProgress((int)Math.min(99, frames * 100L / j.before.videoCount));
                    status.setText(heading + "\n" + frames + " / " + j.before.videoCount + " 帧");
                }));
                report(j, "核对帧数、位深和色彩…");
                MediaCheck after = MediaCheck.inspect(j.mkv.encoded, j.stopped::get);
                j.before.verify(after,false,true);
                j.mkv.remux(j.temp, msg -> report(j, msg));
                main.post(() -> checkSize(j, "FFmpeg · "+codec+"（CPU 软解软编）", after));
            } catch (Exception e) { main.post(() -> fail(j, e)); }
        });
    }
    private void checkSize(Job j,String encoder,MediaCheck after) {
        if(!active(j))return;
        try {
            long size=j.temp.length();
            if (j.attempt == 1) j.firstBytes = size;
            Log.i(EXPORT_LOG,"round_result attempt="+j.attempt+" bytes="+size+" bitrate="+j.bitrate+
                    " elapsed_ms="+(SystemClock.elapsedRealtime()-j.roundStart)+" encoder="+encoder);
            if(size<=0)throw new IOException("系统未生成有效文件。");
            boolean oversized=size>=j.cap;
            long limit=j.planned==null?Long.MAX_VALUE:j.planned.finalLimit(Math.min(size,j.cap-1));
            if(oversized||after.audioBytes>limit) {
                if(j.attempt>=3)throw new IOException("三次测量仍超出体积或音频预算，请提高上限。");
                if(after.audioBytes>limit) {
                    DeviceCodecs.requireAac(j.before.sampleRate,j.before.channels,j.cpu);
                    j.audioRate=AudioPolicy.bitrate((long)(limit*.92),j.before.durationUs,j.before.sampleRate,j.before.channels);
                }
                if(oversized) {
                    double allowed=j.cap-(double)j.reserved;
                    boolean closeHardware=j.packetEngine!=null&&j.attempt==1&&size<j.cap*1.1;
                    double stepLimit=j.nativeEngine!=null||closeHardware?.98:(j.attempt==1?.80:.25);
                    double safety=j.nativeEngine!=null||closeHardware?.98:.95;
                    j.bitrate=(int)(j.bitrate*Math.min(stepLimit,safety*allowed/Math.max(1,size-j.reserved)));
                    if(j.bitrate<8000)throw new IOException("当前系统编码器无法满足此上限。");
                }
                encode(j,false);return;
            }
            String summary=j.mkv!=null?j.mkv.summary():!j.before.audio?"无音轨":j.audioRate>0?"AAC 重新编码":"原音轨保留";
            finish(j,"编码器 "+encoder+"\n"+summary);
        } catch(Exception ex){fail(j,ex);}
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
        finishReady(j,message,0);
    }
    private void finishReady(Job j,String message,int count) {
        if(!active(j))return;
        cleanSingleInputs(j);
        final FolderWatch.Item item=automatic;
        final String original=item==null?(j.mergedName==null?name:j.mergedName):item.name;
        final Uri initial=item==null?(j.inputs.isEmpty()?source:Uri.parse(j.inputs.iterator().next())):item.uri;
        final File ready=count>0?j.parts.folder:j.temp;
        final long bytes=ready.length();
        status.setText("登记待保存成品与完整校验摘要…");
        worker.execute(()->{
            PendingExport entry=null;
            String result="";
            boolean saved=false;
            try {
                entry=PendingExport.stage(pendingDir,ready,safeName(original),initial.toString(),
                        item==null?"":item.key,SplitFiles.extension(original),count,j.stopped::get,j.inputs);
            } catch(Exception e){
                result="存储空间不足，无法持久化。请勿退出，请立即另存。";
            }
            if(entry!=null && j.checkpoint!=null)try{checkpoints.discard(j.checkpoint);}
                catch(IOException cleanup){result="断点未清理，可在电量与温控设置中手动清理。";}
            if(item!=null && entry!=null && !j.stopped.get()) {
                try{
                    result="已自动保存 · "+watch.saveChecked(item,entry.media,entry);
                    saved=true;entry.remove();
                }catch(Exception e){
                    result=(saved?"成品已保存，暂存清理失败 · ":"自动保存失败，请到待保存成品中另存 · ")+e.getMessage();
                    if(!saved)watch.recordFailure(item,result);
                }
            }
            final String statusMessage=result;
            final PendingExport record=entry;
            final boolean delivered=saved;
            main.post(()->{
                if(!active(j)){if(!isDestroyed())refreshPending();return;}
                ExportService.end(this,j.revoke);job=null;busy=false;automatic=null;
                if(!delivered) {
                    if(record==null){
                        verifiedSource=initial;exportName=original;protectedInputs=j.inputs;
                        if(count>0)verifiedParts=j.parts;
                        else verified=j.temp;
                    } else if(item==null)try{restore(record);}catch(IOException e){status.setText(e.getMessage());}
                }
                j.parts=null;
                refreshPending();
                if(item!=null)watch.note(statusMessage);
                long elapsed=SystemClock.elapsedRealtime()-j.start;
                if(count>0)status.setText(String.format(Locale.ROOT,"校验通过 · %d 段 · %.3f 秒",count,elapsed/1000d));
                else {
                    Log.i(EXPORT_LOG, "verified bytes=" + bytes + " attempts=" + j.attempt + " total_ms="+elapsed+" "+message);
                    String timing=String.format(Locale.ROOT,"校验通过 · %,d 字节 · %.3f 秒",bytes,elapsed/1000d);
                    String rounds=j.attempt>0?" · "+j.attempt+" 轮":"";
                    if(j.attempt>1)rounds+=String.format(Locale.ROOT,"\n首轮 %,d 字节",j.firstBytes);
                    status.setText(message+"\n"+timing+rounds);
                }
                if(!statusMessage.isEmpty())status.append("\n"+statusMessage);
                updateControls();
            });
        });
    }
    private void fail(Job j,Exception ex) {
        if (!active(j)) return;
        ExportService.end(this,j.revoke);transformer=null; job=null; busy=false; j.temp.delete();cleanInputs(j);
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
        ExportService.end(this,j.revoke);j.stopped.set(true); if(transformer!=null) transformer.cancel();
        if (j.nativeEngine != null) j.nativeEngine.cancel();
        if (j.packetEngine != null) j.packetEngine.cancel();
        transformer=null; job=null; busy=false; worker.execute(()->{j.temp.delete();cleanInputs(j);});
        if (automatic != null && !isFinishing() && !isDestroyed()) watchFailed("已取消");
        status.setText(j.checkpoint==null?"已取消。":"已取消。重新选择相同原片和设置可复用已完成分段。"); updateControls();
    }
    private void clearVerified() {
        if(pending==null){
            if(verifiedParts!=null)worker.execute(verifiedParts::clear);
            if(verified!=null)verified.delete();
        }
        pending=null;verifiedParts=null;verified=null;verifiedSource=null;exportName=null;
        protectedInputs=java.util.Collections.emptySet();
    }
    @Override protected void onResume() {
        super.onResume(); foreground = true;
        if (updates != null) updates.resume();
        if (watch != null) watch.resume();
    }
    @Override protected void onPause() {
        foreground = false;
        storeControls();
        if (watch != null) watch.pause();
        super.onPause();
    }
    @Override protected void onDestroy() {
        automatic = null;
        if (updates != null) updates.close();
        if (watch != null) watch.close();
        stopJob();
        if(pending==null){
            if(verifiedParts!=null)worker.execute(verifiedParts::clear);
            if(verified!=null)worker.execute(verified::delete);
        }
        main.removeCallbacksAndMessages(null); super.onDestroy();
    }
}
