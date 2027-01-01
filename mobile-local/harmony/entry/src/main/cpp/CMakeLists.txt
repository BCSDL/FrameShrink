cmake_minimum_required(VERSION 3.5.0)
project(FrameShrinkCodecs)
add_library(fscodecs SHARED codecs.cpp media.cpp)
target_compile_features(fscodecs PRIVATE cxx_std_17)
target_link_libraries(fscodecs PUBLIC libace_napi.z.so libnative_media_codecbase.so
    libnative_media_core.so libnative_media_avsource.so libnative_media_avdemuxer.so
    libnative_media_avmuxer.so)
