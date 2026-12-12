# R8 field rewriting in the asset loader/renderer factories introduced an
# unguarded reference to API 31 LogSessionId on Android 10.
-keep class androidx.media3.transformer.ExoPlayerAssetLoader { *; }
-keep class androidx.media3.transformer.ExoPlayerAssetLoader$* { *; }
-keepclasseswithmembernames class org.frameshrink.systemcodec.NpuPlanner {
    native <methods>;
}
