#ifndef FS_VIDEO_PARTS_H
#define FS_VIDEO_PARTS_H
#include <stdint.h>
// Only private local files. Never create intermediate movies containing audio.
// Input / output must be different, the segment paths must be new.
typedef struct FSParts FSParts;
FSParts *fs_parts_open(const char *input, const char *output, int seconds, int (*cancelled)(void));
double fs_parts_fps(FSParts *);
int fs_parts_read(FSParts *, const char *slice, int64_t *start, int64_t *duration);
int fs_parts_append(FSParts *, const char *encoded);
int fs_parts_finish(FSParts *);
void fs_parts_close(FSParts *);
#endif
