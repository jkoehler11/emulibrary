#include "emulibrary/emulibrary.h"

#include <cassert>
#include <cstring>
#include <iostream>
#include <string>

static std::string call(EmuLibraryHandle* h, const char* method, const char* payload = "{}") {
    char* raw = emulibrary_call(h, method, payload);
    assert(raw != nullptr);
    std::string result(raw);
    emulibrary_free_string(raw);
    return result;
}

int main() {
    const std::string config = std::string("{\"home\":\"") + EMULIBRARY_TEST_HOME +
        "\",\"data_dir\":\"" + EMULIBRARY_TEST_DATA + "\"}";
    EmuLibraryHandle* handle = emulibrary_create(config.c_str());
    if (!handle) {
        std::cerr << "create failed: " << emulibrary_last_error() << "\n";
        return 1;
    }
    const std::string status = call(handle, "status");
    assert(status.find("\"ok\":true") != std::string::npos);
    assert(status.find("\"version\":\"") != std::string::npos);
    const std::string layout = call(handle, "layout", "{}");
    assert(layout.find("\"preset\":\"") != std::string::npos);
    const std::string mapping = call(handle, "platform_mapping", "{\"platform\":\"gc\"}");
    assert(mapping.find("\"platform\":\"gc\"") != std::string::npos);
    const std::string emulators = call(handle, "emulators", "{}");
    assert(emulators.find("\"emulators\"") != std::string::npos);

    const std::string home = EMULIBRARY_TEST_HOME;
    const std::string layout_payload = std::string("{\"preset\":\"portable\",\"root\":\"") +
        home + "/EmuLibrary\",\"create\":true}";
    const std::string layout_set = call(handle, "layout.set", layout_payload.c_str());
    assert(layout_set.find("\"ok\":true") != std::string::npos);
    assert(layout_set.find("\"preset\":\"portable\"") != std::string::npos);

    const std::string bad_layout = call(handle, "layout.set", "{\"preset\":\"custom\"}");
    assert(bad_layout.find("LAYOUT_CUSTOM_ROOTS_REQUIRED") != std::string::npos);
    emulibrary_destroy(handle);
    std::cout << "native tests passed\n";
    return 0;
}
