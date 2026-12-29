package org.frameshrink.systemcodec;

import android.content.Context;
import android.content.pm.PackageInfo;
import android.content.pm.PackageManager;
import android.content.pm.Signature;

import org.json.JSONArray;
import org.json.JSONObject;

import java.io.ByteArrayOutputStream;
import java.io.File;
import java.io.FileOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.net.URL;
import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;
import java.util.Locale;
import java.util.regex.Matcher;
import java.util.regex.Pattern;
import javax.net.ssl.HttpsURLConnection;

/** Only release metadata and an explicitly selected APK use network access. */
final class ReleaseApk {
    private static final String REPO = "BCSDL/FrameShrink";
    static final String SITE = "https://github.com/" + REPO + "/releases/";
    private static final String INDEX = "https://api.github.com/repos/" + REPO + "/releases?per_page=50";
    static final long LIMIT = 192L * 1024 * 1024;
    private static final Pattern TAG = Pattern.compile("v(0|[1-9][0-9]{0,2})\\.(0|[1-9][0-9]{0,2})\\.(0|[1-9][0-9]{0,2})");

    final long code, bytes;
    final boolean signed, preview;
    final String version, url, digest, notes;

    private ReleaseApk(String tag, long code, boolean preview, boolean signed, String url,
                       String digest, long bytes, String notes) {
        this.version = tag.substring(1);
        this.code = code;
        this.preview = preview;
        this.signed = signed;
        this.url = url;
        this.digest = digest;
        this.bytes = bytes;
        this.notes = notes;
    }

    static ReleaseApk select(JSONArray releases, long current, boolean includePreview) {
        ReleaseApk best = null;
        for (int i = 0; i < releases.length(); i++) {
            JSONObject item = releases.optJSONObject(i);
            if (item == null || item.optBoolean("draft", true)) continue;
            boolean preview = item.optBoolean("prerelease",true);
            if (preview && !includePreview) continue;
            String tag = item.optString("tag_name");
            Matcher m = TAG.matcher(tag);
            if (!m.matches()) continue;
            long code = Long.parseLong(m.group(1))*1000000 + Long.parseLong(m.group(2))*1000
                    + Long.parseLong(m.group(3));
            if (code <= current || best != null && code < best.code) continue;
            JSONArray assets = item.optJSONArray("assets");
            if (assets == null) continue;
            String prefix = "FrameShrink-" + tag.substring(1) + "-android-system-";
            for (int j = 0; j < assets.length(); j++) {
                JSONObject asset = assets.optJSONObject(j);
                if (asset == null || !"uploaded".equals(asset.optString("state"))) continue;
                String name = asset.optString("name");
                boolean signed = name.equals(prefix + "signed.apk");
                if (!signed && !name.equals(prefix + "unsigned.apk")) continue;
                if (best != null && code == best.code && (best.signed || !signed)) continue;
                String url = SITE + "download/" + tag + "/" + name;
                String digest = asset.optString("digest");
                long bytes = asset.optLong("size", -1);
                if (!url.equals(asset.optString("browser_download_url")) ||
                        !digest.matches("sha256:[0-9a-f]{64}") || bytes <= 0 || bytes > LIMIT) continue;
                String notes = item.optString("body","");
                if (notes.length() > 1200) notes = notes.substring(0,1200) + "…";
                best = new ReleaseApk(tag,code,preview,signed,url,digest.substring(7),bytes,notes);
            }
        }
        return best;
    }

    private static boolean trusted(URL url) {
        String host = url.getHost().toLowerCase(Locale.ROOT);
        return "https".equals(url.getProtocol()) && url.getUserInfo() == null
                && (url.getPort() == -1 || url.getPort() == 443) &&
                ("github.com".equals(host) || "api.github.com".equals(host)
                || "release-assets.githubusercontent.com".equals(host)
                || "objects.githubusercontent.com".equals(host)
                || "github-releases.githubusercontent.com".equals(host));
    }

