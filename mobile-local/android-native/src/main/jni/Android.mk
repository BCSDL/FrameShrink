LOCAL_PATH := $(call my-dir)
include $(CLEAR_VARS)
LOCAL_MODULE := frameshrink_edges
LOCAL_SRC_FILES := thumbnail_edges.c
LOCAL_LDLIBS := -lneuralnetworks -lm
include $(BUILD_SHARED_LIBRARY)

include $(CLEAR_VARS)
LOCAL_MODULE := frameshrink_mkv
LOCAL_SRC_FILES := mkv_jni.c ../../../../ios/Sources/FSBridge.c
LOCAL_C_INCLUDES := $(LOCAL_PATH)/../../../../ios/Sources
LOCAL_CFLAGS := -std=c11 -D_FILE_OFFSET_BITS=64 -D_GNU_SOURCE
LOCAL_LDLIBS := -lm
include $(BUILD_SHARED_LIBRARY)
