#ifndef FRAME_SHRINK_BRIDGE_H
#define FRAME_SHRINK_BRIDGE_H

#ifdef __cplusplus
extern "C" {
#endif

/* Provide a private empty folder per operation. Results are staged there.
 * All calls return zero on success or write a diagnostic to err on failure.
 * fs_extract writes video.mp4 and info.txt containing, in decimal,
 *   durationMs videoBytes audioBytes nAudio
 * followed by one line for each audio track, in order:
 *   index bytes rate channels defaultFlag isFloatPCM
 * fs_pcm exports the requested zero-based float32 track as N.pcm.
 * fs_remux copies all audio unless N.drop or N.m4a (AAC-LC, AC-3, E-AC-3)
 * is present. FFmpeg replacements also provide N.samples and N.skip as
 * decimal decoded samples and encoder delay, both per channel. Legacy PCM
 * conversion derives the input length from the original byte count.
 * The video in encodedMP4 must preserve frame count, timestamps, dimensions,
 * codec and depth, and be encoded without frame reordering. */
int fs_extract(const char *inputMKV, const char *folder, char *err, int errlen);
int fs_pcm(const char *inputMKV, const char *folder, int index, char *err, int errlen);
int fs_remux(const char *inputMKV, const char *folder, const char *encodedMP4,
             const char *outputMKV, char *err, int errlen);

#ifdef __cplusplus
}
#endif
#endif
