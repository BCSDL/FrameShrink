#include <jni.h>
#include "FSBridge.h"

/* The Java side creates app-private staging paths. Never pass SAF paths or
 * display names to stdio. Avoid throwing while JNI strings are pinned. */
JNIEXPORT void JNICALL
Java_org_frameshrink_systemcodec_MkvJob_process(JNIEnv *env, jclass cls,
        jstring src, jstring dir, jint index, jstring encoded, jstring out) {
    (void)cls;
    jstring paths[4] = {src, dir, encoded, out};
    const char *s[4] = {NULL};
    char err[512] = {0};
    int count = encoded ? 4 : 2;
    int rc = -1;
    for (int i = 0; i < count; i++) {
        if (!paths[i] || !(s[i] = (*env)->GetStringUTFChars(env, paths[i], NULL))) goto done;
    }
    if (encoded) rc = fs_remux(s[0], s[1], s[2], s[3], err, sizeof(err));
    else if (index < 0) rc = fs_extract(s[0], s[1], err, sizeof(err));
    else rc = fs_pcm(s[0], s[1], index, err, sizeof(err));
done:
    for (int i = 0; i < count; i++) {
        if (s[i]) (*env)->ReleaseStringUTFChars(env, paths[i], s[i]);
    }
    if (rc != 0 && !(*env)->ExceptionCheck(env)) {
        err[sizeof(err)-1] = 0;
        jclass ex = (*env)->FindClass(env, "java/io/IOException");
        if (ex) (*env)->ThrowNew(env, ex, err[0] ? err : "MKV processing failed");
    }
}
