#ifndef FRAME_SHRINK_APP_BRIDGE_H
#define FRAME_SHRINK_APP_BRIDGE_H
#include "FSBridge.h"

#ifdef FSR_NATIVE_ENGINE
#include "FSSplit.h"
#include "FSMerge.h"
#include "FSNativeAudio.h"
#include "FSVideoParts.h"
// Source is local. The output is a fresh, private staging file.
// Returning nonzero from the callback requests cancellation.
// hdr receives flags (bit 0 = mdcv, bit 1 = clli), 24 bytes of mdcv and 4 of clli.
typedef int (*FSEngineProgress)(void *context, int frames, double seconds);
int fs_native_encode(const char *source, const char *destination, int bit_rate,
                     FSEngineProgress progress, void *context, uint8_t hdr[29], char *error, int capacity);
int fs_native_encode_part(const char *source, const char *destination, int bit_rate,
                          FSEngineProgress progress, void *context, uint8_t hdr[29], char *error, int capacity,
                          double movie_fps, double movie_seconds);
#endif

#endif
