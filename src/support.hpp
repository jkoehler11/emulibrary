// Small helpers shared by the library's source files. Internal: not installed.
#ifndef EMULIBRARY_SUPPORT_HPP
#define EMULIBRARY_SUPPORT_HPP

#include <nlohmann/json.hpp>

#include <algorithm>
#include <cctype>
#include <chrono>
#include <cstdlib>
#include <ctime>
#include <filesystem>
#include <fstream>
#include <iomanip>
#include <sstream>
#include <stdexcept>
#include <string>
#include <utility>
#include <vector>

#if defined(_WIN32)
#  include <windows.h>
#else
#  include <sys/stat.h>
#endif

namespace emulib {

namespace fs = std::filesystem;
using json = nlohmann::ordered_json;

class DomainError : public std::runtime_error {
public:
    DomainError(std::string code, const std::string &message, std::string remediation = {})
        : std::runtime_error(message), code_(std::move(code)), remediation_(std::move(remediation)) {}
    const std::string &code() const { return code_; }
    const std::string &remediation() const { return remediation_; }
private:
    std::string code_;
    std::string remediation_;
};

inline std::string lower(std::string value) {
    std::transform(value.begin(), value.end(), value.begin(),
                   [](unsigned char c) { return static_cast<char>(std::tolower(c)); });
    return value;
}

inline std::string trim(std::string value) {
    const auto first = value.find_first_not_of(" \t\r\n");
    if (first == std::string::npos) return {};
    const auto last = value.find_last_not_of(" \t\r\n");
    return value.substr(first, last - first + 1);
}

inline bool starts_with(const std::string &text, const std::string &prefix) {
    return text.size() >= prefix.size() && text.compare(0, prefix.size(), prefix) == 0;
}

inline bool ends_with(const std::string &text, const std::string &suffix) {
    return text.size() >= suffix.size() &&
           text.compare(text.size() - suffix.size(), suffix.size(), suffix) == 0;
}

// The glibc version a program file asks for when it is newer than `have`, else empty.
inline std::string newer_glibc(const std::string &binary, const std::string &have) {
    const auto minor = [](const std::string &text, size_t at) {
        int value = 0;
        for (; at < text.size() && std::isdigit(static_cast<unsigned char>(text[at])); ++at) value = value * 10 + (text[at] - '0');
        return value;
    };
    const std::string mark("\0GLIBC_2.", 9);
    int needs = 0;
    for (size_t at = binary.find(mark); at != std::string::npos; at = binary.find(mark, at + 1)) {
        needs = std::max(needs, minor(binary, at + mark.size()));
    }
    if (!starts_with(have, "2.") || needs <= minor(have, 2)) return {};
    return "2." + std::to_string(needs);
}

inline std::string read_file(const fs::path &path) {
    std::ifstream stream(path, std::ios::binary);
    if (!stream) return {};
    std::ostringstream out;
    out << stream.rdbuf();
    return out.str();
}

inline bool write_file_atomic(const fs::path &path, const std::string &contents, int mode = 0600) {
    std::error_code ec;
    fs::create_directories(path.parent_path(), ec);
    const fs::path temp = path.string() + ".tmp-" + std::to_string(
        std::chrono::steady_clock::now().time_since_epoch().count());
    {
        std::ofstream stream(temp, std::ios::binary | std::ios::trunc);
        if (!stream) return false;
        stream << contents;
        if (!stream.good()) return false;
    }
#if !defined(_WIN32)
    if (mode) ::chmod(temp.c_str(), static_cast<mode_t>(mode));
#endif
    fs::rename(temp, path, ec);
#if defined(_WIN32)
    if (ec) {
        // Windows rename does not replace an existing destination.
        std::error_code ignored;
        fs::remove(path, ignored);
        ec.clear();
        fs::rename(temp, path, ec);
    }
#endif
    if (ec) {
        fs::remove(temp, ec);
        return false;
    }
    return true;
}

inline json read_json(const fs::path &path, json fallback = json::object()) {
    const std::string text = read_file(path);
    if (text.empty()) return fallback;
    try {
        return json::parse(text);
    } catch (...) {
        return fallback;
    }
}

inline std::string get_string(const json &value, const std::string &key, const std::string &fallback = {}) {
    if (!value.is_object() || !value.contains(key) || value[key].is_null()) return fallback;
    if (value[key].is_string()) return value[key].get<std::string>();
    if (value[key].is_boolean()) return value[key].get<bool>() ? "true" : "false";
    if (value[key].is_number()) return value[key].dump();
    return fallback;
}

inline bool get_bool(const json &value, const std::string &key, bool fallback = false) {
    if (!value.is_object() || !value.contains(key) || value[key].is_null()) return fallback;
    if (value[key].is_boolean()) return value[key].get<bool>();
    if (value[key].is_number()) return value[key].get<double>() != 0.0;
    if (value[key].is_string()) {
        const std::string text = lower(trim(value[key].get<std::string>()));
        return text == "1" || text == "true" || text == "yes" || text == "on";
    }
    return fallback;
}

inline std::vector<std::string> string_list(const json &value, const std::string &key) {
    std::vector<std::string> result;
    if (!value.is_object() || !value.contains(key) || !value[key].is_array()) return result;
    for (const auto &item : value[key]) {
        if (item.is_string()) result.push_back(item.get<std::string>());
    }
    return result;
}

inline std::string env_value(const char *name) {
    const char *value = std::getenv(name);
    return value ? std::string(value) : std::string();
}

inline std::string path_string(const fs::path &path) {
    return path.generic_string();
}

inline std::string now_iso() {
    const auto now = std::chrono::system_clock::now();
    const auto time = std::chrono::system_clock::to_time_t(now);
    std::tm tm{};
#if defined(_WIN32)
    gmtime_s(&tm, &time);
#else
    gmtime_r(&time, &tm);
#endif
    std::ostringstream out;
    out << std::put_time(&tm, "%Y-%m-%dT%H:%M:%SZ");
    return out.str();
}

// JSON text whatever the strings hold: a program's output need not be UTF-8,
// and dump() throws on bytes that are not.
inline std::string dump_json(const json &value, int indent = -1) {
    return value.dump(indent, ' ', false, json::error_handler_t::replace);
}

}  // namespace emulib

#endif
