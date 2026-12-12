LOCAL_PATH := $(call my-dir)
include $(CLEAR_VARS)
LOCAL_MODULE := frameshrink_edges
LOCAL_SRC_FILES := thumbnail_edges.c
LOCAL_LDLIBS := -lneuralnetworks -lm
include $(BUILD_SHARED_LIBRARY)