    private static HttpsURLConnection open(String address) throws IOException {
        URL url = new URL(address);
        for (int redirects = 0; redirects < 5; redirects++) {
            if (!trusted(url)) break;
            HttpsURLConnection c = (HttpsURLConnection)url.openConnection();
            c.setInstanceFollowRedirects(false);
            c.setConnectTimeout(12000);
            c.setReadTimeout(20000);
            c.setUseCaches(false);
            c.setRequestProperty("User-Agent", "FrameShrink-Android");
            try {
                int status = c.getResponseCode();
                if (status == 200) return c;
                String next = c.getHeaderField("Location");
                if (next == null || !(status == 301 || status == 302 || status == 303 ||
                        status == 307 || status == 308))
                    throw new IOException("GitHub 请求失败 · HTTP " + status);
                url = new URL(url, next);
            } catch (IOException | RuntimeException e) {
                c.disconnect();
                throw e;
            }
            c.disconnect();
        }
        throw new IOException("更新地址无效。");
    }

    static ReleaseApk check(long current, boolean includePreview) throws Exception {
        HttpsURLConnection c = open(INDEX);
        try (InputStream in = c.getInputStream(); ByteArrayOutputStream out = new ByteArrayOutputStream()) {
            byte[] buffer = new byte[16384];
            for (int n; (n = in.read(buffer)) >= 0;) {
                if (out.size() + n > 4 * 1024 * 1024) throw new IOException("版本记录过大。");
                out.write(buffer, 0, n);
            }
            return select(new JSONArray(out.toString(StandardCharsets.UTF_8.name())),current,includePreview);
        } finally {
            c.disconnect();
        }
    }

    interface Progress { void publish(int percent) throws IOException; }

    void download(Context context, File target, Progress progress) throws IOException {
        if (!signed || !url.startsWith(SITE + "download/")) throw new IOException("缺少正式签名包。");
        HttpsURLConnection c = open(url);
        try (InputStream in = c.getInputStream()) {
            receive(in, target, progress);
            verifyPackage(context, target);
        } finally {
            c.disconnect();
        }
    }

    void receive(InputStream input, File target, Progress progress) throws IOException {
        MessageDigest hash = PendingExport.sha();
        try (FileOutputStream out = new FileOutputStream(target)) {
            byte[] chunk = new byte[64 * 1024];
            long count = 0;
            int last = -1;
            for (int n; (n = input.read(chunk)) >= 0;) {
                count += n;
                if (count > bytes) throw new IOException("安装包超出标注大小。");
                int percent = (int)(100 * count / bytes);
                if (percent != last || Thread.currentThread().isInterrupted()) progress.publish(percent);
                last = percent;
                hash.update(chunk,0,n);
                out.write(chunk,0,n);
            }
            if (count != bytes || !digest.equals(PendingExport.hex(hash.digest())))
                throw new IOException("安装包大小或 SHA-256 校验失败。");
            out.getFD().sync();
        }
    }

    static PackageInfo installed(Context context) {
        try {
            return context.getPackageManager().getPackageInfo(context.getPackageName(),
                    PackageManager.GET_SIGNING_CERTIFICATES);
        } catch (PackageManager.NameNotFoundException e) {
            throw new IllegalStateException(e);
        }
    }

    void verifyPackage(Context context, File target) throws IOException {
        PackageInfo current = installed(context);
        // EMUI on Android 10 only populates archive signingInfo when both flags are set.
        // Compare modern content signers exclusively, never trust a legacy signature alone.
        @SuppressWarnings("deprecation")
        PackageInfo next = context.getPackageManager().getPackageArchiveInfo(
                target.getAbsolutePath(), PackageManager.GET_SIGNING_CERTIFICATES | PackageManager.GET_SIGNATURES);
        if (next == null || !context.getPackageName().equals(next.packageName) ||
                !version.equals(next.versionName) || code != next.getLongVersionCode() ||
                code <= current.getLongVersionCode() || current.signingInfo == null || next.signingInfo == null)
            throw new IOException("安装包标识、版本或签名无效。");
        Signature[] oldKeys = current.signingInfo.getApkContentsSigners();
        Signature[] newKeys = next.signingInfo.getApkContentsSigners();
        if (oldKeys == null || newKeys == null || oldKeys.length != 1 || newKeys.length != 1 ||
                !oldKeys[0].equals(newKeys[0]))
            throw new IOException("签名与当前应用不同。请使用原签名密钥覆盖升级，切勿卸载或清除数据。");
    }
}
