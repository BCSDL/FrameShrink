#ifndef FRAMESHRINK_MERGE_H
#define FRAMESHRINK_MERGE_H
#include "FSSplit.h"
#ifdef __cplusplus
extern "C" {
#endif
/* Private local inputs, in playback order. output must be a new staging file
 * in an app-private directory. Never publish it until this returns zero.
 * The callback can cancel by returning non-zero. No references are retained. */
int fs_merge(const char *const *inputs, int count, const char *output,
             FSSplitProgress progress, void *context, char *error, int capacity);
#ifdef __cplusplus
}
#endif
#endif
