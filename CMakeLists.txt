cmake_minimum_required(VERSION 3.20)
project(emulibrary VERSION 1.0.1 LANGUAGES CXX)

set(CMAKE_CXX_STANDARD 17)
set(CMAKE_CXX_STANDARD_REQUIRED ON)
set(CMAKE_CXX_EXTENSIONS OFF)
set(CMAKE_POSITION_INDEPENDENT_CODE ON)

option(EMULIBRARY_BUILD_TESTS "Build the native tests" ON)

add_library(emulibrary SHARED
    src/emulibrary.cpp
)
target_include_directories(emulibrary
    PUBLIC ${CMAKE_CURRENT_SOURCE_DIR}/include
    PRIVATE ${CMAKE_CURRENT_SOURCE_DIR}/third_party
)
target_compile_definitions(emulibrary PRIVATE EMULIBRARY_VERSION="${PROJECT_VERSION}")
if (WIN32)
    target_compile_definitions(emulibrary PRIVATE NOMINMAX WIN32_LEAN_AND_MEAN)
else ()
    target_compile_options(emulibrary PRIVATE -Wall -Wextra -Wpedantic)
endif ()

# The JSON catalogue is runtime data, not compiled in. Install it beside the
# library so a package manager can place both under one prefix.
install(TARGETS emulibrary
    RUNTIME DESTINATION bin
    LIBRARY DESTINATION lib
    ARCHIVE DESTINATION lib
)
install(DIRECTORY data/ DESTINATION share/emulibrary/data)
install(DIRECTORY include/ DESTINATION include)
install(DIRECTORY bindings/ DESTINATION share/emulibrary/bindings)

include(GNUInstallDirs)

if (EMULIBRARY_BUILD_TESTS)
    enable_testing()
    add_executable(emulibrary_tests tests/test_native.cpp)
    target_link_libraries(emulibrary_tests PRIVATE emulibrary)
    target_include_directories(emulibrary_tests PRIVATE include)
    target_compile_definitions(emulibrary_tests PRIVATE
        EMULIBRARY_TEST_DATA="${CMAKE_CURRENT_SOURCE_DIR}/data"
        EMULIBRARY_TEST_HOME="${CMAKE_CURRENT_BINARY_DIR}/test-home")
    if (MSVC)
        target_compile_options(emulibrary_tests PRIVATE /UNDEBUG)
    else ()
        target_compile_options(emulibrary_tests PRIVATE -UNDEBUG)
    endif ()
    add_test(NAME emulibrary_tests COMMAND emulibrary_tests)
endif ()
