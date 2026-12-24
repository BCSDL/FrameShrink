#ifndef FRAME_SHRINK_APP_BRIDGE_H
#define FRAME_SHRINK_APP_BRIDGE_H
#include "FSBridge.h"

#ifdef FSR_NATIVE_ENGINE
#include "FSSplit.h"
#include "FSNativeAudio.h"
// This internal file pair comes only from FSBridge's private staging folder.
// Returning nonzero from the callback requests cancellation.
typedef int (*FSEngineProgress)(void *context, int frames, double seconds);
int fs_native_encode(const char *source, const char *destination, int bit_rate,
                     FSEngineProgress progress, void *context, char *error, int capacity);
#endif

#endif
