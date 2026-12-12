package org.frameshrink.systemcodec;

import android.content.Context;
import android.graphics.Bitmap;
import android.media.MediaExtractor;
import android.media.MediaFormat;
import android.media.MediaMetadataRetriever;
import android.net.Uri;
import java.io.File;
import java.io.IOException;
import java.util.function.BooleanSupplier;

/** Estimate the encoder's rate error on a window selected from real source frames. */
final class NpuPlanner {
    static final int WINDOWS = 7;
    static final long TRIAL_MS = 10_000;
    private static final int SIDE = 16, INNER = SIDE - 2;

    private static native float[] edges(float[] thumbnails);

    static final class Window {
        final long startMs;
        final double score;
        Window(long startMs, double score) { this.startMs = startMs; this.score = score; }
    }

    static Window choose(Context context, Uri source, long durationUs, boolean cpu, BooleanSupplier stopped)
            throws IOException {
        if (!cpu) System.loadLibrary("frameshrink_edges");
        float[] thumbnails = new float[WINDOWS * 2 * SIDE * SIDE];
        long[] times = new long[WINDOWS];
        MediaMetadataRetriever retriever = new MediaMetadataRetriever();
        try {
            retriever.setDataSource(context, source);
            for (int i = 0; i < WINDOWS; i++) {
                times[i] = (long)((i + .5) / WINDOWS * durationUs);
                for (int j = 0; j < 2; j++) {
                    if (stopped.getAsBoolean()) throw new IOException("已取消");
                    Bitmap bitmap = retriever.getScaledFrameAtTime(times[i] + j * 250_000L,
                            MediaMetadataRetriever.OPTION_CLOSEST, SIDE, SIDE);
                    if (bitmap == null) throw new IOException("无法提取缩略图");
                    Bitmap square = null;
                    try {
                        square = Bitmap.createScaledBitmap(bitmap, SIDE, SIDE, true);
                        int[] pixels = new int[SIDE * SIDE];
                        square.getPixels(pixels, 0, SIDE, 0, 0, SIDE, SIDE);
                        int offset = (2 * i + j) * SIDE * SIDE;
                        for (int p = 0; p < pixels.length; p++) {
                            int rgb = pixels[p];
                            int luma = (54 * ((rgb >> 16) & 255) + 183 * ((rgb >> 8) & 255) + 19 * (rgb & 255) + 128) >> 8;
                            thumbnails[offset + p] = luma / 256f;
                        }
                    } finally {
                        if (square != null && square != bitmap) square.recycle();
                        bitmap.recycle();
                    }
                }
            }
        } finally { retriever.release(); }
        float[] field = cpu ? referenceEdges(thumbnails) : edges(thumbnails);
        if (field == null) throw new IOException("华为 ipuadaptor 未完成推理");
        double[] scores = new double[WINDOWS];
        double mean = 0;
        int area = INNER * INNER;
        for (int i = 0; i < WINDOWS; i++) {
            for (int j = 0; j < area; j++) {
                float a = field[2 * i * area + j], b = field[(2 * i + 1) * area + j];
                scores[i] += (.5 * (Math.abs(a) + Math.abs(b)) + Math.abs(a - b)) / area;
            }
            mean += scores[i] / WINDOWS;
        }
        int best = 0;
        for (int i = 1; i < WINDOWS; i++) {
            if (Math.abs(scores[i] - mean) < Math.abs(scores[best] - mean)) best = i;
        }
        long start = Math.max(0, Math.min(durationUs / 1000 - TRIAL_MS, times[best] / 1000 - TRIAL_MS / 2));
        return new Window(start, scores[best]);
    }

    private static float[] referenceEdges(float[] input) {
        int count = input.length / (SIDE * SIDE);
        float[] result = new float[count * INNER * INNER];
        for (int n = 0; n < count; n++)
            for (int y = 0; y < INNER; y++)
                for (int x = 0; x < INNER; x++) {
                    int i = n * SIDE * SIDE + y * SIDE + x;
                    result[n * INNER * INNER + y * INNER + x] = input[i+2] - input[i] +
                            2 * (input[i+SIDE+2] - input[i+SIDE]) + input[i+2*SIDE+2] - input[i+2*SIDE];
                }
        return result;
    }

    static int calibratedRate(File trial, int requested, BooleanSupplier stopped) throws IOException {
        MediaExtractor ex = new MediaExtractor();
        try {
            ex.setDataSource(trial.getAbsolutePath());
            for (int i = 0; i < ex.getTrackCount(); i++) {
                MediaFormat fmt = ex.getTrackFormat(i);
                if (!"video/avc".equals(fmt.getString(MediaFormat.KEY_MIME))) continue;
                ex.selectTrack(i);
                long us = fmt.getLong(MediaFormat.KEY_DURATION);
                long bytes = 0;
                // Exclude start-up IDR and encoder drain. Use the stable inner eight seconds.
                while (ex.getSampleTrackIndex() >= 0) {
                    if (stopped.getAsBoolean()) throw new IOException("已取消");
                    long pts = ex.getSampleTime();
                    if (pts >= 1_000_000 && pts < us - 1_000_000) bytes += ex.getSampleSize();
                    if (!ex.advance()) break;
                }
                if (us < 9_000_000 || us > 11_000_000 || bytes <= 0) throw new IOException("样片时长或数据异常");
                double measured = bytes * 8_000_000d / (us - 2_000_000);
                // The base budget already reserves mux overhead. A bounded extra margin
                // accounts for estimating the encoder's rate error from just one window.
                double factor = Math.min(1., Math.max(.75, requested / measured * .985));
                return Math.max(8000, (int)Math.floor(requested * factor));
            }
            throw new IOException("样片缺少视频轨道");
        } finally { ex.release(); }
    }
}
