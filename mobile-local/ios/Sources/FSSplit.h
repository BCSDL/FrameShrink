#ifndef FRAME_SHRINK_SPLIT_H
#define FRAME_SHRINK_SPLIT_H
#include <stdint.h>
#ifdef __cplusplus
extern "C" {
#endif

/* Private, seekable input and new empty output folder. Zero disables a
 * limit. Return the number of part-00001.ext ... files or a negative error.
 * The progress callback runs synchronously. Nonzero requests cancellation. */
typedef int (*FSSplitProgress)(void *context, int percent);
int fs_split(const char *input, const char *empty_folder, int64_t cap_bytes, int64_t max_us,
             FSSplitProgress progress, void *context, char *error, int capacity);

#ifdef __cplusplus
}
#endif
#endif
