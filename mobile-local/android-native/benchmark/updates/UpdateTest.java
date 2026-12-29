package org.frameshrink.systemcodec;

import android.content.Context;
import android.content.Intent;
import android.content.pm.PackageManager;
import android.net.Uri;
import org.json.JSONArray;
import org.json.JSONObject;
import java.io.ByteArrayInputStream;
import java.io.File;
import java.io.IOException;

/** Runs on-device in the isolated instrumentation package, without a network or installer launch. */
final class UpdateTest {
    private static final String VERSION = "0.2.16";
    private static final byte[] PAYLOAD = {1, 2, 3};

    private static JSONObject release(String version, boolean signed, boolean preview) throws Exception {
        String name = "FrameShrink-" + version + "-android-system-" + (signed ? "signed" : "unsigned") + ".apk";
        JSONObject asset = new JSONObject().put("name", name).put("state", "uploaded")
                .put("digest", "sha256:" + PendingExport.hex(PendingExport.sha().digest(PAYLOAD)))
                .put("size", PAYLOAD.length)
                .put("browser_download_url", ReleaseApk.SITE + "download/v" + version + "/" + name);
        return new JSONObject().put("draft", false).put("prerelease", preview)
                .put("tag_name", "v" + version).put("assets", new JSONArray().put(asset));
    }

    static void verify(Context app, File apk, boolean installed) throws Exception {
        JSONObject next = release(VERSION, true, false);
        JSONArray index = new JSONArray().put(release(VERSION, false, false)).put(next)
                .put(release("0.2.17", true, true)).put(release("0.2.18", true, false).put("draft", true));
        ReleaseApk chosen = ReleaseApk.select(index, 2014, false);
        if (chosen == null || chosen.preview || !chosen.signed || !VERSION.equals(chosen.version)
                || ReleaseApk.select(index, 2016, false) != null || ReleaseApk.select(index, 2014, true).code != 2017)
            throw new IOException("Channel, version, signed APK or draft selection failed");
        JSONObject bad = release(VERSION, true, false);
        JSONObject asset = bad.getJSONArray("assets").getJSONObject(0);
        String validUrl = asset.getString("browser_download_url");
        asset.put("browser_download_url", validUrl.replace("github.com", "github.com.invalid"));
        if (ReleaseApk.select(new JSONArray().put(bad), 0, true) != null)
            throw new IOException("Untrusted URL accepted");
        asset.put("browser_download_url", validUrl).put("size", ReleaseApk.LIMIT + 1);
        if (ReleaseApk.select(new JSONArray().put(bad), 0, true) != null)
            throw new IOException("Oversized package accepted");
        File target = File.createTempFile("test", ".apk", app.getCacheDir());
        try {
            chosen.receive(new ByteArrayInputStream(PAYLOAD), target, p -> {});
            for (byte[] invalid : new byte[][]{{1}, {1,2,4}, {1,2,3,4}}) {
                try { chosen.receive(new ByteArrayInputStream(invalid), target, p -> {}); }
                catch (IOException expected) { continue; }
                throw new IOException("Corrupt package accepted");
            }
        } finally { target.delete(); }
        if (!installed) {
            chosen.verifyPackage(app, apk);
        } else {
            Intent intent = new Intent(Intent.ACTION_VIEW).setDataAndType(
                    Uri.parse("content://" + app.getPackageName() + ".updates/packages/sample.apk"),
                    "application/vnd.android.package-archive");
            if (app.getPackageManager().resolveActivity(intent,
                    PackageManager.MATCH_DEFAULT_ONLY | PackageManager.MATCH_SYSTEM_ONLY) == null)
                throw new IOException("System installer missing");
            try { chosen.verifyPackage(app, apk); }
            catch (IOException expected) { return; }
            throw new IOException("Same-version package accepted");
        }
    }
}
