package org.frameshrink.systemcodec;

import android.app.Activity;
import android.app.AlertDialog;
import android.app.TimePickerDialog;
import android.content.ContentResolver;
import android.content.Intent;
import android.content.SharedPreferences;
import android.database.Cursor;
import android.net.Uri;
import android.os.Handler;
import android.os.Looper;
import android.os.SystemClock;
import android.provider.DocumentsContract;
import android.provider.DocumentsContract.Document;
import android.view.View;
import android.widget.*;
import org.json.JSONObject;
import java.io.*;
import java.security.MessageDigest;
import java.util.*;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;

/** A user-authorized document tree, polled only while the activity is resumed. */
final class FolderWatch {
    private static final int INPUT = 31, OUTPUT = 32;
    private static final long POLL = 4000, SETTLE = 20000;
    private static final String[] COLUMNS = {Document.COLUMN_DOCUMENT_ID, Document.COLUMN_DISPLAY_NAME,
            Document.COLUMN_MIME_TYPE, Document.COLUMN_SIZE, Document.COLUMN_LAST_MODIFIED, Document.COLUMN_FLAGS};
    private final MainActivity app;
    private final ContentResolver resolver;
    private final SharedPreferences rule, journal;
    private final Handler main = new Handler(Looper.getMainLooper());
    private final ExecutorService scanner = Executors.newSingleThreadExecutor();
    private final TextView status;
    private final Map<String, Long> settling = new HashMap<>();
    private int epoch;
    private boolean foreground, scanning;
    private final Runnable tick = this::poll;

    static final class Item {
        final Uri uri;
        final String name, key;
        final long size, modified;
        final boolean directory;
        Item(Uri parent, Cursor c) throws Exception {
            String id = c.getString(0);
            uri = DocumentsContract.buildDocumentUriUsingTree(parent, id);
            name = c.getString(1);
            directory = Document.MIME_TYPE_DIR.equals(c.getString(2));
            size = c.isNull(3) ? -1 : c.getLong(3);
            modified = c.isNull(4) ? 0 : c.getLong(4);
            key = hex(MessageDigest.getInstance("SHA-256").digest(
                    (uri.toString() + "\n" + size + "\n" + modified).getBytes("UTF-8")));
        }
    }
    void completeManual(PendingExport entry) throws IOException {
        if(!entry.watchKey.isEmpty()&&!journal.edit().putString(entry.watchKey,"done").commit())
            throw new IOException("成品已写入，无法更新监视记录。");
    }
    FolderWatch(MainActivity app, LinearLayout layout) {
        this.app = app;
        resolver = app.getContentResolver();
        rule = app.getSharedPreferences("watch-rule",0);
        journal = app.getSharedPreferences("watch-documents",0);
        Button configure = new Button(app);
        configure.setText("监视文件夹 · 自动队列");
        configure.setOnClickListener(v -> configure());
        layout.addView(configure);
        status = new TextView(app);
        status.setTextSize(15);
        layout.addView(status);
        note(rule.getBoolean("on",false) ? "已启用 · " + rule.getString("last","等待扫描") : "文件夹监视已关闭");
    }
    void note(String message) { status.setText(message); }
    void resume() { foreground=true; main.removeCallbacks(tick); main.post(tick); }
    void pause() { foreground=false; epoch++; main.removeCallbacks(tick); }
    void close() { pause(); scanner.shutdown(); }

