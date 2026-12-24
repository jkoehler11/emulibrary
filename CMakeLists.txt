cmake_minimum_required(VERSION 3.20)

# Without this the compiler targets the build machine's own macOS, and the
# library then refuses to load on anything older. 11.0 is the oldest macOS
# that runs on Apple silicon, so one floor covers both slices of a universal
# build. Must be set before project().
set(CMAKE_OSX_DEPLOYMENT_TARGET "11.0" CACHE STRING "Minimum macOS the library loads on")

project(emulibrary VERSION 1.12.0 LANGUAGES CXX)

set(CMAKE_CXX_STANDARD 17)
set(CMAKE_CXX_STANDARD_REQUIRED ON)
set(CMAKE_CXX_EXTENSIONS OFF)
set(CMAKE_POSITION_INDEPENDENT_CODE ON)

option(EMULIBRARY_BUILD_TESTS "Build the native tests" ON)

add_library(emulibrary SHARED
    src/bios.cpp
    src/emulibrary.cpp
    src/hash.cpp
    src/installs.cpp
    src/process.cpp
    src/saves.cpp
    src/settings.cpp
    src/tokenbox.cpp
)

find_package(Threads REQUIRED)
target_link_libraries(emulibrary PRIVATE Threads::Threads)
target_include_directories(emulibrary
    PUBLIC ${CMAKE_CURRENT_SOURCE_DIR}/include
    PRIVATE ${CMAKE_CURRENT_SOURCE_DIR}/third_party
)
target_compile_definitions(emulibrary PRIVATE EMULIBRARY_VERSION="${PROJECT_VERSION}")
if (WIN32)
    target_compile_definitions(emulibrary PRIVATE NOMINMAX WIN32_LEAN_AND_MEAN)
    # RegGetValueW, the fallback when RtlGetVersion is unavailable.
    target_link_libraries(emulibrary PRIVATE advapi32)
else ()
    target_compile_options(emulibrary PRIVATE -Wall -Wextra -Wpedantic)
endif ()
# Android 15 devices may use 16 KB pages, and a library whose LOAD segments are
# 4 KB aligned will not load there (Android 16 runs it in a compatibility mode
# at best). NDK r28 aligns to 16 KB by default; say so for older NDKs too.
if (ANDROID)
    target_link_options(emulibrary PRIVATE "-Wl,-z,max-page-size=16384")
endif ()

include(GNUInstallDirs)
# Where `cmake --install` puts the catalogue, as a lookup fallback when the
# library and data do not keep the lib/../share relationship.
target_compile_definitions(emulibrary PRIVATE
    EMULIBRARY_INSTALL_DATADIR="${CMAKE_INSTALL_FULL_DATADIR}/emulibrary/data")

# The JSON catalogue is runtime data, not compiled in. Install it beside the
# library so a package manager can place both under one prefix.
install(TARGETS emulibrary
    RUNTIME DESTINATION ${CMAKE_INSTALL_BINDIR}
    LIBRARY DESTINATION ${CMAKE_INSTALL_LIBDIR}
    ARCHIVE DESTINATION ${CMAKE_INSTALL_LIBDIR}
)
install(DIRECTORY data/ DESTINATION ${CMAKE_INSTALL_DATADIR}/emulibrary/data)
install(DIRECTORY include/ DESTINATION ${CMAKE_INSTALL_INCLUDEDIR})
install(DIRECTORY bindings/ DESTINATION ${CMAKE_INSTALL_DATADIR}/emulibrary/bindings)

if (EMULIBRARY_BUILD_TESTS)
    enable_testing()
    add_executable(emulibrary_tests tests/test_native.cpp tests/test_installs.cpp tests/test_bios.cpp
        tests/test_settings.cpp src/hash.cpp src/tokenbox.cpp)
    target_link_libraries(emulibrary_tests PRIVATE emulibrary)
    target_include_directories(emulibrary_tests PRIVATE include src third_party)
    target_compile_definitions(emulibrary_tests PRIVATE
        EMULIBRARY_TEST_DATA="${CMAKE_CURRENT_SOURCE_DIR}/data"
        EMULIBRARY_TEST_HOME="${CMAKE_CURRENT_BINARY_DIR}/test-home")
    if (WIN32)
        target_compile_definitions(emulibrary_tests PRIVATE NOMINMAX WIN32_LEAN_AND_MEAN)
        target_link_libraries(emulibrary_tests PRIVATE advapi32)
    endif ()
    if (MSVC)
        target_compile_options(emulibrary_tests PRIVATE /UNDEBUG)
    else ()
        target_compile_options(emulibrary_tests PRIVATE -UNDEBUG)
    endif ()
    add_test(NAME emulibrary_tests COMMAND emulibrary_tests)
endif ()
