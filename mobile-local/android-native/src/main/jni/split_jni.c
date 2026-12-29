#include <jni.h>
#include "FSSplit.h"

typedef struct {
    JNIEnv *env;
    jobject operation;
    jmethodID report;
} Listener;

static int update(void *opaque, int percent) {
    Listener *l = opaque;
    JNIEnv *e = l->env;
    if ((*e)->ExceptionCheck(e)) return 1;
    jboolean stop = (*e)->CallBooleanMethod(e, l->operation, l->report, (jint)percent);
    return (*e)->ExceptionCheck(e) || stop;
}

JNIEXPORT jint JNICALL
Java_org_frameshrink_systemcodec_NativeSplit_process(JNIEnv *e, jobject operation,
        jstring source, jstring folder, jstring resume, jlong bytes, jlong micros) {
    jclass type = (*e)->GetObjectClass(e, operation);
    if (!type) return -1;
    Listener l = {e, operation, (*e)->GetMethodID(e, type, "update", "(I)Z")};
    if (!l.report) return -1;
    const char *input = (*e)->GetStringUTFChars(e, source, NULL);
    if (!input) return -1;
    const char *path = (*e)->GetStringUTFChars(e, folder, NULL);
    char message[768] = {0};
    int count = -1;
    if (path) {
        const char *checkpoint = resume ? (*e)->GetStringUTFChars(e, resume, NULL) : NULL;
        if (checkpoint) {
            count = fs_split_resume(input, path, checkpoint, bytes, micros, update, &l, message, sizeof(message));
            (*e)->ReleaseStringUTFChars(e, resume, checkpoint);
        } else if (!resume) {
            count = fs_split(input, path, bytes, micros, update, &l, message, sizeof(message));
        }
        (*e)->ReleaseStringUTFChars(e, folder, path);
    }
    (*e)->ReleaseStringUTFChars(e, source, input);
    if (count <= 0 && !(*e)->ExceptionCheck(e)) {
        jclass ex = (*e)->FindClass(e, "java/io/IOException");
        message[sizeof(message)-1] = 0;
        if (ex) (*e)->ThrowNew(e, ex, message[0] ? message : "Split failed");
    }
    return count;
}
