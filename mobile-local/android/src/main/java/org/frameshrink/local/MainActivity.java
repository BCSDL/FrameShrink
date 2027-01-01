package org.frameshrink.local;

import android.app.Activity;
import android.app.AlertDialog;
import android.content.ClipData;
import android.content.Intent;
import android.net.Uri;
import android.os.Bundle;
import android.util.Base64;
import android.webkit.JavascriptInterface;
import android.webkit.ValueCallback;
import android.webkit.WebChromeClient;
import android.webkit.WebResourceRequest;
import android.webkit.WebResourceResponse;
import android.webkit.WebSettings;
import android.webkit.WebView;
import android.webkit.WebViewClient;
import android.widget.FrameLayout;
import android.widget.ScrollView;
import android.widget.TextView;

import org.json.JSONObject;

import java.io.ByteArrayInputStream;
import java.io.FileNotFoundException;
import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.io.BufferedReader;
import java.io.InputStreamReader;
import java.nio.charset.StandardCharsets;
import java.util.Collections;
import java.util.HashSet;
import java.util.Locale;
import java.util.Map;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;

/** Packaged local site. Only selected content URIs cross the activity boundary. */
public final class MainActivity extends Activity {
    private static final String ORIGIN = "https://frameshrink.invalid";
    private static final String PAGE = ORIGIN + "/index.html";
    private static final int OPEN_VIDEO = 1, CREATE_RESULT = 2, CHUNK = 65536;
    private static final long MAX_OUTPUT = 128L * 1024 * 1024;
    private WebView web;
    private FrameLayout root;
    private EditorEngine engine;
    private ValueCallback<Uri[]> inputCallback;
    private final HashSet<Uri> inputUris = new HashSet<>();
    private boolean choosingOutput;
    private long length;
    private AlertDialog saving;
    private final ExecutorService writer = Executors.newSingleThreadExecutor();
    // Accessed exclusively by the writer thread.
    private OutputStream destination;

    @Override public void onCreate(Bundle state) {
        super.onCreate(state);
        try { engine = new EditorEngine(this); }
        catch (IOException e) { throw new IllegalStateException("本地资源不可用",e); }
        root = new FrameLayout(this);
        web = new WebView(this);
        root.addView(web);
        root.setOnApplyWindowInsetsListener((view, insets) -> {
            view.setPadding(insets.getSystemWindowInsetLeft(), insets.getSystemWindowInsetTop(),
                    insets.getSystemWindowInsetRight(), insets.getSystemWindowInsetBottom());
            return insets;
        });
        setContentView(root);
        WebSettings settings = web.getSettings();
        settings.setJavaScriptEnabled(true);
        settings.setAllowFileAccess(false);
        settings.setAllowContentAccess(true);  // Reading a URI explicitly returned by the picker.
        settings.setMixedContentMode(WebSettings.MIXED_CONTENT_NEVER_ALLOW);
        settings.setAllowUniversalAccessFromFileURLs(false);
        web.setWebViewClient(new WebViewClient() {
            @Override public boolean shouldOverrideUrlLoading(WebView view, WebResourceRequest request) {
                if ((ORIGIN + "/licenses/THIRD_PARTY.txt").equals(request.getUrl().toString())) {
                    showNotices();
                    return true;
                }
                return !PAGE.equals(request.getUrl().toString());
            }
            @Override public WebResourceResponse shouldInterceptRequest(WebView view, WebResourceRequest request) {
                Uri uri = request.getUrl();
                String path = uri.getPath();
                if (!"https".equals(uri.getScheme()) || !"frameshrink.invalid".equals(uri.getAuthority())
                        || !"GET".equals(request.getMethod()) || path == null
                        || !path.matches("/(?:vendor/)?[a-zA-Z0-9_.-]+") || path.contains("..")) {
                    return denied();
                }
                try {
                    InputStream stream = engine.open(MainActivity.this, path.substring(1));
                    Map<String, String> policy = Collections.singletonMap("Content-Security-Policy",
                            "default-src 'self'; script-src 'self' 'wasm-unsafe-eval'; worker-src 'self' blob:; "
                                    + "connect-src 'self' blob:; frame-src 'none'; object-src 'none'; base-uri 'none'");
                    return new WebResourceResponse(mime(path), null, 200, "OK", policy, stream);
                } catch (IOException e) { return denied(); }
            }
        });
        web.setWebChromeClient(new WebChromeClient() {
            @Override public boolean onShowFileChooser(WebView view, ValueCallback<Uri[]> callback, FileChooserParams params) {
                if (inputCallback != null) inputCallback.onReceiveValue(null);
                inputCallback = callback;
                Intent pick = new Intent(Intent.ACTION_OPEN_DOCUMENT).addCategory(Intent.CATEGORY_OPENABLE)
                        .putExtra(Intent.EXTRA_ALLOW_MULTIPLE, params.getMode() == FileChooserParams.MODE_OPEN_MULTIPLE)
                        .setType("*/*").putExtra(Intent.EXTRA_MIME_TYPES,
                                new String[]{"video/*", "application/octet-stream", "application/x-matroska"});
                try { startActivityForResult(pick, OPEN_VIDEO); }
                catch (RuntimeException e) { callback.onReceiveValue(null); inputCallback = null; }
                return true;
            }
        });
        web.addJavascriptInterface(new ExportBridge(), "FrameShrinkFiles");
        if (engine.ready()) web.loadUrl(PAGE);
        else offerEngine("");
    }

