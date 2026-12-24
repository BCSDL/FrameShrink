# R8 field rewriting in the asset loader/renderer factories introduced an
# unguarded reference to API 31 LogSessionId on Android 10.
-keep class androidx.media3.transformer.ExoPlayerAssetLoader { *; }
-keep class androidx.media3.transformer.ExoPlayerAssetLoader$* { *; }
-keep class org.frameshrink.systemcodec.DeviceCodecs$ExplicitFactory { *; }
-keep class org.frameshrink.systemcodec.KirinDecoder { *; }
-keepclasseswithmembernames class org.frameshrink.systemcodec.NpuPlanner {
    native <methods>;
}
-keepclasseswithmembernames class org.frameshrink.systemcodec.MkvJob {
    native <methods>;
}

-keep class org.frameshrink.systemcodec.NativeSplit { *; }
