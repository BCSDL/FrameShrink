package org.frameshrink.local;

import android.content.Context;
import java.io.*;
import java.net.URL;
import java.nio.file.*;
import java.security.MessageDigest;
import java.security.NoSuchAlgorithmException;
import java.util.Arrays;
import javax.net.ssl.HttpsURLConnection;

/** Optional pinned runtime, installed exclusively in app-private storage. */
final class EditorEngine {
    static final String VERSION = "0.12.10";
    private static final String[] FILES = {"ffmpeg-core.js", "ffmpeg-core.wasm"};
    private static final String[] HASHES = {
        "67a48f11645f85439f3fde4f2119042c16b374b910206b7a7a24f342e28dcae3",
        "9f57947a5bd530d8f00c5b3f2cb2a3492faa7e5d823315342d6a8656d0a6b7b7"
    };
    private static final int[] SIZES = {111804, 32232419};
    private final File directory;
    final boolean bundled;

    EditorEngine(Context app) throws IOException {
        directory = new File(app.getFilesDir(), "ffmpeg-core-" + VERSION);
        bundled = Arrays.asList(app.getAssets().list("vendor")).contains(FILES[1]);
    }
    boolean ready() {
        if (bundled) return true;
        for (int i=0; i<FILES.length; i++)
            if (new File(directory, FILES[i]).length() != SIZES[i]) return false;
        return true;
    }
    InputStream open(Context app, String path) throws IOException {
        if (!bundled) {
            for (String name : FILES)
                if (path.equals("vendor/"+name)) return new FileInputStream(new File(directory,name));
        }
        return app.getAssets().open(path);
    }
    void install() throws IOException {
        Files.createDirectories(directory.toPath());
        for (int i=0; i<FILES.length; i++) {
            Path tmp = Files.createTempFile(directory.toPath(), "download-", ".part");
            try {
                IOException last = null;
                for (String base : new String[]{"https://cdn.jsdelivr.net/npm/", "https://unpkg.com/"}) {
                    try {
                        fetch(base+"@ffmpeg/core@"+VERSION+"/dist/esm/"+FILES[i],tmp,i);
                        last = null; break;
                    } catch (IOException e) { last = e; }
                }
                if (last != null) throw last;
                Files.move(tmp, new File(directory,FILES[i]).toPath(), StandardCopyOption.REPLACE_EXISTING,
                        StandardCopyOption.ATOMIC_MOVE);
            } finally { Files.deleteIfExists(tmp); }
        }
    }
    private static void fetch(String url, Path dest, int i) throws IOException {
        HttpsURLConnection connection = (HttpsURLConnection)new URL(url).openConnection();
        connection.setConnectTimeout(15000);
        connection.setReadTimeout(30000);
        connection.setInstanceFollowRedirects(false);
        try {
            if (connection.getResponseCode()!=200) throw new IOException("下载服务未返回文件");
            MessageDigest hash;
            try { hash=MessageDigest.getInstance("SHA-256"); }
            catch (NoSuchAlgorithmException e) { throw new IOException(e); }
            int length=0;
            try (InputStream in=connection.getInputStream(); OutputStream out=Files.newOutputStream(dest)) {
                byte[] buffer=new byte[65536]; int count;
                while ((count=in.read(buffer))!=-1) {
                    length+=count;
                    if (length>SIZES[i]) throw new IOException("组件长度不符");
                    hash.update(buffer,0,count); out.write(buffer,0,count);
                }
            }
            StringBuilder hex=new StringBuilder();
            for (byte b:hash.digest()) hex.append(String.format(java.util.Locale.ROOT,"%02x", b & 255));
            if (length!=SIZES[i] || !hex.toString().equals(HASHES[i])) throw new IOException("组件 SHA-256 校验失败");
        } finally { connection.disconnect(); }
    }
}