    private void offerEngine(String message) {
        new AlertDialog.Builder(this).setTitle("安装本地编辑引擎")
                .setMessage(message + "首次从 npm 的公共 CDN 下载约 31 MiB，并校验 SHA-256。此后可离线使用，所选视频在手机内处理。")
                .setNegativeButton("退出",(d,w)->finish()).setOnCancelListener(d->finish())
                .setPositiveButton("下载并打开",(d,w)->{
                    TextView progress=new TextView(this);
                    progress.setPadding(32,48,32,32);
                    progress.setText("正在下载并校验编辑引擎…");
                    web.setVisibility(android.view.View.GONE);
                    root.addView(progress);
                    writer.execute(()->{
                        try {
                            engine.install();
                            runOnUiThread(()->{
                                if (!isDestroyed() && web!=null) {
                                    root.removeView(progress);
                                    web.setVisibility(android.view.View.VISIBLE);
                                    web.loadUrl(PAGE);
                                }
                            });
                        } catch (IOException e) {
                            runOnUiThread(()->{ if (!isDestroyed()) { root.removeView(progress); offerEngine("下载失败："+e.getMessage()+"。\n"); } });
                        }
                    });
                }).show();
    }

    private void showNotices() {
        StringBuilder text = new StringBuilder();
        try {
            for (String file : new String[]{"THIRD_PARTY.txt", "FrameShrink-MIT.txt",
                    "ffmpeg-wasm-MIT.txt", "FFmpeg-GPLv2.txt"}) {
                try (BufferedReader lines = new BufferedReader(new InputStreamReader(
                        getAssets().open("licenses/" + file), StandardCharsets.UTF_8))) {
                    text.append(file).append("\n\n");
                    String line;
                    while ((line = lines.readLine()) != null) text.append(line).append('\n');
                    text.append('\n');
                }
            }
        } catch (IOException e) { text.append("无法读取许可文件。"); }
        ScrollView scroll = new ScrollView(this);
        TextView content = new TextView(this);
        int margin = (int)(16 * getResources().getDisplayMetrics().density);
        content.setPadding(margin, margin, margin, margin);
        content.setTextIsSelectable(true);
        content.setText(text);
        scroll.addView(content);
        new AlertDialog.Builder(this).setTitle("开源组件与许可").setView(scroll)
                .setPositiveButton("返回", null).show();
    }

    private static String mime(String path) {
        if (path.endsWith(".js")) return "text/javascript";
        if (path.endsWith(".css")) return "text/css";
        if (path.endsWith(".wasm")) return "application/wasm";
        if (path.endsWith(".png")) return "image/png";
        if (path.endsWith(".webmanifest")) return "application/manifest+json";
        return "text/html";
    }

    private static WebResourceResponse denied() {
        return new WebResourceResponse("text/plain", "utf-8", 404, "Not Found", Collections.emptyMap(),
                new ByteArrayInputStream(new byte[0]));
    }

    private final class ExportBridge {
        @JavascriptInterface public void chooseOutput(String filename, String type, long size) {
            runOnUiThread(() -> {
                if (web == null || !PAGE.equals(web.getUrl()) || choosingOutput || size <= 0 || size > MAX_OUTPUT) return;
                String safeName = filename == null ? "video.mp4" : filename.replaceAll("[\\\\/:*?\"<>|\\p{Cntrl}]", "_");
                if (safeName.isEmpty()) safeName = "video.mp4";
                String mime = "application/octet-stream";
                if (type != null && type.matches("video/[A-Za-z0-9.+_-]+")) mime = type;
                else if (safeName.toLowerCase(Locale.ROOT).endsWith(".zip")) mime = "application/zip";
                else if (safeName.toLowerCase(Locale.ROOT).endsWith(".mov")) mime = "video/quicktime";
                else if (safeName.toLowerCase(Locale.ROOT).endsWith(".m4v")) mime = "video/mp4";
                else if (safeName.toLowerCase(Locale.ROOT).endsWith(".mkv")) mime = "video/x-matroska";
                else if (safeName.toLowerCase(Locale.ROOT).endsWith(".mp4")) mime = "video/mp4";
                Intent create = new Intent(Intent.ACTION_CREATE_DOCUMENT).addCategory(Intent.CATEGORY_OPENABLE)
                        .setType(mime).putExtra(Intent.EXTRA_TITLE, safeName);
                length = size;
                choosingOutput = true;
                try { startActivityForResult(create, CREATE_RESULT); }
                catch (RuntimeException e) { finishSaving("无法打开系统保存面板。"); }
            });
        }
        @JavascriptInterface public void chunk(long offset, String encoded) {
            runOnUiThread(() -> acceptChunk(offset, encoded));
        }
    }

