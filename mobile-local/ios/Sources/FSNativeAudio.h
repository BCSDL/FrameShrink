#ifndef FS_NATIVE_AUDIO_H
#define FS_NATIVE_AUDIO_H
#include <stdint.h>
/* Render a single continuous local audio stream. No resampling or remixing. */
int fs_native_audio(const char *input, int mkv, int index, const char *output, const char *encoder,
                    int rate, int channels, int bitrate, int64_t *samples, int *priming,
                    int (*cancelled)(void), char *error, int capacity);
#endif
