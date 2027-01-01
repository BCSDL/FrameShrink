package org.frameshrink.systemcodec.bench;

import android.app.Activity;
import android.app.Instrumentation;
import android.content.Context;
import android.content.Intent;
import android.content.IntentFilter;
import android.net.Uri;
import android.os.BatteryManager;
import android.os.Bundle;
import android.os.PowerManager;
import android.os.SystemClock;
import android.util.Log;
import android.view.View;
import android.view.ViewGroup;
import android.widget.*;
import org.json.JSONObject;
import java.io.*;
import java.util.ArrayList;
import java.util.List;
import java.util.concurrent.atomic.AtomicReference;

/** Instrument a same-signed local release. No network, root, app-internal runner or mocked codec. */
public final class ExportBench extends Instrumentation {
    private static final String APP="org.frameshrink.systemcodec";
    private Bundle args;
    private Activity app;
    private BatteryManager bm;
    private PowerManager pm;
    private PowerManager.WakeLock wake;
    private PrintWriter data;
    private String session;
    private long runStart;
    private volatile boolean unplugged;
    private Uri uri(String file) { return Uri.parse("content://org.frameshrink.systemcodec.bench.fixture/"+session+"/"+file); }
    @Override public void onCreate(Bundle b) { super.onCreate(b); args=b; start(); }
    private static long now() { return SystemClock.elapsedRealtime(); }
    private JSONObject battery() throws Exception {
        Intent i = getTargetContext().registerReceiver(null, new IntentFilter(Intent.ACTION_BATTERY_CHANGED));
        JSONObject s = new JSONObject().put("mono_ms", now()).put("wall_ms",System.currentTimeMillis());
        s.put("current_ua", bm.getLongProperty(BatteryManager.BATTERY_PROPERTY_CURRENT_NOW));
        s.put("avg_ua", bm.getLongProperty(BatteryManager.BATTERY_PROPERTY_CURRENT_AVERAGE));
        s.put("charge_uah", bm.getLongProperty(BatteryManager.BATTERY_PROPERTY_CHARGE_COUNTER));
        s.put("energy_nwh", bm.getLongProperty(BatteryManager.BATTERY_PROPERTY_ENERGY_COUNTER));
        s.put("voltage_mv", i.getIntExtra(BatteryManager.EXTRA_VOLTAGE,-1));
        s.put("temp_dc", i.getIntExtra(BatteryManager.EXTRA_TEMPERATURE,-1));
        s.put("level", i.getIntExtra(BatteryManager.EXTRA_LEVEL,-1));
        s.put("plugged", i.getIntExtra(BatteryManager.EXTRA_PLUGGED,-1));
        s.put("screen_on", pm.isInteractive());
        s.put("locked", getTargetContext().getSystemService(android.app.KeyguardManager.class).isKeyguardLocked());
        s.put("bench_wake", wake != null && wake.isHeld());
        return s;
    }
    private void event(String kind, JSONObject s) throws Exception {
        s.put("event",kind);
        data.println(s); data.flush();
        if (data.checkError()) throw new IOException("Cannot persist benchmark telemetry");
    }
    private static List<View> flatten(View root) {
        List<View> out=new ArrayList<>(); out.add(root);
        if (root instanceof ViewGroup) {
            ViewGroup g=(ViewGroup)root;
            for (int i=0;i<g.getChildCount();i++) out.addAll(flatten(g.getChildAt(i)));
        }
        return out;
    }
    private <T extends View> T find(Class<T> type, String label){
        for(View v: flatten(app.getWindow().getDecorView())) {
            if(type.isInstance(v) && (label == null || (v instanceof TextView && ((TextView)v).getText().toString().contains(label)))) return type.cast(v);
        }
        return null;
    }
    private void activityResult(int code,String file){
        activityResultIntent(code,new Intent().setData(uri(file)));
    }
    private void activityResultIntent(int code,Intent data){
        // Same public Instrumentation API used by framework UI tests. Production handlers
        // accept the benchmark provider exactly as they accept a user-selected SAF URI.
        try {
            java.lang.reflect.Method result=app.getClass().getDeclaredMethod("onActivityResult",int.class,int.class,Intent.class);
            result.setAccessible(true);
            result.invoke(app, code,Activity.RESULT_OK,data);
        } catch(ReflectiveOperationException e){throw new IllegalStateException(e);}
    }
    private void selectActivity(boolean cpu) {
        if(app!=null) {
            runOnMainSync(()->app.finish());
            waitForIdleSync();
        }
        Intent i=new Intent().setClassName(APP,APP+".MainActivity").addFlags(Intent.FLAG_ACTIVITY_NEW_TASK);
        i.putExtra("frameshrink_cpu_reference",cpu);
        app=startActivitySync(i);
        runOnMainSync(()->{
            described(Spinner.class,"处理方式").setSelection(0);
            activityResult(1,"source."+extension());
            find(EditText.class,null).setText(args.getString("cap","55"));
            described(Spinner.class,"音频策略").setSelection(Integer.parseInt(args.getString("audio","0")));
            find(CheckBox.class,"CPU 软解软编").setChecked("1".equals(args.getString("software")));
            if (args.containsKey("audioEncoder"))
                described(Spinner.class,"原生音频编码器").setSelection(Integer.parseInt(args.getString("audioEncoder")));
        });
    }
    private String extension(){return "mkv".equals(args.getString("ext"))?"mkv":"mp4";}
    private String status() {
        AtomicReference<String> text=new AtomicReference<>("");
        runOnMainSync(()->{
            for(View v:flatten(app.getWindow().getDecorView())) if(v instanceof TextView) {
                String t=((TextView)v).getText().toString();
                if(t.contains("导出失败")|| t.contains("校验通过") || t.contains("已保存")||t.contains("保存失败")) text.set(t);
            }
        });
        return text.get();
    }
    private <T extends View> T described(Class<T> cls,String desc){
        for(View v:flatten(app.getWindow().getDecorView()))if(cls.isInstance(v)&&desc.contentEquals(v.getContentDescription()==null?"":v.getContentDescription()))return cls.cast(v);
        throw new IllegalStateException("Missing "+desc);
    }
    private void mergeTrial(String mode) throws Exception {
        if(!APP.matches("org[.]frameshrink[.]systemcodec[.]test[0-9a-f]{16}"))
            throw new IOException("Isolated merge test package required");
        selectActivity(false);
        int op=Integer.parseInt(mode);
        runOnMainSync(()->{
            android.content.ClipData clips=android.content.ClipData.newRawUri("test",uri("source-1.mp4"));
            clips.addItem(new android.content.ClipData.Item(uri("source-2.mp4")));
            clips.addItem(new android.content.ClipData.Item(uri("source-3.mp4")));
            Intent result=new Intent();
            result.setClipData(clips);
            activityResultIntent(5,result);
            if(!described(Button.class,"上移第3段").performClick())throw new IllegalStateException("Reorder failed");
            find(CheckBox.class,"合并后继续处理").setChecked(op>=0);
            Spinner operation=described(Spinner.class,"处理方式");
            operation.setSelection(Math.max(op,0));
            described(Spinner.class,"顺时针旋转").setSelection(1);
            described(Spinner.class,"旋转后的镜像").setSelection(1);
            described(Spinner.class,"拆分方式").setSelection(1);
            described(EditText.class,"每段时长（秒）").setText("2.1");
            described(EditText.class,"播放倍数").setText(args.getString("speed","2"));
        });
        waitForIdleSync();
        runOnMainSync(()->{
            Spinner operation=described(Spinner.class,"处理方式");
            operation.getOnItemSelectedListener().onItemSelected(operation,operation.getSelectedView(),
                    operation.getSelectedItemPosition(),operation.getSelectedItemId());
            Button start=find(Button.class,op<0?"开始合并":"合并并继续处理");
            if(start==null||!start.isEnabled()||!start.performClick())throw new IllegalStateException("Merge unavailable");
        });
        long deadline=now()+90000;
        String outcome;
        while(!(outcome=detail()).contains("校验通过")){
            if(outcome.contains("失败")||now()>deadline||outcome.contains("无法启动"))throw new IOException("Merge: "+outcome);
            Thread.sleep(150);
        }
        if(op==4){
            File pending=new File(getTargetContext().getNoBackupFilesDir(),"deliveries");
            File[] dirs=pending.listFiles(f->f.isDirectory()&&f.getName().endsWith(".parts"));
            if(dirs==null||dirs.length!=1)throw new IOException("Missing split result");
            File[] parts=dirs[0].listFiles();
            if(parts==null||parts.length<2)throw new IOException("Expected two or more parts");
            File dir=new File(getTargetContext().getExternalFilesDir(null),session);
            for(File part:parts)java.nio.file.Files.copy(part.toPath(),new File(dir,part.getName()).toPath());
        }else{
            runOnMainSync(()->activityResult(2,"source-2.mp4"));
            if(!detail().contains("不能共用目标"))throw new IOException("Input protection failed");
            runOnMainSync(()->activityResult(2,"out-1.mp4"));
            while(!detail().contains("已保存")){
                if(detail().contains("失败")||now()>deadline)throw new IOException("Save: "+detail());
                Thread.sleep(150);
            }
        }
        event("merge",battery().put("mode",mode).put("result",outcome));
    }
    private void splitTrial() throws Exception {
        selectActivity(false);
        runOnMainSync(()->{
            described(Spinner.class,"处理方式").setSelection(4);
            described(Spinner.class,"拆分方式").setSelection(Integer.parseInt(args.getString("splitMode","2")));
            described(EditText.class,"每段大小（MiB）").setText(args.getString("partSize","512"));
            described(EditText.class,"每段时长（秒）").setText(args.getString("partSeconds","54"));
        });
        waitForIdleSync();
        File pending=new File(getTargetContext().getNoBackupFilesDir(),"deliveries");
        String[] existing=pending.list();
        java.util.Set<String> prior=new java.util.HashSet<>();
        if(existing!=null)java.util.Collections.addAll(prior,existing);
        long started=now();
        event("splitBegin",battery());
        runOnMainSync(()->{
            Spinner op=described(Spinner.class,"处理方式");
            op.getOnItemSelectedListener().onItemSelected(op,op.getSelectedView(),4,op.getSelectedItemId());
            Button go=find(Button.class,"开始拆分");
            if(go==null || !go.isEnabled() || !go.performClick())throw new IllegalStateException("Split unavailable");
        });
        String outcome;
        while(!(outcome=status()).contains("校验通过")){
            if(outcome.contains("失败")||now()-started>1200000) throw new IllegalStateException("Split: "+outcome);
            Thread.sleep(250);
        }
        File[] dirs=pending.listFiles(f->f.isDirectory()&&f.getName().endsWith(".parts")&&!prior.contains(f.getName()));
        if(dirs==null||dirs.length!=1)throw new IOException("Expected one result folder");
        File[] parts=dirs[0].listFiles();
        if(parts==null||parts.length<2)throw new IOException("Expected multiple parts");
        event("splitEnd",battery().put("elapsed_ms",now()-started).put("count",parts.length).put("ui",outcome));
        File dest=new File(getTargetContext().getExternalFilesDir(null),session);
        for(File part:parts){
            if(!part.isFile()||!part.getName().matches("part-[0-9]{5,}[.]"+extension()))throw new IOException("Unexpected part");
            java.nio.file.Files.copy(part.toPath(),new File(dest,part.getName()).toPath());
        }
        // Delete only the test record for this exact, newly-created fixture.
        String key=dirs[0].getName().replaceFirst("[.]parts$","");
        if(!key.matches("[0-9a-f-]{36}"))throw new IOException("Invalid fixture key");
        File receipt=new File(pending,key+".ready");
        try(DataInputStream in=new DataInputStream(new FileInputStream(receipt))){
            if(in.readInt()!=0x46535231||!extension().equals(in.readUTF()))throw new IOException("Unknown fixture record");
            in.readUTF();
            if(!uri("source."+extension()).toString().equals(in.readUTF()))throw new IOException("Unrelated pending export");
        }
        for(File part:parts)java.nio.file.Files.delete(part.toPath());
        java.nio.file.Files.delete(dirs[0].toPath());
        java.nio.file.Files.delete(receipt.toPath());
    }
    private void editTrial(String mode,int index) throws Exception {
        selectActivity(false);
        boolean turn=mode.equals("rotate"), combined=mode.equals("combined");
        runOnMainSync(()->{
            described(Spinner.class,"处理方式").setSelection(turn?2:combined?3:1);
            described(Spinner.class,"顺时针旋转").setSelection(1);
            described(Spinner.class,"旋转后的镜像").setSelection(1);
            described(EditText.class,"播放倍数").setText(mode.equals("slow")?"0.5":"2");
            find(CheckBox.class,"音高随倍速变化").setChecked(mode.equals("pitch"));
        });
        waitForIdleSync();
        runOnMainSync(()->{
            // Spinner callbacks normally run during visible layout. Exercise the same
            // selection callback when Android keeps the device display asleep.
            Spinner op=described(Spinner.class,"处理方式");
            op.getOnItemSelectedListener().onItemSelected(op,op.getSelectedView(),op.getSelectedItemPosition(),op.getSelectedItemId());
            Button go=find(Button.class,"开始导出");if(go==null||!go.isEnabled())throw new IllegalStateException("Export unavailable");
            go.performClick();
        });
        long deadline=now()+120000;String state;
        while(!(state=status()).contains("校验通过")){
            if(state.contains("失败")||now()>deadline)throw new IllegalStateException("Edit "+mode+": "+state);
            Thread.sleep(150);
        }
        runOnMainSync(()->activityResult(2,"out-"+index+".mp4"));
        while(!(state=status()).contains("已保存")){
            if(state.contains("失败")||now()>deadline)throw new IllegalStateException("Save "+mode+": "+state);
            Thread.sleep(150);
        }
        event("edit",battery().put("mode",mode).put("result",state));
    }
    private void trial(String mode,int trial) throws Exception {
        selectActivity(mode.equals("cpu"));
        runOnMainSync(()->{
            CheckBox check=find(CheckBox.class,null);
            if(check!=null) check.setChecked(!mode.equals("off"));
            else if(!mode.equals("off")) throw new IllegalStateException("NPU control missing");
        });
        Thread.sleep(1500);
        JSONObject b=battery();
        if(unplugged && b.getInt("plugged")!=0) throw new IllegalStateException("Power cable connected during discharge trial");
        event("begin",b.put("trial",trial).put("mode",mode));
        runStart=now();
        Log.i("FrameShrinkBench","begin trial="+trial+" mode="+mode);
        runOnMainSync(()->{ Button go=find(Button.class,"开始兼容导出"); if(!go.isEnabled() || !go.performClick()) throw new IllegalStateException("Input not selected"); });
        String outcome="";
        for(;;){
            JSONObject sample=battery();
            if("1".equals(args.getString("noWake"))) {
                AtomicReference<String> detail=new AtomicReference<>("");
                runOnMainSync(()->detail.set(described(TextView.class,"处理进度").getText().toString()));
                sample.put("progress",detail.get());
            }
            event("sample",sample.put("trial",trial));
            if(unplugged && sample.getInt("plugged")!=0) throw new IllegalStateException("Power cable connected during discharge trial");
            outcome=status();
            if(outcome.contains("失败")) throw new IllegalStateException(outcome);
            if(outcome.contains("校验通过")) break;
            if(now()-runStart>3600000) throw new IllegalStateException("Export timeout");
            Thread.sleep(1000);
        }
        event("end",battery().put("trial",trial).put("elapsed_ms",now()-runStart).put("ui",outcome));
        Log.i("FrameShrinkBench","end trial="+trial+" mode="+mode);
        // Save this process's own codec log before the device log buffer wraps.
        // This step is outside the measured interval and works without a cable.
        Process log = new ProcessBuilder("logcat","-d","-v","epoch","--pid="+android.os.Process.myPid(),
                "FrameShrinkBench:I","FrameShrinkExport:I","*:S").redirectErrorStream(true).start();
        try (BufferedReader reader=new BufferedReader(new InputStreamReader(log.getInputStream(),"UTF-8"))) {
            String line;
            while ((line=reader.readLine())!=null)
                if(line.contains("FrameShrinkBench:") || line.contains("FrameShrinkExport:"))
                    event("trace",new JSONObject().put("trial",trial).put("line",line));
        }
        log.waitFor();
        runOnMainSync(()->activityResult(2, "out-"+trial+"."+extension()));
        for(int i=0;i<720;i++){
            Thread.sleep(250);
            String saved=status();
            if(saved.contains("失败")) throw new IllegalStateException(saved);
            if(saved.contains("已保存")) return;
        }
        throw new IllegalStateException("Save timed out");
    }
    private String detail(){
        AtomicReference<String> text=new AtomicReference<>("");
        runOnMainSync(()->text.set(described(TextView.class,"处理进度").getText().toString()));
        return text.get();
    }
    private File receipt(File root){
        File[] entries=root.listFiles();
        if(entries!=null)for(File f:entries){
            if(f.getName().equals("segment-00000.mp4.sha256")&&f.length()==32)return f;
            if(f.isDirectory()){File found=receipt(f);if(found!=null)return found;}
        }
        return null;
    }
    private void resumeTrial(String mode)throws Exception{
        if(!APP.matches("org[.]frameshrink[.]systemcodec[.]test[0-9a-f]{16}"))
            throw new IOException("Only allowed for an isolated temporary test package");
        selectActivity(false);
        waitForIdleSync();
        File root=new File(getTargetContext().getNoBackupFilesDir(),"checkpoints");
        File pending=new File(getTargetContext().getNoBackupFilesDir(),"deliveries");
        boolean upgrade="1".equals(args.getString("upgrade"));
        android.content.SharedPreferences rule=getTargetContext().getSharedPreferences("watch-rule",0);
        String preset="{\"op\":0,\"limit\":\"23\",\"audio\":0,\"resumeCpu\":true}";
        if(upgrade){
            // This private driver class is supplied only by verify_mkv.py --upgrade.
            try {
                Class.forName(APP+".bench.UpdateTest").getDeclaredMethod("verify", Context.class, File.class, boolean.class)
                        .invoke(null,getTargetContext(),new File(getTargetContext().getExternalFilesDir(null),
                                "interrupt/next.apk"),mode.equals("resume"));
            } catch(java.lang.reflect.InvocationTargetException e){
                throw new IOException("Updater: "+e.getCause());
            }
        }
        if(upgrade && mode.equals("interrupt") && !rule.edit().putString("preset",preset).commit())
            throw new IOException("Could not write isolated preset");
        if(upgrade && mode.equals("resume")){
            if(!preset.equals(rule.getString("preset","")) ||
                    !getTargetContext().getSharedPreferences("energy",0).getBoolean("resumeCpu",false))
                throw new IOException("Prior preset or resume preference was lost");
            event("upgrade",battery().put("preset",true));
        }
        File existing=receipt(root);
        if(mode.equals("resume")&&existing==null)throw new IOException("Missing checkpoint");
        runOnMainSync(()->{
            find(CheckBox.class,"长 MKV 压缩分段续作").setChecked(true);
            if(!find(Button.class,"开始兼容导出").performClick())throw new IllegalStateException("Cannot start");
            if(upgrade && mode.equals("resume") && described(Button.class,"应用更新").isEnabled())
                throw new IllegalStateException("Update allowed while working");
        });
        long deadline=now()+160000;
        String last="";
        while(now()<deadline){
            String text=detail();
            if(!text.equals(last)){last=text;event("progress",new JSONObject().put("value",text));}
            if(text.contains("失败")||text.contains("等待"))throw new IOException(text);
            if(mode.equals("resume")&&text.contains("分段 1 /")&&text.contains("第 1 轮"))
                throw new IOException("Repeated the verified first segment");
            if(mode.equals("interrupt")&&receipt(root)!=null){
                runOnMainSync(()->find(Button.class,"取消当前任务").performClick());
                Thread.sleep(700);
                File first=receipt(root);
                if(first==null)throw new IOException("Completed segment discarded");
                event("interrupted",new JSONObject().put("time",first.lastModified()));
                return;
            }
            if(text.contains("校验通过")){
                if(!mode.equals("resume"))throw new IOException("Unexpected completion");
                File[] entries=pending.listFiles(f->f.getName().endsWith(".ready"));
                if(entries==null||entries.length!=1)throw new IOException("Missing pending export");
                // The fixture denies writes to a preexisting destination.
                File blocked=new File(new File(getTargetContext().getExternalFilesDir(null),session),"out-0.mkv");
                if(!blocked.createNewFile())throw new IOException("Invalid output fixture");
                runOnMainSync(()->activityResult(2,"out-0.mkv"));
                for(int i=0;i<450&&!detail().contains("保存失败");i++)Thread.sleep(100);
                if(!detail().contains("保存失败")||!entries[0].exists()||blocked.length()!=0)
                    throw new IOException("Pending export lost after refused save");
                event("saveDenied",new JSONObject().put("ui",detail()));
                runOnMainSync(()->activityResult(2,"out-1.mkv"));
                for(int i=0;i<450;i++){
                    Thread.sleep(100);
                    String outcome=detail();
                    if(outcome.contains("已保存")){
                        if(entries[0].exists()||receipt(root)!=null)throw new IOException("Unexpected leftovers");
                        event("saved",new JSONObject().put("ui",outcome));
                        return;
                    }
                }
            }
            Thread.sleep(80);
        }
        throw new IOException("Timeout: "+last);
    }
    @Override public void onStart() {
        Bundle result=new Bundle(); int code=Activity.RESULT_CANCELED;
        try{
            session=args.getString("session");
            if(session==null || !session.matches("[a-zA-Z0-9_-]{1,48}")) throw new IllegalArgumentException("Invalid session");
            bm=(BatteryManager)getTargetContext().getSystemService(Context.BATTERY_SERVICE);
            pm=(PowerManager)getTargetContext().getSystemService(Context.POWER_SERVICE);
            wake=pm.newWakeLock(PowerManager.PARTIAL_WAKE_LOCK,"FrameShrinkBench:Offline");
            // Media3 requests WAKE_LOCK. Do not change OS battery or idle settings.
            if(!"1".equals(args.getString("noWake")) && getTargetContext().checkSelfPermission("android.permission.WAKE_LOCK")==android.content.pm.PackageManager.PERMISSION_GRANTED)
                wake.acquire(60*60*1000L);
            data=new PrintWriter(new OutputStreamWriter(getTargetContext().getContentResolver().openOutputStream(uri("events.jsonl")),"UTF-8"));
            event("ready",battery());
            String[] modes=args.getString("modes","probe").split(",");
            if("codecs".equals(modes[0])) {
                selectActivity(false);
                runOnMainSync(()->find(Button.class,"查看本机音视频编解码能力").performClick());
                long deadline=now()+15000;
                AtomicReference<String> details=new AtomicReference<>("");
                while(details.get().isEmpty()&&now()<deadline) {
                    runOnMainSync(()->details.set(described(TextView.class,"编解码能力详情").getText().toString()));
                    Thread.sleep(100);
                }
                if(!details.get().contains("HEVC Main 10")||!details.get().contains("AAC"))
                    throw new IllegalStateException("Missing video or audio probe");
                result.putString("codecs",details.get());
                modes=new String[]{"probe"};
            }
            if(args.containsKey("checkpoint"))resumeTrial(args.getString("checkpoint"));
            if(args.containsKey("merge"))mergeTrial(args.getString("merge"));
            if("1".equals(args.getString("split"))) splitTrial();
            if(!modes[0].equals("probe")) {
                boolean wait="1".equals(args.getString("unplug"));
                if(wait) {
                    long until=now()+10*60*1000L;
                    while(battery().getInt("plugged")!=0) { if(now()>until)throw new IllegalStateException("Timed out waiting for USB removal");Thread.sleep(500); }
                    unplugged=true;
                    Thread.sleep(20000);
                }
                for(int j=0;j<modes.length;j++){
                    if(modes[j].matches("rotate|slow|fast|pitch|combined")){editTrial(modes[j],j+1);continue;}
                    if(!modes[j].matches("off|on|cpu")) throw new IllegalArgumentException("Unknown mode");
                    // Keep display and governor conditions consistent. Runner is independent of ADB.
                    if(j>0) Thread.sleep(Integer.parseInt(args.getString("rest","25"))*1000L);
                    trial(modes[j],j+1);
                }
            }
            event("complete",battery()); code=Activity.RESULT_OK; result.putString("result","complete");
        }catch(Throwable e){
            Log.e("FrameShrinkBench","Experiment failed",e); result.putString("error",e.toString());
            if(data!=null) try{event("error",battery().put("error",e.toString()));}catch(Exception ignored){}
        }finally {
            if(app!=null)runOnMainSync(()->app.finish());
            if(wake!=null&&wake.isHeld())wake.release();
            if(data!=null)data.close();
        }
        finish(code,result);
    }
}
