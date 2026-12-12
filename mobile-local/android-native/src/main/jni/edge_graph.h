#pragma once
#include <android/NeuralNetworks.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>

/* One horizontal-gradient convolution on a normalized 16x16 luma thumbnail.
 */
enum { SIDE = 16, INNER = SIDE - 2 };

#define CHECK(call) do { \
    int rc = (call); \
    if (rc != ANEURALNETWORKS_NO_ERROR) { \
        fprintf(stderr, "%s failed: %d\n", #call, rc); \
        goto done; \
    } \
} while (0)

static bool build_graph(ANeuralNetworksModel *model, bool allow_fp16) {
    uint32_t input_shape[] = {1, SIDE, SIDE, 1};
    uint32_t kernel_shape[] = {1, 3, 3, 1};
    uint32_t bias_shape[] = {1};
    uint32_t output_shape[] = {1, INNER, INNER, 1};
    ANeuralNetworksOperandType types[] = {
        {ANEURALNETWORKS_TENSOR_FLOAT32, 4, input_shape, 0, 0},
        {ANEURALNETWORKS_TENSOR_FLOAT32, 4, kernel_shape, 0, 0},
        {ANEURALNETWORKS_TENSOR_FLOAT32, 1, bias_shape, 0, 0},
        {ANEURALNETWORKS_INT32, 0, NULL, 0, 0}, /* VALID padding */
        {ANEURALNETWORKS_INT32, 0, NULL, 0, 0}, /* stride (x and y) */
        {ANEURALNETWORKS_INT32, 0, NULL, 0, 0}, /* no fused activation */
        {ANEURALNETWORKS_TENSOR_FLOAT32, 4, output_shape, 0, 0},
    };
    const float weights[] = {-1, 0, 1, -2, 0, 2, -1, 0, 1};
    const float bias = 0;
    const int32_t padding = ANEURALNETWORKS_PADDING_VALID;
    const int32_t stride = 1;
    const int32_t activation = ANEURALNETWORKS_FUSED_NONE;
    const uint32_t args[] = {0, 1, 2, 3, 4, 4, 5};
    const uint32_t input = 0, output = 6;
    for (size_t i = 0; i < sizeof(types) / sizeof(types[0]); ++i) {
        CHECK(ANeuralNetworksModel_addOperand(model, &types[i]));
    }
    CHECK(ANeuralNetworksModel_setOperandValue(model, 1, weights, sizeof(weights)));
    CHECK(ANeuralNetworksModel_setOperandValue(model, 2, &bias, sizeof(bias)));
    CHECK(ANeuralNetworksModel_setOperandValue(model, 3, &padding, sizeof(padding)));
    CHECK(ANeuralNetworksModel_setOperandValue(model, 4, &stride, sizeof(stride)));
    CHECK(ANeuralNetworksModel_setOperandValue(model, 5, &activation, sizeof(activation)));
    CHECK(ANeuralNetworksModel_addOperation(model, ANEURALNETWORKS_CONV_2D, 7, args, 1, &output));
    CHECK(ANeuralNetworksModel_identifyInputsAndOutputs(model, 1, &input, 1, &output));
    CHECK(ANeuralNetworksModel_relaxComputationFloat32toFloat16(model, allow_fp16));
    CHECK(ANeuralNetworksModel_finish(model));
    return true;
done:
    return false;
}
