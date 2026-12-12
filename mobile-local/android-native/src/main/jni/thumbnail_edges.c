#include "edge_graph.h"
#include <jni.h>
#include <math.h>
#include <string.h>

/* Compute the identical signed edge field for each thumbnail. The caller
 * reduces consecutive fields to spatial and temporal complexity estimates. */
JNIEXPORT jfloatArray JNICALL
Java_org_frameshrink_systemcodec_NpuPlanner_edges(JNIEnv *env, jclass clazz, jfloatArray batch) {
    const int input_size = SIDE * SIDE, output_size = INNER * INNER;
    jsize length = (*env)->GetArrayLength(env, batch);
    if (length <= 0 || length % input_size || length / input_size > 32) return NULL;
    jsize count = length / input_size;
    ANeuralNetworksModel *model = NULL;
    ANeuralNetworksDevice *selected = NULL;
    ANeuralNetworksCompilation *compilation = NULL;
    ANeuralNetworksExecution *execution = NULL;
    uint32_t device_count = 0;
    bool supported = false, complete = false;
    jfloatArray result = NULL;
    CHECK(ANeuralNetworks_getDeviceCount(&device_count));
    for (uint32_t i = 0; i < device_count; ++i) {
        ANeuralNetworksDevice *device = NULL;
        const char *name = NULL;
        int32_t type;
        CHECK(ANeuralNetworks_getDevice(i, &device));
        CHECK(ANeuralNetworksDevice_getName(device, &name));
        CHECK(ANeuralNetworksDevice_getType(device, &type));
        if (strcmp(name, "ipuadaptor") == 0 &&
            (type == ANEURALNETWORKS_DEVICE_UNKNOWN || type == ANEURALNETWORKS_DEVICE_ACCELERATOR)) {
            selected = device;
            break;
        }
    }
    if (!selected) goto done;
    CHECK(ANeuralNetworksModel_create(&model));
    if (!build_graph(model, true)) goto done;
    CHECK(ANeuralNetworksModel_getSupportedOperationsForDevices(model,
          (const ANeuralNetworksDevice *const *)&selected, 1, &supported));
    if (!supported) goto done;
    CHECK(ANeuralNetworksCompilation_createForDevices(model,
          (const ANeuralNetworksDevice *const *)&selected, 1, &compilation));
    CHECK(ANeuralNetworksCompilation_finish(compilation));
    result = (*env)->NewFloatArray(env, count * output_size);
    if (!result) goto done;
    for (jsize i = 0; i < count; ++i) {
        float input[SIDE * SIDE], output[INNER * INNER];
        (*env)->GetFloatArrayRegion(env, batch, i * input_size, input_size, input);
        if ((*env)->ExceptionCheck(env)) goto done;
        CHECK(ANeuralNetworksExecution_create(compilation, &execution));
        CHECK(ANeuralNetworksExecution_setInput(execution, 0, NULL, input, sizeof(input)));
        CHECK(ANeuralNetworksExecution_setOutput(execution, 0, NULL, output, sizeof(output)));
        CHECK(ANeuralNetworksExecution_compute(execution));
        ANeuralNetworksExecution_free(execution);
        execution = NULL;
        for (int j = 0; j < output_size; ++j) {
            if (!isfinite(output[j]) || fabsf(output[j]) > 4.01f) goto done;
        }
        (*env)->SetFloatArrayRegion(env, result, i * output_size, output_size, output);
        if ((*env)->ExceptionCheck(env)) goto done;
    }
    complete = true;
done:
    ANeuralNetworksExecution_free(execution);
    ANeuralNetworksCompilation_free(compilation);
    ANeuralNetworksModel_free(model);
    return complete ? result : NULL;
}
