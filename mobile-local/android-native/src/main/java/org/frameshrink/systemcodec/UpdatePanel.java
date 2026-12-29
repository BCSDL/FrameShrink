package org.frameshrink.systemcodec;

import android.app.AlertDialog;
import android.content.Intent;
import android.content.SharedPreferences;
import android.net.Uri;
import android.provider.Settings;
import android.widget.Button;
import android.widget.CheckBox;
import android.widget.LinearLayout;
import android.widget.TextView;
import java.io.File;
import java.io.IOException;
import java.util.Locale;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;

/** No boot service or timers. A foreground user must confirm every installation. */
final class UpdatePanel {
    private static final long DAY = 86400000L;
    private static final int INSTALL = 62;
    private final MainActivity app;
    private final SharedPreferences prefs;
    private final ExecutorService network = Executors.newSingleThreadExecutor();
    private final long current;
    private final Button menu, check;
    private final CheckBox preview;
    private final TextView status;
    private final File cache;
    private boolean inFlight, first = true, waiting;
    private volatile boolean closed;
    private File verified;

    UpdatePanel(MainActivity activity, LinearLayout parent) {
        app = activity;
        prefs = app.getSharedPreferences("updates", 0);
        android.content.pm.PackageInfo info = ReleaseApk.installed(app);
        current = info.getLongVersionCode();
        cache = new File(app.getCacheDir(), "apk-updates");
        File[] stale = cache.listFiles(f -> f.isFile() && f.getName().matches("version-[0-9]+-[0-9]+\\.apk"));
        if (stale != null) for (File f:stale) if (f.lastModified() < info.lastUpdateTime ||
                f.lastModified() < System.currentTimeMillis() - DAY) f.delete();

        menu = new Button(app);
        menu.setText("检查更新 · " + info.versionName);
        menu.setContentDescription("应用更新");
        parent.addView(menu);
        LinearLayout panel = new LinearLayout(app);
        panel.setOrientation(LinearLayout.VERTICAL);
        panel.setVisibility(android.view.View.GONE);
        parent.addView(panel);
        menu.setOnClickListener(v -> panel.setVisibility(panel.getVisibility() == android.view.View.VISIBLE
                ? android.view.View.GONE : android.view.View.VISIBLE));
        TextView note = new TextView(app);
        note.setText("视频始终在本机处理。检查和下载只连接 GitHub，不上传媒体。处理任务期间不安装更新。请保留应用和数据。");
        panel.addView(note);
        preview = option(panel, "preview", "包含预发布版");
        option(panel, "auto", "启动时联网检查更新 · 每天最多一次");
        check = new Button(app);
        check.setText("立即检查");
        panel.addView(check);
        status = new TextView(app);
        panel.addView(status);
        check.setOnClickListener(v -> request());
        preview.setOnCheckedChangeListener((v,on) -> {
            prefs.edit().putBoolean("preview",on).apply();
            status.setText("");
        });
    }

    private CheckBox option(LinearLayout panel, String key, String text) {
        CheckBox box = new CheckBox(app);
        box.setChecked(prefs.getBoolean(key,false));
        box.setText(text);
        box.setOnCheckedChangeListener((v,on) -> prefs.edit().putBoolean(key,on).apply());
        panel.addView(box);
        return box;
    }

    void resume() {
        refresh();
        if (!first) return;
        first = false;
        long now = System.currentTimeMillis();
        if (prefs.getBoolean("auto",false) && app.updateReady() && now - prefs.getLong("last",0L) >= DAY)
            request();
    }

    boolean waiting() { return waiting; }

    void refresh() {
        boolean idle = app.updateReady();
        menu.setEnabled(idle);
        preview.setEnabled(idle && !inFlight);
        check.setEnabled(idle && !inFlight);
    }

    private void request() {
        if (inFlight || !app.updateReady()) return;
        inFlight = true;
        status.setText("正在检查 GitHub 发布记录…");
        prefs.edit().putLong("last",System.currentTimeMillis()).apply();
        boolean previews = preview.isChecked();
        refresh();
        network.execute(() -> {
            try {
                ReleaseApk found = ReleaseApk.check(current, previews);
                app.runOnUiThread(() -> {
                    if (closed) return;
                    inFlight = false;
                    refresh();
                    if (found == null) {
                        status.setText("没有适用于本机的新版本。");
                        return;
                    }
                    status.setText("有新版本 " + found.version + "，请在空闲时检查并手动升级。");
                    if (app.updateReady()) offer(found);
                });
            } catch (Exception e) {
                failed("暂时无法查询 GitHub，请稍后重试。");
            }
        });
    }

