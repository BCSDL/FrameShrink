package org.frameshrink.systemcodec.bench;

import android.content.ContentProvider;
import android.content.ContentValues;
import android.content.pm.PackageManager;
import android.database.Cursor;
import android.database.MatrixCursor;
import android.net.Uri;
import android.os.Binder;
import android.os.ParcelFileDescriptor;
import android.os.Process;
import android.provider.OpenableColumns;
import java.io.File;
import java.io.FileNotFoundException;
import java.util.List;

/** Signed benchmark clients can read one supplied fixture and write new, named test outputs. */
public final class FixtureProvider extends ContentProvider {
    public boolean onCreate() { return true; }
    private File file(Uri uri) {
        int caller = Binder.getCallingUid();
        try {
            int app = getContext().getPackageManager().getApplicationInfo("org.frameshrink.systemcodec", 0).uid;
            if (caller != Process.myUid() && (caller != app || getContext().getPackageManager().checkSignatures(caller, Process.myUid()) != PackageManager.SIGNATURE_MATCH))
                throw new SecurityException("Unexpected caller");
        } catch (PackageManager.NameNotFoundException e) { throw new SecurityException(e); }
        List<String> path = uri.getPathSegments();
        if (path.size() != 2 || !path.get(0).matches("[a-zA-Z0-9_-]{1,48}")
                || !path.get(1).matches("source(-[1-3])?[.](mp4|mkv)|events[.]jsonl|out-[0-9]+[.](mp4|mkv)"))
            throw new IllegalArgumentException("Unknown test file");
        return new File(new File(getContext().getExternalFilesDir(null), path.get(0)), path.get(1));
    }
    public Cursor query(Uri uri, String[] cols, String sel, String[] args, String order) {
        File f = file(uri);
        String[] cs = cols == null ? new String[] {OpenableColumns.DISPLAY_NAME, OpenableColumns.SIZE} : cols;
        Object[] row = new Object[cs.length];
        for (int i=0; i<cs.length; i++) {
            if (OpenableColumns.DISPLAY_NAME.equals(cs[i])) row[i]=f.getName();
            if (OpenableColumns.SIZE.equals(cs[i])) row[i]=f.length();
        }
        MatrixCursor c = new MatrixCursor(cs); c.addRow(row); return c;
    }
    public String getType(Uri uri) { return file(uri).getName().endsWith(".mkv")?"video/x-matroska":"video/mp4"; }
    public ParcelFileDescriptor openFile(Uri uri, String mode) throws FileNotFoundException {
        File f = file(uri);
        if (f.getName().matches("(source(-[1-3])?|out-[0-9]+)[.](mp4|mkv)") && "r".equals(mode))
            return ParcelFileDescriptor.open(f, ParcelFileDescriptor.MODE_READ_ONLY);
        if ((f.getName().startsWith("out-") || f.getName().equals("events.jsonl")) && mode.contains("w") && !f.exists()) {
            if (!f.getParentFile().isDirectory() && !f.getParentFile().mkdirs()) throw new FileNotFoundException("Test directory unavailable");
            return ParcelFileDescriptor.open(f, ParcelFileDescriptor.MODE_WRITE_ONLY | ParcelFileDescriptor.MODE_CREATE);
        }
        throw new FileNotFoundException("Unexpected or existing output");
    }
    public Uri insert(Uri u, ContentValues v) { throw new UnsupportedOperationException(); }
    public int update(Uri u, ContentValues v, String s, String[] a) { throw new UnsupportedOperationException(); }
    public int delete(Uri u, String s, String[] a) { throw new UnsupportedOperationException(); }
}
