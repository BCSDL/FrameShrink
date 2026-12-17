package org.frameshrink.systemcodec;

import java.io.IOException;
import java.util.function.BooleanSupplier;
import java.util.function.IntConsumer;

/** The system-codec APK has no dependency on FFmpegKit. */
final class NativeEngine {
    static final boolean INCLUDED = false;
    static String report() { return ""; }
    void cancel() {}
    void encode(MkvJob input, MediaCheck before, int bitrate, BooleanSupplier stopped,
                IntConsumer progress) throws IOException {
        throw new IOException("此版本未附带 FFmpeg。");
    }
}