    private void offer(ReleaseApk update) {
        String label = (update.preview ? "预发布版 " : "正式版 ") + update.version;
        String action = update.signed
            ? String.format(Locale.ROOT,"下载 %.1f MiB 并校验签名。只有再次确认后才会打开系统安装器。", update.bytes / 1048576.0)
            : "本版仅提供未签名 APK。需在电脑上使用当前安装的同一密钥签名后覆盖升级，不能直接安装。不要卸载原应用。";
        new AlertDialog.Builder(app).setTitle(label).setMessage(action + "\n\n" + update.notes)
            .setNegativeButton("稍后",null)
            .setPositiveButton(update.signed ? "下载并校验" : "查看发布页", (d,w) -> {
                if (!app.updateReady()) return;
                if (update.signed) download(update);
                else try {
                    app.startActivity(new Intent(Intent.ACTION_VIEW,
                            Uri.parse(ReleaseApk.SITE + "tag/v" + update.version)));
                } catch (RuntimeException e) { status.setText("无法打开发布页。"); }
            }).show();
    }

    private void download(ReleaseApk update) {
        if (inFlight || !app.updateReady()) return;
        inFlight = true;
        refresh();
        status.setText("正在下载安装包…");
        network.execute(() -> {
            File temp = null;
            try {
                if (!cache.isDirectory() && !cache.mkdirs()) throw new IOException("无法建立安装包缓存。");
                temp = File.createTempFile("version-" + update.code + "-", ".apk", cache);
                update.download(app,temp,p -> {
                    if (closed || Thread.currentThread().isInterrupted()) throw new IOException("已取消。");
                    app.runOnUiThread(() -> { if(!closed) status.setText("正在下载 · "+ p +"%"); });
                });
                File file = temp;
                app.runOnUiThread(() -> {
                    if (closed) { file.delete(); return; }
                    inFlight = false;
                    refresh();
                    if (!app.updateReady()) {
                        file.delete();
                        status.setText("当前有任务或已离开帧度，更新已暂停。请稍后重新检查。");
                        return;
                    }
                    clear();
                    verified = file;
                    status.setText("已验证内容、包名、版本及签名。");
                    confirm(update);
                });
            } catch (Exception e) {
                if (temp != null) temp.delete();
                failed(e.getMessage()!=null && e.getMessage().contains("签名")
                        ? e.getMessage() : "下载或校验失败，已保留现有版本。");
            }
        });
    }

    private void confirm(ReleaseApk update) {
        boolean permitted = app.getPackageManager().canRequestPackageInstalls();
        AlertDialog dialog = new AlertDialog.Builder(app).setTitle("安装 " + update.version + "？")
                .setMessage(permitted ? "将打开系统安装器。覆盖升级会保留设置、预设与兼容断点。"
                : "请先在系统中允许帧度安装应用。返回后请再次确认。")
                .setNegativeButton("取消", (d,w) -> clear())
                .setPositiveButton(permitted ? "打开系统安装器" : "前往设置", (d,w) -> {
                    if (!app.updateReady() || verified == null) { clear(); return; }
                    try {
                        if (!permitted) {
                            awaitingPermission = update;
                            app.startActivityForResult(new Intent(Settings.ACTION_MANAGE_UNKNOWN_APP_SOURCES,
                                    Uri.parse("package:" + app.getPackageName())), INSTALL);
                            return;
                        }
                        Uri uri = UpdateFiles.getUriForFile(app,app.getPackageName()+".updates",verified);
                        Intent install = new Intent(Intent.ACTION_VIEW)
                                .setDataAndType(uri,"application/vnd.android.package-archive")
                                .addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION)
                                .putExtra(Intent.EXTRA_RETURN_RESULT, true);
                        android.content.pm.ResolveInfo match = app.getPackageManager().resolveActivity(install,
                                android.content.pm.PackageManager.MATCH_DEFAULT_ONLY | android.content.pm.PackageManager.MATCH_SYSTEM_ONLY);
                        if (match == null || match.activityInfo == null ||
                                (match.activityInfo.applicationInfo.flags & android.content.pm.ApplicationInfo.FLAG_SYSTEM)==0)
                            throw new IllegalStateException();
                        install.setClassName(match.activityInfo.packageName,match.activityInfo.name);
                        waiting = true;
                        refresh();
                        app.startActivityForResult(install, INSTALL);
                    } catch (RuntimeException e) {
                        awaitingPermission = null;
                        waiting = false;
                        clear();
                        refresh();
                        status.setText("无法打开系统安装器，请从官方发布页手动升级。");
                    }
                }).create();
        dialog.setOnCancelListener(d -> clear());
        dialog.show();
    }

    private ReleaseApk awaitingPermission;
    boolean returned(int code) {
        if (code != INSTALL) return false;
        waiting = false;
        ReleaseApk update = awaitingPermission;
        awaitingPermission = null;
        if (update != null && app.getPackageManager().canRequestPackageInstalls()) {
            menu.post(() -> {
                if (app.updateReady() && verified != null) confirm(update);
                else clear();
            });
        } else {
            clear();
            status.setText("未安装更新。已保留当前版本和任务。");
        }
        refresh();
        return true;
    }

    private void failed(String message) {
        app.runOnUiThread(() -> {
            if (!closed) {
                status.setText(message);
                inFlight = false;
                refresh();
            }
        });
    }
    private void clear() {
        if (verified != null) verified.delete();
        verified = null;
    }
    void close() {
        closed = true;
        network.shutdownNow();
        if (!waiting) clear();
    }
}
