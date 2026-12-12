/* Android 10+ diagnostic. Build for API 29 and link with -lneuralnetworks. */
#include <android/NeuralNetworks.h>
#include <math.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>

#include "../src/main/jni/edge_graph.h"

static bool run_graph(ANeuralNetworksModel *model, const ANeuralNetworksDevice *device) {
    ANeuralNetworksCompilation *compilation = NULL;
    ANeuralNetworksExecution *execution = NULL;
    bool supported = false, verified = false;
    float input[SIDE * SIDE], output[INNER * INNER];
    for (size_t i = 0; i < SIDE * SIDE; ++i) {
        input[i] = (float)((i * 37 + i / SIDE * 13) % 256) / 256;
    }
    for (size_t i = 0; i < INNER * INNER; ++i) output[i] = NAN;
    CHECK(ANeuralNetworksModel_getSupportedOperationsForDevices(model, &device, 1, &supported));
    printf("  conv2d_supported=%d\n", supported);
    if (!supported) goto done;
    CHECK(ANeuralNetworksCompilation_createForDevices(model, &device, 1, &compilation));
    CHECK(ANeuralNetworksCompilation_finish(compilation));
    CHECK(ANeuralNetworksExecution_create(compilation, &execution));
    CHECK(ANeuralNetworksExecution_setInput(execution, 0, NULL, input, sizeof(input)));
    CHECK(ANeuralNetworksExecution_setOutput(execution, 0, NULL, output, sizeof(output)));
    CHECK(ANeuralNetworksExecution_compute(execution));
    for (size_t y = 0; y < INNER; ++y) {
        for (size_t x = 0; x < INNER; ++x) {
            size_t i = y * SIDE + x;
            float expected = input[i+2] - input[i] + 2*(input[i+SIDE+2] - input[i+SIDE])
                             + input[i+2*SIDE+2] - input[i+2*SIDE];
            float actual = output[y * INNER + x];
            if (!(fabsf(actual - expected) <= 0.002f)) {
                fprintf(stderr, "  mismatch at (%zu,%zu), got %g expected %g\n", x, y, actual, expected);
                goto done;
            }
        }
    }
    printf("  executed=1 explicit_device_count=1 verified_outputs=%d\n", INNER * INNER);
    verified = true;
done:
    ANeuralNetworksExecution_free(execution);
    ANeuralNetworksCompilation_free(compilation);
    return verified;
}

int frameshrink_nnapi_probe(const char *requested_device, bool allow_fp16) {
    ANeuralNetworksModel *model = NULL;
    uint32_t count = 0;
    int status = 1;
    CHECK(ANeuralNetworksModel_create(&model));
    if (!build_graph(model, allow_fp16)) goto done;
    CHECK(ANeuralNetworks_getDeviceCount(&count));
    printf("nnapi_devices=%u allow_fp16=%d\n", count, allow_fp16);
    for (uint32_t i = 0; i < count; ++i) {
        ANeuralNetworksDevice *device = NULL;
        const char *name = NULL, *version = NULL;
        int32_t type;
        int64_t level;
        CHECK(ANeuralNetworks_getDevice(i, &device));
        CHECK(ANeuralNetworksDevice_getName(device, &name));
        CHECK(ANeuralNetworksDevice_getVersion(device, &version));
        CHECK(ANeuralNetworksDevice_getType(device, &type));
        CHECK(ANeuralNetworksDevice_getFeatureLevel(device, &level));
        printf("device=%s version=%s type=%d feature=%lld\n", name, version, type, (long long)level);
        /* Old NN HALs may report UNKNOWN. Allow explicit selection by name,
         * but still exclude declared CPU/GPU devices and the reference driver. */
        bool selected = requested_device ? (strcmp(name, requested_device) == 0)
                                         : (type == ANEURALNETWORKS_DEVICE_ACCELERATOR);
        bool candidate = type == ANEURALNETWORKS_DEVICE_ACCELERATOR ||
                         type == ANEURALNETWORKS_DEVICE_UNKNOWN;
        if (selected && candidate && strcmp(name, "nnapi-reference") != 0 &&
            run_graph(model, device)) {
            status = 0;
        }
    }
done:
    ANeuralNetworksModel_free(model);
    return status;
}

int main(int argc, char **argv) {
    if (argc > 3 || (argc == 3 && strcmp(argv[2], "--strict-fp32") != 0)) {
        fprintf(stderr, "usage: nnapi_edges [exact-vendor-device-name [--strict-fp32]]\n");
        return 2;
    }
    return frameshrink_nnapi_probe(argc > 1 ? argv[1] : NULL, argc < 3);
}