    private long pendingOffset = -1;
    private int pendingLength;

    private void requestChunk(long offset) {
        if (web == null || !choosingOutput) return;
        pendingOffset = offset;
        pendingLength = (int)Math.min(CHUNK, length - offset);
        // evaluateJavascript does not await a JavaScript Promise. Deliver the result through the bridge.
        web.evaluateJavascript("window.frameShrinkExportChunk(" + offset + "," + pendingLength + ")"
                + ".then(s=>FrameShrinkFiles.chunk(" + offset + ",s),()=>FrameShrinkFiles.chunk("
                + offset + ",''))", null);
    }

    private void acceptChunk(long offset, String encoded) {
        if (!choosingOutput || saving == null || offset < 0 || offset != pendingOffset) return;
        pendingOffset = -1;
        final int expected = pendingLength;
        final long total = length;
        writer.execute(() -> {
            try {
                if (encoded == null || encoded.length() != 4 * ((expected + 2) / 3)) throw new IOException();
                byte[] bytes = Base64.decode(encoded, Base64.DEFAULT);
                if (bytes.length != expected) throw new IOException();
                destination.write(bytes);
                long next = offset + bytes.length;
                if (next < total) runOnUiThread(() -> requestChunk(next));
                else {
                    destination.close();
                    destination = null;
                    runOnUiThread(() -> finishSaving("已保存成品。"));
                }
            } catch (IOException | IllegalArgumentException e) { failSave(); }
        });
    }

    @Override protected void onActivityResult(int request, int result, Intent data) {
        super.onActivityResult(request, result, data);
        Uri uri = result == RESULT_OK && data != null ? data.getData() : null;
        if (uri != null && !"content".equals(uri.getScheme())) uri = null;
        if (request == OPEN_VIDEO && inputCallback != null) {
            ClipData picked = result == RESULT_OK && data != null ? data.getClipData() : null;
            Uri[] files = uri == null ? null : new Uri[]{uri};
            if (picked != null && picked.getItemCount() > 0) {
                files = new Uri[picked.getItemCount()];
                for (int i = 0; i < files.length; i++) {
                    Uri item = picked.getItemAt(i).getUri();
                    if (item == null || !"content".equals(item.getScheme())) { files = null; break; }
                    files[i] = item;
                }
            }
            if (files != null) Collections.addAll(inputUris, files);
            inputCallback.onReceiveValue(files);
            inputCallback = null;
        } else if (request == CREATE_RESULT && choosingOutput) {
            if (uri == null) { finishSaving("已取消保存，可再次选择位置。"); return; }
            if (inputUris.contains(uri)) { finishSaving("请为成品选择新文件。"); return; }
            final Uri selected = uri;
            saving = new AlertDialog.Builder(this).setMessage("正在保存成品…").setCancelable(false).show();
            writer.execute(() -> {
                try {
                    destination = getContentResolver().openOutputStream(selected, "wt");
                    if (destination == null) throw new FileNotFoundException();
                    runOnUiThread(() -> requestChunk(0));
                } catch (IOException | SecurityException e) { failSave(); }
            });
        }
    }

    private void failSave() {
        closeDestination();
        runOnUiThread(() -> finishSaving("保存失败，目标文件可能不完整。"));
    }
    private void finishSaving(String message) {
        pendingOffset = -1;
        choosingOutput = false;
        if (saving != null) { saving.dismiss(); saving = null; }
        if (web != null) web.evaluateJavascript("window.frameShrinkExportStatus(" + JSONObject.quote(message) + ")", null);
    }
    private void closeDestination() {
        if (destination != null) {
            try { destination.close(); } catch (IOException ignored) { }
            destination = null;
        }
    }
    @Override protected void onDestroy() {
        if (inputCallback != null) inputCallback.onReceiveValue(null);
        choosingOutput = false;
        if (saving != null) saving.dismiss();
        web.removeJavascriptInterface("FrameShrinkFiles");
        web.destroy();
        web = null;
        writer.execute(this::closeDestination);
        writer.shutdown();
        super.onDestroy();
    }
}
