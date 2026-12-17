cmake_minimum_required(VERSION 3.20)
project(edge_cdp_daemon_cpp LANGUAGES CXX)

set(CMAKE_MSVC_RUNTIME_LIBRARY "MultiThreaded")

add_executable(edge-cdp-daemon-cpp cdp_daemon.cpp)
target_compile_features(edge-cdp-daemon-cpp PRIVATE cxx_std_17)

if(MSVC)
  target_compile_options(edge-cdp-daemon-cpp PRIVATE /O2 /MT /EHsc /DNDEBUG /utf-8 /W3)
  target_link_libraries(edge-cdp-daemon-cpp PRIVATE ws2_32 bcrypt)
elseif(WIN32)
  target_compile_options(edge-cdp-daemon-cpp PRIVATE -O2 -Wall -Wextra -pthread)
  target_link_libraries(edge-cdp-daemon-cpp PRIVATE ws2_32 bcrypt)
  target_link_options(edge-cdp-daemon-cpp PRIVATE -static -static-libgcc -static-libstdc++ -pthread -s)
else()
  target_compile_options(edge-cdp-daemon-cpp PRIVATE -O2 -Wall -Wextra)
  target_link_libraries(edge-cdp-daemon-cpp PRIVATE pthread)
endif()
