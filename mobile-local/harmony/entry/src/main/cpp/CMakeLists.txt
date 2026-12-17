cmake_minimum_required(VERSION 3.5.0)
project(FrameShrinkCodecs)
add_library(fscodecs SHARED codecs.cpp)
target_link_libraries(fscodecs PUBLIC libace_napi.z.so libnative_media_codecbase.so)