    private Button button(LinearLayout group, String title, Runnable action) {
        Button button = new Button(app); button.setText(title);
        button.setOnClickListener(v -> action.run()); group.addView(button); return button;
    }
    private static String time(int minutes) { return String.format(Locale.ROOT,"%02d:%02d",minutes / 60, minutes % 60); }
    private static String displayTree(String url) {
        return url.isEmpty() ? "尚未选择" : DocumentsContract.getTreeDocumentId(Uri.parse(url));
    }
    private void choose(int code) {
        if (rule.getBoolean("on",false) || !app.watchConfigurable()) { note("请先停止监视，并等待当前任务结束后更换文件夹。"); return; }
        Intent select = new Intent(Intent.ACTION_OPEN_DOCUMENT_TREE);
        select.addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION | Intent.FLAG_GRANT_WRITE_URI_PERMISSION
                | Intent.FLAG_GRANT_PERSISTABLE_URI_PERMISSION | Intent.FLAG_GRANT_PREFIX_URI_PERMISSION);
        String old = rule.getString(code == INPUT ? "source" : "output", "");
        if (!old.isEmpty()) select.putExtra(DocumentsContract.EXTRA_INITIAL_URI, root(Uri.parse(old)));
        app.startActivityForResult(select, code);
    }
    boolean receiveTree(int code, int result, Intent data) {
        if (code != INPUT && code != OUTPUT) return false;
        if (result != Activity.RESULT_OK || data == null || data.getData()==null) return true;
        try {
            Uri uri = data.getData();
            int flags = data.getFlags() & (Intent.FLAG_GRANT_READ_URI_PERMISSION | Intent.FLAG_GRANT_WRITE_URI_PERMISSION);
            resolver.takePersistableUriPermission(uri,flags);
            String key=code == INPUT ? "source" : "output", previous=rule.getString(key,"");
            rule.edit().putString(key,uri.toString()).apply();
            if (!previous.isEmpty() && !previous.equals(rule.getString("source","")) && !previous.equals(rule.getString("output",""))) {
                for (android.content.UriPermission grant: resolver.getPersistedUriPermissions()) {
                    if (grant.getUri().toString().equals(previous)) {
                        int old=(grant.isReadPermission()?Intent.FLAG_GRANT_READ_URI_PERMISSION:0) |
                                (grant.isWritePermission()?Intent.FLAG_GRANT_WRITE_URI_PERMISSION:0);
                        resolver.releasePersistableUriPermission(grant.getUri(),old);
                    }
                }
            }
            configure();
        } catch(RuntimeException e) { note("无法保留该目录的系统授权：" + e.getMessage()); }
        return true;
    }
    private void configure() {
        boolean enabled = rule.getBoolean("on",false);
        boolean editable = !enabled && app.watchConfigurable();
        LinearLayout box = new LinearLayout(app);
        box.setOrientation(LinearLayout.VERTICAL);
        int padding = (int)(18 * app.getResources().getDisplayMetrics().density);
        box.setPadding(padding,0,padding,0);
        ScrollView scroll = new ScrollView(app); scroll.addView(box);
        TextView info = new TextView(app);
        info.setText("前台监视直属 MP4 文件。指定大小预设还支持 MKV。变速、方向及 64 位 CPU 预设还可处理 MOV、M4V。启用时跳过已有文件，之后依次处理写入稳定的新视频。退到后台后停止扫描，再次打开时继续检查。");
        box.addView(info);
        String input=rule.getString("source",""), output=rule.getString("output","");
        AlertDialog dialog = new AlertDialog.Builder(app).setTitle("自动队列").setView(scroll)
                .setNegativeButton("返回",null).setPositiveButton(enabled ? "停止监视" : "按当前预设启用",null)
                .setNeutralButton(editable && !input.isEmpty() ? "移除规则" : null,null).create();
        button(box,"监视文件夹 · "+displayTree(input),()->{dialog.dismiss();choose(INPUT);}).setEnabled(editable);
        CheckBox custom = new CheckBox(app); custom.setText("将成品写入指定目录");
        custom.setChecked(rule.getBoolean("custom",false)); custom.setEnabled(editable); box.addView(custom);
        Button outButton = button(box,"输出文件夹 · "+displayTree(output),()->{
            rule.edit().putBoolean("custom",true).apply(); dialog.dismiss();choose(OUTPUT);
        });
        outButton.setEnabled(editable); outButton.setVisibility(custom.isChecked()?View.VISIBLE:View.GONE);
        TextView outputHint = new TextView(app); outputHint.setText("默认输出到监视目录下的 FrameShrink 子文件夹。"); box.addView(outputHint);
        custom.setOnCheckedChangeListener((v,on)->outButton.setVisibility(on?View.VISIBLE:View.GONE));
        CheckBox window = new CheckBox(app); window.setText("仅在指定本地时段启动新任务");
        window.setChecked(rule.getBoolean("window", false)); window.setEnabled(editable); box.addView(window);
        int[] hours = {rule.getInt("start",22*60),rule.getInt("end",7*60)};
        LinearLayout times = new LinearLayout(app); times.setOrientation(LinearLayout.HORIZONTAL); box.addView(times);
        for (int i=0;i<2;i++) {
            final int index=i; String prefix=i==0?"开始 ":"结束 ";
            Button clock = new Button(app); clock.setText(prefix+time(hours[i])); times.addView(clock); clock.setEnabled(editable);
            clock.setOnClickListener(v->new TimePickerDialog(app,(view,h,m)->{
                hours[index]=h*60+m; clock.setText(prefix+time(hours[index]));
            },hours[index]/60,hours[index]%60,true).show());
        }
        times.setVisibility(window.isChecked()?View.VISIBLE:View.GONE);
        window.setOnCheckedChangeListener((v,on)->times.setVisibility(on?View.VISIBLE:View.GONE));
        TextView presetLabel = new TextView(app); box.addView(presetLabel);
        JSONObject settings;
        try { settings=enabled ? new JSONObject(rule.getString("preset","{}")) : app.watchPreset(); }
        catch(Exception e) { settings=new JSONObject(); }
        final JSONObject preset=settings;
        int op=preset.optInt("op",-1);
        String[] modes={"指定大小","仅变速","旋转与镜像","压缩并变速"};
        String summary=op>=0 && op<modes.length ? modes[op] : "主界面的大小或倍速无效";
        if (op==0||op==3) summary+=" · "+preset.optString("limit")+" MiB";
        int audio=preset.optInt("audio",0);
        if((op==0||op==3)&&audio>=0&&audio<AudioPolicy.LABELS.length)summary+=" · "+AudioPolicy.LABELS[audio];
        if(op!=2)summary+=preset.optBoolean("cpu")?" · CPU 软解软编":" · 硬件编解码";
        if (op==1||op==3) summary+=" · "+preset.optString("factor")+"×";
        if (op==2) summary+=" · "+preset.optInt("angle")+"° · "+new String[]{"无镜像","左右镜像","上下镜像"}[preset.optInt("mirror")];
        presetLabel.setText("处理预设 · "+summary);
        TextView error = new TextView(app); box.addView(error);
        dialog.show();
        if(editable && !input.isEmpty()) dialog.getButton(AlertDialog.BUTTON_NEUTRAL).setOnClickListener(v->{
            dialog.dismiss();
            new AlertDialog.Builder(app).setMessage("移除已保存的监视规则、授权和队列记录？视频文件将保留。")
                    .setNegativeButton("返回",null).setPositiveButton("移除",(d,w)->forgetRule(input,output)).show();
        });
        Button apply = dialog.getButton(AlertDialog.BUTTON_POSITIVE);
        apply.setEnabled(enabled || editable);
        apply.setOnClickListener(v->{
            if(enabled) {
                rule.edit().putBoolean("on",false).apply(); epoch++; note("已停止监视，已启动的任务将完成保存。");
            } else {
                if(input.isEmpty() || op<0) {error.setText("请选择监视文件夹，并检查主界面处理参数。");return;}
                if(custom.isChecked() && (output.isEmpty() || sameTree(input,output))) {
                    error.setText("请选择与监视目录不同的输出目录。");return;
                }
                if(window.isChecked() && hours[0]==hours[1]) {error.setText("请设置不同的起止时间。");return;}
                if(!rule.edit().putBoolean("on",true).putString("preset",preset.toString())
                        .putBoolean("custom",custom.isChecked()).putBoolean("window",window.isChecked())
                        .putInt("start",hours[0]).putInt("end",hours[1]).putBoolean("baseline",true).commit()) {
                    error.setText("无法保存规则。");return;
                }
                epoch++; note("正在登记现有视频…"); main.removeCallbacks(tick);main.post(tick);
            }
            dialog.dismiss();
        });
    }
    private void forgetRule(String input,String output) {
        epoch++;
        Set<String> used = new HashSet<>(Arrays.asList(input,output));
        for(android.content.UriPermission grant:resolver.getPersistedUriPermissions()) {
            if (used.contains(grant.getUri().toString())) {
                int flags=(grant.isReadPermission()?Intent.FLAG_GRANT_READ_URI_PERMISSION:0) |
                        (grant.isWritePermission()?Intent.FLAG_GRANT_WRITE_URI_PERMISSION:0);
                try{resolver.releasePersistableUriPermission(grant.getUri(),flags);}catch(SecurityException ignored){}
            }
        }
        rule.edit().clear().apply(); journal.edit().clear().apply(); settling.clear();
        note("已移除监视规则");
    }
    private static boolean sameTree(String a,String b) {
        Uri x=Uri.parse(a), y=Uri.parse(b);
        return Objects.equals(x.getAuthority(),y.getAuthority()) &&
                DocumentsContract.getTreeDocumentId(x).equals(DocumentsContract.getTreeDocumentId(y));
    }
    private static Uri root(Uri tree) { return DocumentsContract.buildDocumentUriUsingTree(tree,DocumentsContract.getTreeDocumentId(tree)); }
    private boolean inWindow() {
        if(!rule.getBoolean("window",false))return true;
        Calendar now=Calendar.getInstance();
        int t=now.get(Calendar.HOUR_OF_DAY)*60+now.get(Calendar.MINUTE);
        int a=rule.getInt("start",1320),b=rule.getInt("end",420);
        return a < b ? t>=a && t<b : t>=a || t<b;
    }
    private List<Item> children(Uri directory) throws Exception {
        Uri list=DocumentsContract.buildChildDocumentsUriUsingTree(directory,DocumentsContract.getDocumentId(directory));
        List<Item> all=new ArrayList<>();
        try(Cursor c=resolver.query(list,COLUMNS,null,null,null)){
            if(c==null || c.getExtras().getBoolean(DocumentsContract.EXTRA_LOADING,false))
                throw new IOException("文件夹暂不可读取");
            while(c.moveToNext()){
                if((c.getLong(5)&Document.FLAG_PARTIAL)!=0)continue;
                all.add(new Item(directory,c));
            }
        }
        return all;
    }
    private void poll() {
        if(!foreground || !rule.getBoolean("on",false)) return;
        main.postDelayed(tick,POLL);
        if(scanning || !app.watchConfigurable()) return;
        int version=epoch; scanning=true;
        Uri dir=root(Uri.parse(rule.getString("source","")));
        boolean baseline=rule.getBoolean("baseline",true);
        scanner.execute(()->{
            try {
                List<Item> entries=children(dir);
                main.post(()->{
                    scanning=false; if(!foreground || version!=epoch)return;
                    assess(entries,baseline);
                });
            } catch(Exception e){main.post(()->{
                scanning=false;
                if(foreground && version==epoch)note("监视暂缓 · "+e.getMessage());
            });}
        });
    }
    private void assess(List<Item> entries,boolean baseline) {
        boolean mkv=false,iso=false;
        try {
            JSONObject saved=new JSONObject(rule.getString("preset","{}"));
            int action=saved.optInt("op",-1);
            mkv=saved.has("audio")&&action==0;
            iso=action==1||action==2||NativeEngine.INCLUDED&&saved.optBoolean("cpu");
        } catch(Exception ignored){}
        List<Item> files=new ArrayList<>();
        for(Item item:entries){
            String n=item.name==null?"":item.name.toLowerCase(Locale.ROOT);
            if(!item.directory && (n.endsWith(".mp4")||mkv&&n.endsWith(".mkv")||iso&&(n.endsWith(".mov")||n.endsWith(".m4v"))) && !n.startsWith(".") &&
                    !n.matches(".*[._-](part|partial|tmp|temp|inprogress)\\.(mp4|mkv|mov|m4v)")) files.add(item);
        }
        if(baseline) {
            SharedPreferences.Editor state=journal.edit();
            for(Item item:files) state.putString(item.key,"seen");
            if(!state.commit()) { note("无法写入监视记录，等待重试。"); return; }
            rule.edit().putBoolean("baseline",false).apply(); settling.clear();
            note("已开始监视 · 略过 "+files.size()+" 个现有视频"); return;
        }
        long now=SystemClock.elapsedRealtime();
        Set<String> visible=new HashSet<>(); Item next=null; int count=0;
        files.sort(Comparator.comparingLong((Item f)->f.modified).thenComparing(f->f.name));
        for(Item item:files){
            if(item.size<=0 || journal.contains(item.key) || app.hasPending(item.key)) continue;
            count++; visible.add(item.key);
            Long since=settling.get(item.key);
            if(since==null)settling.put(item.key,now);
            else if(next==null && now-since>=SETTLE)next=item;
        }
        settling.keySet().retainAll(visible);
        if(count==0){note("监视中 · "+rule.getString("last","等待新视频"));return;}
        if(!inWindow()) {note("待处理 "+count+" · 等待指定时段");return;}
        String reason=app.startRestriction();
        if(!reason.isEmpty()){note("待处理 "+count+" · "+reason);return;}
        if(!app.watchReady()) {note("待处理 "+count+" · 等待手动任务保存或完成");return;}
        if(next==null) {note("待处理 "+count+" · 等待视频写入稳定");return;}
        try {
            JSONObject preset=new JSONObject(rule.getString("preset","{}"));
            note("自动处理 · "+next.name+" · 队列 "+count);
            app.beginWatched(next,preset);
        } catch(Exception e){note("监视预设不可读取 · "+e.getMessage());}
    }
    private Uri publishDir() throws Exception {
        if(rule.getBoolean("custom",false)) return root(Uri.parse(rule.getString("output","")));
        Uri parent=root(Uri.parse(rule.getString("source","")));
        for(Item child:children(parent)) {
            if("FrameShrink".equals(child.name)) {
                if(!child.directory)throw new IOException("FrameShrink 已经是一个文件");
                return child.uri;
            }
        }
        Uri dir=DocumentsContract.createDocument(resolver,parent,Document.MIME_TYPE_DIR,"FrameShrink");
        if(dir==null)throw new IOException("无法创建 FrameShrink 子文件夹");
        return dir;
    }
    static String hex(byte[] b) {
        StringBuilder s=new StringBuilder(b.length*2);
        for(byte v:b)s.append(Character.forDigit((v>>>4)&15,16)).append(Character.forDigit(v&15,16));
        return s.toString();
    }
    private static String transfer(InputStream input, OutputStream output) throws Exception {
        if(input==null)throw new IOException("无法读取待校验的文件");
        MessageDigest digest=MessageDigest.getInstance("SHA-256");
        byte[] buf=new byte[128*1024];int read;
        while((read=input.read(buf))!=-1){
            digest.update(buf,0,read);
            if(output!=null)output.write(buf,0,read);
        }
        return hex(digest.digest());
    }
    private void unchanged(Item item) throws Exception {
        try(Cursor c=resolver.query(item.uri,COLUMNS,null,null,null)){
            if(c==null || !c.moveToFirst() || !item.key.equals(new Item(item.uri,c).key))
                throw new IOException("输入已改变，等待下一次稳定扫描");
        }
    }
    String saveChecked(Item item,File product,PendingExport entry) throws Exception {
        unchanged(item);
        Uri dest=publishDir();
        String stem=item.name.substring(0,item.name.length()-4);
        if(stem.length()>60)stem=stem.substring(0,60);
        String target=stem+"_export_"+item.key.substring(0,12)+"."+SplitFiles.extension(product.getName());
        String digest;
        if(entry!=null)digest=entry.hex();
        else try(InputStream in=new FileInputStream(product)){digest=transfer(in,null);}
        for(Item child:children(dest)){
            if(!target.equals(child.name))continue;
            try(InputStream in=resolver.openInputStream(child.uri)){
                if(!digest.equals(transfer(in,null)))throw new IOException("同名成品已存在且内容不同");
            }
            return completed(item,target);
        }
        Uri temp=DocumentsContract.createDocument(resolver,dest,"application/octet-stream",
                "FrameShrink-"+UUID.randomUUID()+".part");
        if(temp==null)throw new IOException("无法创建临时成品");
        try{
            try(InputStream in=new FileInputStream(product);OutputStream out=resolver.openOutputStream(temp,"wt")){
                if(out==null)throw new IOException("成品目录不可写");
                if(!digest.equals(transfer(in,out)))throw new IOException("暂存成品内容改变");
            }
            try(InputStream in=resolver.openInputStream(temp)){
                if(!digest.equals(transfer(in,null)))throw new IOException("保存后 SHA-256 校验失败");
            }
            unchanged(item);
            Uri result=DocumentsContract.renameDocument(resolver,temp,target);
            if(result==null)throw new IOException("文件提供方不支持提交已校验的成品");
            temp=null;
            return completed(item,target);
        } finally {
            if(temp!=null)try{DocumentsContract.deleteDocument(resolver,temp);}catch(Exception ignored){}
        }
    }
    private String completed(Item item,String target) throws IOException {
        if(!journal.edit().putString(item.key,"done").commit())throw new IOException("无法保存完成记录");
        rule.edit().putString("last","最近已保存 "+target).apply();
        return target;
    }
    void recordFailure(Item item,String message) {
        journal.edit().putString(item.key,"failed").apply();
        rule.edit().putString("last",item.name+" · "+message).apply();
    }
}
