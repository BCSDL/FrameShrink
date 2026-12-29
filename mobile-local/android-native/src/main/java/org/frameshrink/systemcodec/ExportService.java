package org.frameshrink.systemcodec;

import android.app.Notification;
import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.app.PendingIntent;
import android.app.Service;
import android.content.Context;
import android.content.Intent;
import android.content.pm.ServiceInfo;
import android.os.Build;
import android.os.IBinder;
import android.os.PowerManager;
import android.util.Log;

/** Keep a foreground-initiated export active with the display off. No idle service,
 * no auto-start and no work after the user cancels or removes the activity. */
public final class ExportService extends Service {
    private static final String CHANNEL = "frameshrink-media";
    private static final int NOTIFICATION = 104;
    // Lifecycle callbacks and the activity's begin/end calls run on the main looper.
    private static Runnable owner;
    private static int generation;
    private PowerManager.WakeLock lock;
    private int current;

    static boolean processing() { return owner != null; }
    static boolean begin(Context c, Runnable cancel) {
        if (owner != null) return false;
        owner = cancel;
        try {
            c.startForegroundService(new Intent(c,ExportService.class).putExtra("job",++generation));
            return true;
        } catch (RuntimeException e) {
            owner = null;
            Log.w("FrameShrinkExport","foreground unavailable "+e.getClass().getSimpleName());
            return false;
        }
    }
    static void end(Context c, Runnable cancel) {
        if (cancel == null || owner != cancel) return;
        owner = null;
        c.stopService(new Intent(c,ExportService.class));
    }

    @Override public int onStartCommand(Intent intent, int flags, int startId) {
        int id = intent == null ? -1 : intent.getIntExtra("job",-1);
        if (owner == null || id != generation) {
            stopSelf(startId);
            return START_NOT_STICKY;
        }
        current = id;
        try {
            NotificationManager nm = getSystemService(NotificationManager.class);
            nm.createNotificationChannel(new NotificationChannel(CHANNEL,"视频处理",NotificationManager.IMPORTANCE_LOW));
            PendingIntent open = PendingIntent.getActivity(this,0,
                    new Intent(this,MainActivity.class).addFlags(Intent.FLAG_ACTIVITY_SINGLE_TOP),
                    PendingIntent.FLAG_IMMUTABLE | PendingIntent.FLAG_UPDATE_CURRENT);
            Notification notice = new Notification.Builder(this,CHANNEL)
                    .setContentTitle("帧度正在处理视频").setSmallIcon(android.R.drawable.stat_sys_upload)
                    .setContentText("点按返回进度页面，请勿关闭应用。")
                    .setOngoing(true).setContentIntent(open).build();
            // Android 15 introduced the dedicated media-processing service type.
            int type = Build.VERSION.SDK_INT >= 35 ? ServiceInfo.FOREGROUND_SERVICE_TYPE_MEDIA_PROCESSING
                                                  : ServiceInfo.FOREGROUND_SERVICE_TYPE_DATA_SYNC;
            startForeground(NOTIFICATION,notice,type);
            if (lock == null) {
                lock = getSystemService(PowerManager.class).newWakeLock(
                        PowerManager.PARTIAL_WAKE_LOCK,"FrameShrink:MediaExport");
                lock.acquire(6L * 60 * 60 * 1000);
            }
            Log.i("FrameShrinkExport","foreground active wake="+lock.isHeld());
        } catch (RuntimeException e) {
            Log.w("FrameShrinkExport","foreground rejected "+e.getClass().getSimpleName());
            expire();
        }
        return START_NOT_STICKY;
    }

    private void expire() {
        Runnable cancel = generation == current ? owner : null;
        if (cancel != null) cancel.run();
        stopSelf();
    }
    @Override public void onTimeout(int startId, int fgsType) { expire(); }
    @Override public IBinder onBind(Intent intent) { return null; }
    @Override public void onDestroy() {
        if (lock != null && lock.isHeld()) lock.release();
        lock = null;
        stopForeground(STOP_FOREGROUND_REMOVE);
        super.onDestroy();
    }
}
