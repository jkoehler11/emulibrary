// EmuLibrary native core.
//
// The library is deliberately data-driven: the JSON catalogue remains the
// source of truth, while this file owns path resolution, host detection,
// launch planning and the C ABI consumed by front-ends.

#include "emulibrary/emulibrary.h"

#include "bios.hpp"
#include "installs.hpp"
#include "hash.hpp"
#include "saves.hpp"
#include "settings.hpp"
#include "support.hpp"
#include "tokenbox.hpp"

#include <algorithm>
#include <initializer_list>
#include <chrono>
#include <cctype>
#include <cerrno>
#include <cstdlib>
#include <cstring>
#include <filesystem>
#include <fstream>
#include <functional>
#include <iomanip>
#include <cstdio>
#include <map>
#include <mutex>
#include <optional>
#include <random>
#include <regex>
#include <set>
#include <sstream>
#include <stdexcept>
#include <string>
#include <thread>
#include <vector>

#if defined(_WIN32)
#  include <windows.h>
#  include <io.h>
#else
#  include <dlfcn.h>
#  include <sys/utsname.h>
#  include <sys/stat.h>
#  include <unistd.h>
#endif

#if defined(__APPLE__)
#  include <sys/sysctl.h>
#endif

#if defined(__ANDROID__)
#  include <sys/system_properties.h>
#endif

using namespace emulib;

#ifndef EMULIBRARY_VERSION
#  define EMULIBRARY_VERSION "1.0.0"
#endif

namespace {

constexpr int kAbiVersion = 1;
thread_local std::string g_last_error;

fs::path home_dir() {
#if defined(_WIN32)
    const std::string profile = env_value("USERPROFILE");
    if (!profile.empty()) return fs::path(profile);
    const std::string drive = env_value("HOMEDRIVE");
    const std::string path = env_value("HOMEPATH");
    if (!drive.empty() || !path.empty()) return fs::path(drive + path);
#else
    const std::string home = env_value("HOME");
    if (!home.empty()) return fs::path(home);
#endif
    return fs::current_path();
}

fs::path expand_user(const std::string &raw, const fs::path &home) {
    const std::string text = trim(raw);
    if (text == "~") return home;
    if (starts_with(text, "~/") || starts_with(text, "~\\")) return home / text.substr(2);
    return fs::path(text);
}

fs::path canonical_path(const fs::path &path) {
    std::error_code ec;
    const fs::path resolved = fs::weakly_canonical(path, ec);
    return ec ? path : resolved;
}

#if !defined(_WIN32)
// A shell command's stdout, run as the host's own program: inside an AppImage
// `flatpak list` would load the bundle's libraries, die, and read as no apps.
std::string run_command(const std::string &command) {
    return run_program({"sh", "-c", command}, host_environment()).text();
}
#endif

std::string library_dir() {
#if defined(_WIN32)
    HMODULE module = nullptr;
    if (GetModuleHandleExW(GET_MODULE_HANDLE_EX_FLAG_FROM_ADDRESS |
                               GET_MODULE_HANDLE_EX_FLAG_UNCHANGED_REFCOUNT,
                           reinterpret_cast<LPCWSTR>(&library_dir), &module)) {
        wchar_t path[MAX_PATH]{};
        if (GetModuleFileNameW(module, path, MAX_PATH)) {
            return fs::path(path).parent_path().string();
        }
    }
#else
    Dl_info info{};
    if (dladdr(reinterpret_cast<void *>(&library_dir), &info) && info.dli_fname) {
        return fs::path(info.dli_fname).parent_path().string();
    }
#endif
    return fs::current_path().string();
}

fs::path locate_data_dir(const std::string &configured) {
    if (!configured.empty()) {
        const fs::path path = expand_user(configured, home_dir());
        if (fs::is_directory(path)) return canonical_path(path);
    }
    const std::string env = env_value("EMULIBRARY_DATA_DIR");
    if (!env.empty() && fs::is_directory(env)) return canonical_path(env);
    const fs::path lib = library_dir();
    const std::vector<fs::path> candidates = {
        lib / "data",
        lib / "../share/emulibrary/data",
        // Multiarch libdirs (lib/x86_64-linux-gnu) sit one level deeper.
        lib / "../../share/emulibrary/data",
        lib / "../Resources/emulibrary/data",
        lib / "../../emulibrary/data",
#ifdef EMULIBRARY_INSTALL_DATADIR
        fs::path(EMULIBRARY_INSTALL_DATADIR),
#endif
        fs::current_path() / "emulibrary/data",
        fs::current_path() / "data",
    };
    for (const auto &candidate : candidates) {
        if (fs::is_regular_file(candidate / "catalog.json")) return canonical_path(candidate);
    }
    return canonical_path(lib / "data");
}

std::string normalize_version(const std::string &raw) {
    std::string text = lower(trim(raw));
    if (text.empty() || text == "any" || text == "*") return {};
    if (text == "rolling" || text == "latest") return "rolling";
    if (text[0] == 'v') text.erase(0, 1);
    return text;
}

bool writable(const fs::path &folder) {
#if defined(_WIN32)
    (void)folder;
    return true;
#else
    return access(folder.c_str(), W_OK) == 0;
#endif
}

// Same rule as osinfo.version_matches: "3.9" matches 3.9 and 3.9.8, and an
// unversioned query or a rolling release matches anything.
bool version_matches(const std::string &query, const std::string &actual) {
    const std::string q = normalize_version(query);
    const std::string a = normalize_version(actual);
    if (q.empty()) return true;
    if (a.empty()) return q == "rolling";
    if (q == "rolling" || a == "rolling" || q == a) return true;
    return starts_with(a, q + ".") || starts_with(q, a + ".");
}

struct OsInfo {
    std::string family = "linux";
    std::string distro = "unknown";
    std::string version;
    std::string version_full;
    std::string arch;
    std::string label;
    std::string pretty;
    std::string source;
    int api_level = 0;  // Android only: ro.build.version.sdk
    // Android only: a TV or TV box, the processors its Android runs code for
    // (first preferred), and what the maker calls it.
    bool tv = false;
    std::vector<std::string> abis;
    std::string maker, model, device;

    std::string canonical() const {
        if (distro.empty() || distro == "unknown") return family;
        if (version.empty()) return family + "/" + distro;
        return family + "/" + distro + "/" + version;
    }

    json to_json() const {
        return json{{"family", family}, {"distro", distro}, {"version", version},
                    {"version_full", version_full}, {"arch", arch},
                    {"canonical", canonical()}, {"label", label.empty() ? canonical() : label},
                    {"pretty", pretty.empty() ? label : pretty}, {"source", source},
                    {"api_level", api_level > 0 ? json(api_level) : json(nullptr)}, {"tv", tv}, {"abis", abis}};
    }
};

// How an Android catalogue row stands on this host, as catalog.android_row_state
// has it: "other_version" when the emulator does not use that folder at this API
// level, "app_private" for another app's Android/data on Android 11+ (unless
// EMULIBRARY_ANDROID_FULL_ACCESS says this process may read it), else "applies".
std::string android_row_state(const json &row, const OsInfo &os) {
    if (os.family != "android" || !row.is_object()) return "applies";
    const std::string access = row.value("android_access", std::string());
    const json api = row.value("android_api", json::object());
    if (os.api_level > 0 && api.is_object()) {
        if (api.contains("min") && api["min"].is_number_integer() && os.api_level < api["min"].get<int>()) return "other_version";
        if (api.contains("max") && api["max"].is_number_integer() && os.api_level > api["max"].get<int>()) return "other_version";
    }
    if (access == "app_data" && os.api_level >= 30) {
        const char *full = std::getenv("EMULIBRARY_ANDROID_FULL_ACCESS");
        const std::string value = full ? full : "";
        if (value != "1" && value != "true" && value != "yes") return "app_private";
    }
    return "applies";
}

// Whether a folder row is Linux's on a Mac. The XDG folders resolve there too,
// because mGBA and PPSSPP use them, but an emulator with macOS rows of its own
// never reads its Linux ones.
bool linux_row_on_mac(const json &row, const json &rows, const OsInfo &os) {
    if (os.family != "macos") return false;
    const auto holds = [](const json &item, std::initializer_list<const char *> names) {
        const std::string path = item.is_object() ? item.value("path", std::string()) : std::string();
        return std::any_of(names.begin(), names.end(), [&](const char *name) { return path.find(name) != std::string::npos; });
    };
    if (!holds(row, {"{config_home}", "{data_home}", "{flatpak_config}", "{flatpak_data}", "{home}/."})) return false;
    return std::any_of(rows.begin(), rows.end(), [&](const json &item) {
        return holds(item, {"{mac_library}", "{mac_appsupport}", "{mac_documents}"});
    });
}

// Android releases by API level, as osinfo.ANDROID_API_VERSIONS has them. A
// level past the table is assumed to be one release per level.
std::string android_version_for_api(int api) {
    static const std::map<int, std::string> versions = {
        {26, "8"}, {27, "8"}, {28, "9"}, {29, "10"}, {30, "11"}, {31, "12"},
        {32, "12"}, {33, "13"}, {34, "14"}, {35, "15"}, {36, "16"}, {37, "17"}};
    const auto found = versions.find(api);
    if (found != versions.end()) return found->second;
    if (api > 37) return std::to_string(api - 20);
    return std::to_string(api);
}

// One fact about an Android device: what the front end was told by Android, else
// the system property. Empty when neither says.
std::string android_fact(const char *hook, const char *property) {
    const char *given = std::getenv(hook);
    if (given && *given) return trim(given);
#if defined(__ANDROID__)
    char value[PROP_VALUE_MAX]{};
    if (__system_property_get(property, value) > 0) return trim(value);
#else
    (void)property;
#endif
    return {};
}

std::vector<std::string> comma_list(const std::string &text) {
    std::vector<std::string> out;
    std::istringstream stream(text);
    for (std::string item; std::getline(stream, item, ',');) if (!trim(item).empty()) out.push_back(trim(item));
    return out;
}

// Android, if this is Android: from the system properties on a device, or from
// EMULIBRARY_ANDROID_SDK ("34" or "34:14") so tests on Linux can stand in for a
// device, as EMULIBRARY_OS_RELEASE stands in for SteamOS.
bool detect_android(OsInfo &os) {
    std::string sdk;
    std::string release;
    const char *hook = std::getenv("EMULIBRARY_ANDROID_SDK");
    if (hook && *hook) {
        sdk = hook;
        const auto colon = sdk.find(':');
        if (colon != std::string::npos) {
            release = sdk.substr(colon + 1);
            sdk = sdk.substr(0, colon);
        }
        os.source = "EMULIBRARY_ANDROID_SDK";
    }
#if defined(__ANDROID__)
    else {
        char value[PROP_VALUE_MAX]{};
        if (__system_property_get("ro.build.version.sdk", value) > 0) sdk = value;
        char rel[PROP_VALUE_MAX]{};
        if (__system_property_get("ro.build.version.release", rel) > 0) release = rel;
        os.source = "system properties";
    }
#endif
    int api = 0;
    try {
        api = sdk.empty() ? 0 : std::stoi(sdk);
    } catch (...) {
        api = 0;
    }
    if (api <= 0) return false;
    os.family = "android";
    os.distro = "android";
    os.api_level = api;
    os.version = android_version_for_api(api);
    os.version_full = release.empty() ? os.version : release;
    os.label = "Android";
    os.pretty = "Android " + os.version_full + " (API " + std::to_string(api) + ")";
    // EMULIBRARY_ANDROID_TV is 1 or 0; ro.build.characteristics is a list
    // ("tv", "nosdcard,tv") that names a television.
    const auto kinds = comma_list(android_fact("EMULIBRARY_ANDROID_TV", "ro.build.characteristics"));
    os.tv = std::any_of(kinds.begin(), kinds.end(), [](const std::string &kind) { return kind == "1" || kind == "tv"; });
    os.abis = comma_list(android_fact("EMULIBRARY_ANDROID_ABIS", "ro.product.cpu.abilist"));
    os.maker = android_fact("EMULIBRARY_ANDROID_MAKER", "ro.product.manufacturer");
    os.model = android_fact("EMULIBRARY_ANDROID_MODEL", "ro.product.model");
    os.device = android_fact("EMULIBRARY_ANDROID_DEVICE", "ro.product.device");
    return true;
}

// EMULIBRARY_OS_RELEASE points at another os-release file, as
// EMULIBRARY_DMI_ROOT does for DMI: tests use it to stand in for SteamOS.
fs::path os_release_path() {
    const char *override_path = std::getenv("EMULIBRARY_OS_RELEASE");
    return (override_path && *override_path) ? fs::path(override_path) : fs::path("/etc/os-release");
}

std::map<std::string, std::string> parse_os_release() {
    std::map<std::string, std::string> values;
    std::istringstream stream(read_file(os_release_path()));
    std::string line;
    while (std::getline(stream, line)) {
        const auto equal = line.find('=');
        if (equal == std::string::npos) continue;
        std::string key = trim(line.substr(0, equal));
        std::string value = trim(line.substr(equal + 1));
        if (value.size() >= 2 && value.front() == value.back() &&
            (value.front() == '"' || value.front() == '\'')) {
            value = value.substr(1, value.size() - 2);
        }
        values[key] = value;
    }
    return values;
}

#if !defined(_WIN32) && !defined(__APPLE__)
// The distro id both cores report: os-release's ID through the same alias
// table as osinfo.KNOWN_DISTROS, else the first known ID_LIKE entry, else the
// raw ID. (linuxmint -> mint; CachyOS, ID_LIKE=arch -> arch; bazzite stays
// bazzite, because it is read-only and Flatpak-first unlike plain Fedora.)
std::string linux_distro(const std::map<std::string, std::string> &release) {
    static const std::map<std::string, std::string> known = {
        {"arch", "arch"}, {"archlinux", "arch"}, {"manjaro", "manjaro"}, {"endeavouros", "endeavouros"},
        {"debian", "debian"}, {"raspbian", "debian"}, {"ubuntu", "ubuntu"}, {"pop", "pop"},
        {"popos", "pop"}, {"linuxmint", "mint"}, {"mint", "mint"}, {"fedora", "fedora"},
        {"steamos", "steamos"}, {"bazzite", "bazzite"}, {"opensuse", "opensuse"},
        {"opensuse-tumbleweed", "opensuse"}, {"nixos", "nixos"},
    };
    const auto value = [&](const char *key) {
        const auto it = release.find(key);
        return it == release.end() ? std::string() : lower(trim(it->second));
    };
    const std::string id = value("ID");
    if (const auto it = known.find(id); it != known.end()) return it->second;
    std::istringstream like(value("ID_LIKE"));
    for (std::string token; like >> token;) {
        if (const auto it = known.find(token); it != known.end()) return it->second;
    }
    return id.empty() ? "linux" : id;
}
#endif

#if defined(_WIN32)
// Windows 11 still reports NT 10.0; only the build tells it apart (22000 is
// the first Windows 11 build). Same rule as osinfo.py.
std::string windows_version_for_build(unsigned long build) {
    return build >= 22000 ? "11" : "10";
}

struct WindowsBuild {
    unsigned long major = 0;
    unsigned long minor = 0;
    unsigned long build = 0;
    std::string source;
};

// GetVersionEx is deprecated and, in a process without a compatibility
// manifest (which a DLL cannot count on), reports 6.2 whatever the host runs.
// RtlGetVersion is not shimmed; the registry is the fallback.
WindowsBuild windows_build() {
    WindowsBuild out;
    const char *override_build = std::getenv("EMULIBRARY_WINDOWS_BUILD");
    if (override_build && *override_build) {
        out.major = 10;
        out.build = std::strtoul(override_build, nullptr, 10);
        out.source = "EMULIBRARY_WINDOWS_BUILD";
        return out;
    }
    using RtlGetVersionFn = LONG(WINAPI *)(PRTL_OSVERSIONINFOW);
    if (HMODULE ntdll = GetModuleHandleW(L"ntdll.dll")) {
        const auto rtl_get_version =
            reinterpret_cast<RtlGetVersionFn>(reinterpret_cast<void *>(GetProcAddress(ntdll, "RtlGetVersion")));
        RTL_OSVERSIONINFOW info{};
        info.dwOSVersionInfoSize = sizeof(info);
        if (rtl_get_version && rtl_get_version(&info) == 0 && info.dwBuildNumber > 0) {
            out.major = info.dwMajorVersion;
            out.minor = info.dwMinorVersion;
            out.build = info.dwBuildNumber;
            out.source = "RtlGetVersion";
            return out;
        }
    }
    wchar_t value[32]{};
    DWORD size = sizeof(value);
    if (RegGetValueW(HKEY_LOCAL_MACHINE, L"SOFTWARE\\Microsoft\\Windows NT\\CurrentVersion",
                     L"CurrentBuildNumber", RRF_RT_REG_SZ, nullptr, value, &size) == ERROR_SUCCESS) {
        out.major = 10;
        out.build = std::wcstoul(value, nullptr, 10);
        out.source = "registry";
    }
    return out;
}
#endif

OsInfo detect_os() {
    OsInfo os;
    std::string machine;
#if defined(_WIN32)
    os.family = "windows";
    os.distro = "windows";
    os.arch = sizeof(void *) == 8 ? "x86_64" : "x86";
    const WindowsBuild build = windows_build();
    if (build.build > 0) {
        os.source = build.source;
        os.version = windows_version_for_build(build.build);
        os.version_full = std::to_string(build.major) + "." + std::to_string(build.minor) + "." +
                          std::to_string(build.build);
    } else {
        // Neither source answered: keep the old default rather than guess 11.
        os.source = "default";
        os.version = "10";
        os.version_full = "10";
    }
    os.label = "Windows " + os.version;
    os.pretty = os.label;
#elif defined(__APPLE__)
    os.family = "macos";
    os.distro = "macos";
    os.source = "sysctl";
    utsname mac_info{};
    os.arch = uname(&mac_info) == 0 ? mac_info.machine : (sizeof(void *) == 8 ? "x86_64" : "arm64");
    char value[256]{};
    size_t size = sizeof(value);
    if (sysctlbyname("kern.osproductversion", value, &size, nullptr, 0) == 0) {
        os.version_full = value;
        os.version = os.version_full.substr(0, os.version_full.find('.'));
    }
    os.label = "macOS";
    os.pretty = os.version_full.empty() ? "macOS" : "macOS " + os.version_full;
#else
    {
        utsname info{};
        if (uname(&info) == 0) machine = info.machine;
    }
    if (detect_android(os)) {
        os.arch = machine.empty() ? (sizeof(void *) == 8 ? "aarch64" : "armv7l") : machine;
        return os;
    }
    const auto release = parse_os_release();
    os.family = "linux";
    os.distro = linux_distro(release);
    os.version_full = release.count("VERSION_ID") ? release.at("VERSION_ID") : "";
    os.version = os.version_full;
    const auto dash = os.version.find('.');
    if (dash != std::string::npos) os.version = os.version.substr(0, dash);
    os.label = release.count("PRETTY_NAME") ? release.at("PRETTY_NAME") : "Linux";
    os.pretty = os.label;
    os.source = path_string(os_release_path());
    utsname info{};
    if (uname(&info) == 0) {
        machine = info.machine;
        if (std::string(info.sysname) == "Linux") os.family = "linux";
    }
    os.arch = machine.empty() ? (sizeof(void *) == 8 ? "x86_64" : "x86") : machine;
#endif
    return os;
}

struct EmuDeckInfo {
    bool detected = false;
    fs::path active_root;
    fs::path roms;
    fs::path bios;
    fs::path saves;
    fs::path tools;
    fs::path settings_sh;
    fs::path settings_json;
    std::vector<std::string> warnings;

    json to_json() const {
        auto optional = [](const fs::path &p) { return p.empty() ? json(nullptr) : json(path_string(p)); };
        return json{{"detected", detected}, {"active_root", optional(active_root)},
                    {"roms", optional(roms)}, {"bios", optional(bios)},
                    {"saves", optional(saves)}, {"tools", optional(tools)},
                    {"settings_sh", optional(settings_sh)}, {"settings_json", optional(settings_json)},
                    {"warnings", warnings}};
    }
};

std::string shell_value(const std::string &text) {
    std::string value = trim(text);
    if (value.size() >= 2 && value.front() == value.back() &&
        (value.front() == '"' || value.front() == '\'')) {
        value = value.substr(1, value.size() - 2);
    }
    return value;
}

std::map<std::string, std::string> parse_shell_settings(const fs::path &path) {
    std::map<std::string, std::string> values;
    std::istringstream stream(read_file(path));
    std::string line;
    const std::regex assignment(R"(^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)=(.*)\s*$)");
    while (std::getline(stream, line)) {
        if (trim(line).empty() || trim(line).front() == '#') continue;
        std::smatch match;
        if (std::regex_match(line, match, assignment)) {
            values[match[1].str()] = shell_value(match[2].str());
        }
    }
    return values;
}

std::string expand_setting(std::string value, const fs::path &home) {
    for (const auto &[token, replacement] : std::vector<std::pair<std::string, std::string>>{
             {"$HOME", path_string(home)}, {"${HOME}", path_string(home)},
             {"$XDG_CONFIG_HOME", env_value("XDG_CONFIG_HOME").empty()
                                     ? path_string(home / ".config")
                                     : env_value("XDG_CONFIG_HOME")},
             {"$XDG_DATA_HOME", env_value("XDG_DATA_HOME").empty()
                                   ? path_string(home / ".local/share")
                                   : env_value("XDG_DATA_HOME")}}) {
        size_t at = 0;
        while ((at = value.find(token, at)) != std::string::npos) {
            value.replace(at, token.size(), replacement);
            at += replacement.size();
        }
    }
    if (!value.empty() && value.front() == '~') value = path_string(home) + value.substr(1);
    return value;
}

EmuDeckInfo detect_emudeck(const fs::path &home, const fs::path &override_root = {}) {
    EmuDeckInfo info;
    info.settings_sh = home / ".config/EmuDeck/settings.sh";
    info.settings_json = home / ".config/EmuDeck/settings.json";
    auto values = parse_shell_settings(info.settings_sh);
    for (auto &[key, value] : values) value = expand_setting(value, home);
    const json settings = read_json(info.settings_json);
    if (settings.is_object() && settings.contains("storagePath") &&
        settings["storagePath"].is_string() && !values.count("storagePath")) {
        values["storagePath"] = settings["storagePath"].get<std::string>();
    }

    auto configured_path = [&](const std::string &key) -> fs::path {
        const auto it = values.find(key);
        if (it == values.end() || it->second.empty()) return {};
        return canonical_path(expand_user(it->second, home));
    };
    const fs::path roms = configured_path("romsPath");
    const fs::path bios = configured_path("biosPath");
    const fs::path saves = configured_path("savesPath");
    const fs::path tools = configured_path("toolsPath");
    const fs::path storage = configured_path("storagePath");
    const fs::path emulation = configured_path("emulationPath");

    std::vector<fs::path> candidates;
    if (!override_root.empty()) candidates.push_back(canonical_path(expand_user(path_string(override_root), home)));
    if (!roms.empty() && roms.filename() == "roms") candidates.push_back(roms.parent_path());
    if (!bios.empty() && bios.filename() == "bios") candidates.push_back(bios.parent_path());
    if (!saves.empty() && saves.filename() == "saves") candidates.push_back(saves.parent_path());
    if (!tools.empty() && tools.filename() == "tools") candidates.push_back(tools.parent_path());
    if (!emulation.empty()) candidates.push_back(emulation);
    if (!storage.empty()) {
        candidates.push_back(storage);
        candidates.push_back(storage / "Emulation");
    }
    candidates.push_back(home / "Emulation");
    candidates.push_back(home / "Emulation" / "Emulation");

    auto score = [](const fs::path &candidate) {
        if (!fs::is_directory(candidate)) return -100;
        int points = 0;
        if (fs::is_directory(candidate / "roms")) points += 4;
        if (fs::is_directory(candidate / "bios")) points += 2;
        if (fs::is_directory(candidate / "saves")) points += 2;
        if (fs::is_directory(candidate / "tools")) points += 1;
        if (candidate.filename() == "Emulation") points += 1;
        return points;
    };
    std::sort(candidates.begin(), candidates.end(), [&](const fs::path &a, const fs::path &b) {
        return score(a) > score(b);
    });
    candidates.erase(std::unique(candidates.begin(), candidates.end()), candidates.end());
    for (const auto &candidate : candidates) {
        if (score(candidate) <= 0) continue;
        info.active_root = candidate;
        info.detected = true;
        break;
    }
    if (!info.detected) return info;
    info.roms = !roms.empty() && fs::is_directory(roms) ? roms : info.active_root / "roms";
    info.bios = !bios.empty() && fs::is_directory(bios) ? bios : info.active_root / "bios";
    info.saves = !saves.empty() && fs::is_directory(saves) ? saves : info.active_root / "saves";
    info.tools = !tools.empty() && fs::is_directory(tools) ? tools : info.active_root / "tools";
    if (!storage.empty() && info.active_root != storage &&
        starts_with(path_string(info.active_root), path_string(storage) + "/")) {
        info.warnings.push_back("EmuDeck storagePath points at " + path_string(storage) +
                                " but the active tree is nested at " + path_string(info.active_root));
    }
    return info;
}

struct Layout {
    std::string requested_preset = "auto";
    std::string preset = "portable";
    fs::path root;
    fs::path roms_root;
    fs::path bios_root;
    fs::path saves_root;
    fs::path states_root;
    fs::path tools_root;
    std::string naming = "romm";
    bool configured = false;
    bool detected = false;
    std::vector<std::string> warnings;
    std::vector<std::string> created;

    json to_json() const {
        std::vector<std::string> presets;
        for (const auto &name : {"auto", "emudeck", "romm", "portable", "custom"}) presets.emplace_back(name);
        json list = json::array();
        for (const auto &preset_name : presets) {
            std::string label = preset_name;
            std::string description;
            std::string naming_value = "romm";
            if (preset_name == "auto") {
                label = "Automatic";
                description = "Use a detected EmuDeck tree, otherwise a portable ~/EmuLibrary tree.";
                naming_value = "auto";
            } else if (preset_name == "emudeck") {
                label = "EmuDeck-compatible";
                description = "<root>/roms, <root>/bios, <root>/saves and <root>/tools with EmuDeck folder names.";
                naming_value = "emudeck";
            } else if (preset_name == "romm") {
                label = "RomM mirror";
                description = "<root>/roms/<server fs_slug>, <root>/bios, <root>/saves and <root>/states.";
            } else if (preset_name == "portable") {
                label = "Portable EmuLibrary";
                description = "A self-contained <root> with roms, bios, saves, states and tools.";
            } else if (preset_name == "custom") {
                label = "Custom roots";
                description = "Independent ROM, BIOS, save and state roots; naming can be RomM or EmuDeck.";
            }
            list.push_back({{"id", preset_name}, {"label", label}, {"description", description},
                            {"naming", naming_value}, {"available", true}});
        }
        return json{{"requested_preset", requested_preset}, {"preset", preset},
                    {"root", path_string(root)}, {"roms_root", path_string(roms_root)},
                    {"bios_root", path_string(bios_root)}, {"saves_root", path_string(saves_root)},
                    {"states_root", path_string(states_root)}, {"tools_root", path_string(tools_root)},
                    {"naming", naming}, {"configured", configured}, {"detected", detected},
                    {"exists", fs::is_directory(root)}, {"warnings", warnings},
                    {"created", created}, {"presets", list}, {"platforms", json::array()}};
    }
};

}  // namespace

namespace {

struct Config {
    fs::path home;
    fs::path data_dir;
    fs::path state_dir;
    fs::path config_file;
    std::optional<fs::path> emulation_root;
    bool create_layout = false;
};

Config config_from_json(const json &value) {
    Config config;
    config.home = value.contains("home") && value["home"].is_string()
                      ? expand_user(value["home"].get<std::string>(), home_dir())
                      : home_dir();
    if (value.contains("data_dir") && value["data_dir"].is_string()) {
        config.data_dir = locate_data_dir(value["data_dir"].get<std::string>());
    } else {
        config.data_dir = locate_data_dir("");
    }
#if defined(_WIN32)
    const fs::path default_state = config.home / "AppData" / "Local" / "emulibrary";
    const fs::path default_config = config.home / "AppData" / "Roaming" / "emulibrary" / "config.json";
#elif defined(__APPLE__)
    const fs::path default_state = config.home / "Library" / "Application Support" / "emulibrary" / "state";
    const fs::path default_config = config.home / "Library" / "Application Support" / "emulibrary" / "config.json";
#else
    const fs::path default_state = config.home / ".local/state/emulibrary";
    const fs::path default_config = config.home / ".config/emulibrary/config.json";
#endif
    config.state_dir = value.contains("state_dir") && value["state_dir"].is_string()
                           ? expand_user(value["state_dir"].get<std::string>(), config.home)
                           : default_state;
    config.config_file = value.contains("config_file") && value["config_file"].is_string()
                             ? expand_user(value["config_file"].get<std::string>(), config.home)
                             : default_config;
    if (value.contains("emulation_root") && value["emulation_root"].is_string() &&
        !value["emulation_root"].get<std::string>().empty()) {
        config.emulation_root = expand_user(value["emulation_root"].get<std::string>(), config.home);
    }
    config.create_layout = get_bool(value, "create_layout", false);
    return config;
}

std::string platform_folder(const json &platform, const std::string &naming) {
    const std::string id = get_string(platform, "id");
    if (naming == "emudeck") return get_string(platform, "emudeck_dir", id);
    if (id == "gc") return "ngc";
    return id;
}

Layout resolve_layout(const fs::path &home, const json &raw, const EmuDeckInfo &emudeck) {
    Layout layout;
    const json value = raw.is_object() ? raw : json::object();
    layout.requested_preset = lower(get_string(value, "preset", "auto"));
    if (layout.requested_preset != "auto" && layout.requested_preset != "emudeck" &&
        layout.requested_preset != "romm" && layout.requested_preset != "portable" &&
        layout.requested_preset != "custom") {
        layout.requested_preset = "auto";
    }
    layout.preset = layout.requested_preset == "auto"
                        ? (emudeck.detected ? "emudeck" : "portable")
                        : layout.requested_preset;
    fs::path root;
    if (value.contains("root") && value["root"].is_string() && !value["root"].get<std::string>().empty()) {
        root = expand_user(value["root"].get<std::string>(), home);
    } else if (layout.preset == "emudeck" && !emudeck.active_root.empty()) {
        root = emudeck.active_root;
    } else if (layout.preset == "romm") {
        root = home / "RomM";
    } else if (layout.preset == "portable") {
        root = home / "EmuLibrary";
    } else {
        root = home / "EmuLibrary";
    }
    layout.root = canonical_path(root);
    auto field = [&](const char *key, const fs::path &fallback) {
        if (value.contains(key) && value[key].is_string() && !value[key].get<std::string>().empty()) {
            return canonical_path(expand_user(value[key].get<std::string>(), home));
        }
        return canonical_path(fallback);
    };
    layout.roms_root = field("roms_root", layout.root / "roms");
    layout.bios_root = field("bios_root", layout.root / "bios");
    layout.saves_root = field("saves_root", layout.root / "saves");
    const bool emudeck_naming = layout.preset == "emudeck" ||
        lower(get_string(value, "naming", "")) == "emudeck";
    layout.naming = emudeck_naming ? "emudeck" : "romm";
    layout.states_root = field("states_root", emudeck_naming ? layout.saves_root : layout.root / "states");
    layout.tools_root = field("tools_root", layout.root / "tools");
    layout.configured = raw.is_object() && !raw.empty();
    layout.detected = emudeck.detected;
    if (!fs::is_directory(layout.root)) layout.warnings.push_back("layout root does not exist yet: " + path_string(layout.root));
    if (!fs::is_directory(layout.roms_root)) layout.warnings.push_back("ROM root does not exist yet: " + path_string(layout.roms_root));
    return layout;
}

std::vector<std::string> create_layout_dirs(const Layout &layout) {
    std::vector<std::string> created;
    const std::vector<std::pair<std::string, fs::path>> dirs = {
        {"root", layout.root}, {"roms", layout.roms_root}, {"bios", layout.bios_root},
        {"saves", layout.saves_root}, {"states", layout.states_root}, {"tools", layout.tools_root},
    };
    for (const auto &[label, path] : dirs) {
        std::error_code ec;
        const bool existed = fs::is_directory(path);
        fs::create_directories(path, ec);
        if (ec) throw DomainError("LAYOUT_CREATE_FAILED", "could not create " + path_string(path) + ": " + ec.message());
        if (!existed) created.push_back(label);
    }
    return created;
}

struct Catalog {
    json raw;
    json platforms = json::array();
    json emulators = json::array();
    std::map<std::string, size_t> platform_index;
    std::map<std::string, size_t> emulator_index;

    static Catalog load(const fs::path &data_dir) {
        Catalog catalog;
        catalog.raw = read_json(data_dir / "catalog.json");
        if (!catalog.raw.is_object()) throw DomainError("CATALOG_MISSING", "catalog.json is missing or invalid");
        catalog.platforms = catalog.raw.value("platforms", json::array());
        catalog.emulators = catalog.raw.value("emulators", json::array());
        // Ids first, then aliases, and the first to claim a name keeps it: the
        // DSi's folder is "nds", which must not take that name from the DS.
        for (size_t i = 0; i < catalog.platforms.size(); ++i) catalog.platform_index[get_string(catalog.platforms[i], "id")] = i;
        for (size_t i = 0; i < catalog.platforms.size(); ++i) {
            for (const auto &alias : string_list(catalog.platforms[i], "aliases")) catalog.platform_index.emplace(lower(alias), i);
            const std::string emudeck_dir = get_string(catalog.platforms[i], "emudeck_dir");
            if (!emudeck_dir.empty()) catalog.platform_index.emplace(lower(emudeck_dir), i);
        }
        for (size_t i = 0; i < catalog.emulators.size(); ++i) catalog.emulator_index[get_string(catalog.emulators[i], "id")] = i;
        for (size_t i = 0; i < catalog.emulators.size(); ++i) {
            for (const auto &alias : string_list(catalog.emulators[i], "aliases")) catalog.emulator_index.emplace(lower(alias), i);
        }
        return catalog;
    }

    const json *platform(const std::string &id) const {
        const auto it = platform_index.find(lower(id));
        return it == platform_index.end() ? nullptr : &platforms[it->second];
    }

    const json *emulator(const std::string &id) const {
        const auto it = emulator_index.find(lower(id));
        return it == emulator_index.end() ? nullptr : &emulators[it->second];
    }

    json emulators_for_platform(const std::string &id) const {
        json result = json::array();
        const json *platform_value = platform(id);
        if (!platform_value) return result;
        // The platform's own list: best first, and without a frontend that has
        // no usable core for it.
        const auto ids = string_list(*platform_value, "emulator_ids");
        for (const auto &wanted : ids) if (const json *found = emulator(wanted)) result.push_back(*found);
        if (!ids.empty()) return result;
        const std::string canonical = get_string(*platform_value, "id");
        for (const auto &candidate : emulators) {
            const auto served = string_list(candidate, "platforms");
            if (std::find(served.begin(), served.end(), canonical) != served.end()) result.push_back(candidate);
        }
        return result;
    }

    json summary() const {
        return json{{"schema", raw.value("schema", 0)}, {"updated", raw.value("updated", "")},
                    {"platforms", platforms.size()}, {"emulators", emulators.size()},
                    {"bios_groups", 0}, {"devices", 0}, {"os_families", 0},
                    {"builtin_configs", 0}};  // filled by Library::catalog_summary()
    }
};

struct PathContext {
    fs::path home;
    fs::path config_home;
    fs::path data_home;
    fs::path state_home;
    fs::path cache_home;
    fs::path win_appdata;
    fs::path win_documents;
    fs::path mac_appsupport;
    std::string family;
    Layout layout;
    EmuDeckInfo emudeck;

    std::string variable(const std::string &name, const std::string &app_id = "") const {
        if (name == "home") return path_string(home);
        if (name == "config_home" || name == "xdg_config") return path_string(config_home);
        if (name == "data_home" || name == "xdg_data") return path_string(data_home);
        if (name == "state_home") return path_string(state_home);
        if (name == "cache_home") return path_string(cache_home);
        if (name == "layout_root") return path_string(layout.root);
        if (name == "layout_roms") return path_string(layout.roms_root);
        if (name == "layout_bios") return path_string(layout.bios_root);
        if (name == "layout_saves") return path_string(layout.saves_root);
        if (name == "layout_states") return path_string(layout.states_root);
        if (name == "layout_tools") return path_string(layout.tools_root);
        // Where a distribution keeps libretro cores (Raspberry Pi OS, Debian,
        // Arch all use a system directory). Flatpak and a RetroArch "online
        // updater" are the other two places, and they are already above.
        if (name == "libretro_dir") {
            const char *override_dir = std::getenv("EMULIBRARY_LIBRETRO_DIR");
            if (override_dir != nullptr && *override_dir != '\0') return std::string(override_dir);
            return std::string("/usr/lib/libretro");
        }
        if (name == "emulation_root") {
            if (!emudeck.active_root.empty()) return path_string(emudeck.active_root);
            return path_string(layout.root);
        }
        if (name == "emudeck_roms" && !emudeck.roms.empty()) return path_string(emudeck.roms);
        if (name == "emudeck_bios" && !emudeck.bios.empty()) return path_string(emudeck.bios);
        if (name == "emudeck_saves" && !emudeck.saves.empty()) return path_string(emudeck.saves);
        if (name == "emudeck_tools" && !emudeck.tools.empty()) return path_string(emudeck.tools);
        // Windows roots, read from the environment as the Python reference
        // does: an installer puts the emulator under Program Files or
        // %LOCALAPPDATA% and its saves under %APPDATA% or Documents, and the
        // catalogue names those places with these tokens. Left unresolved,
        // every such row was silently skipped by the native core.
        if (starts_with(name, "win_") || starts_with(name, "program_")) {
            const auto first_env = [](std::initializer_list<const char *> names) {
                for (const char *key : names) {
                    const std::string value = env_value(key);
                    if (!value.empty()) return value;
                }
                return std::string();
            };
            if (name == "win_userprofile") return first_env({"USERPROFILE"});
            if (name == "win_appdata") {
                const std::string value = first_env({"APPDATA"});
                return !value.empty() || win_appdata.empty() ? value : path_string(win_appdata);
            }
            if (name == "win_localappdata") {
                const std::string value = first_env({"LOCALAPPDATA"});
                if (!value.empty() || family != "windows") return value;
                return path_string(home / "AppData" / "Local");
            }
            if (name == "win_documents") {
                const std::string profile = first_env({"USERPROFILE"});
                if (!profile.empty()) return path_string(fs::path(profile) / "Documents");
                return win_documents.empty() ? std::string() : path_string(win_documents);
            }
            if (name == "program_files") return first_env({"ProgramFiles", "PROGRAMFILES"});
            if (name == "program_files_x86") return first_env({"ProgramFiles(x86)", "PROGRAMFILES(X86)"});
            if (name == "program_data") return first_env({"ProgramData", "PROGRAMDATA"});
        }
        // macOS roots: only on a Mac, so the catalogue's macOS rows stay
        // unresolved (and unscanned) everywhere else.
        // Android shared storage: only on Android, like the macOS roots.
        if (name == "android_storage") {
            if (family != "android") return {};
            const std::string storage = env_value("EXTERNAL_STORAGE");
            return storage.empty() ? std::string("/storage/emulated/0") : storage;
        }
        if (starts_with(name, "mac_")) {
            if (family != "macos") return {};
            if (name == "mac_library") return path_string(home / "Library");
            if (name == "mac_appsupport") return path_string(home / "Library" / "Application Support");
            if (name == "mac_documents") return path_string(home / "Documents");
            return {};
        }
        if (starts_with(name, "flatpak_") && !app_id.empty()) {
            const fs::path base = home / ".var/app" / app_id;
            if (name == "flatpak_config") return path_string(base / "config");
            if (name == "flatpak_data") return path_string(base / "data");
            if (name == "flatpak_cache") return path_string(base / "cache");
        }
        return {};
    }

    std::optional<fs::path> expand(const std::string &pattern, const std::string &app_id = "") const {
        std::string result = pattern;
        size_t start = 0;
        while ((start = result.find('{', start)) != std::string::npos) {
            const size_t end = result.find('}', start + 1);
            if (end == std::string::npos) return std::nullopt;
            const std::string name = result.substr(start + 1, end - start - 1);
            const std::string value = variable(name, app_id);
            if (value.empty()) return std::nullopt;
            result.replace(start, end - start + 1, value);
            start += value.size();
        }
        return canonical_path(expand_user(result, home));
    }
};

bool command_exists(const std::string &name, std::string *path_out = nullptr,
                    const std::vector<fs::path> &extra_dirs = {}) {
    if (name.empty()) return false;
    const fs::path candidate(name);
    if (candidate.is_absolute() && fs::is_regular_file(candidate)) {
        if (path_out) *path_out = path_string(candidate);
        return true;
    }
    const std::string path_env = env_value("PATH");
#if defined(_WIN32)
    const char separator = ';';
#else
    const char separator = ':';
#endif
    size_t start = 0;
    while (start <= path_env.size()) {
        const size_t end = path_env.find(separator, start);
        const std::string part = path_env.substr(start, end == std::string::npos ? std::string::npos : end - start);
        if (!part.empty()) {
            const fs::path path = fs::path(part) / name;
            if (fs::is_regular_file(path)) {
                if (path_out) *path_out = path_string(path);
                return true;
            }
#if defined(_WIN32)
            const fs::path exe = fs::path(part) / (name + ".exe");
            if (fs::is_regular_file(exe)) {
                if (path_out) *path_out = path_string(exe);
                return true;
            }
#endif
        }
        if (end == std::string::npos) break;
        start = end + 1;
    }
    // PATH alone is not enough: a desktop app started by systemd, a session
    // manager or SSH has the system PATH only, while the catalogue tells people
    // to drop a manual build in ~/.local/bin.
    for (const auto &dir : extra_dirs) {
        if (dir.empty()) continue;
        const fs::path path = dir / name;
        if (fs::is_regular_file(path)) {
            if (path_out) *path_out = path_string(path);
            return true;
        }
#if defined(_WIN32)
        const fs::path exe = dir / (name + ".exe");
        if (fs::is_regular_file(exe)) {
            if (path_out) *path_out = path_string(exe);
            return true;
        }
#endif
    }
    return false;
}


// Where a Mac keeps applications. EMULIBRARY_MAC_APP_DIRS (a ':' list)
// replaces the two standard folders, so tests never see the host's apps.
std::vector<fs::path> mac_app_dirs(const fs::path &home) {
    const char *override_dirs = std::getenv("EMULIBRARY_MAC_APP_DIRS");
    if (!override_dirs) return {home / "Applications", fs::path("/Applications")};
    std::vector<fs::path> dirs;
    std::stringstream list(override_dirs);
    std::string item;
    while (std::getline(list, item, ':')) if (!item.empty()) dirs.emplace_back(item);
    return dirs;
}

// The executable a bundle runs: Info.plist's CFBundleExecutable when the plist
// is XML, else Contents/MacOS/<bundle name>. (Dolphin.app runs DolphinQt.)
std::optional<fs::path> bundle_executable(const fs::path &bundle) {
    const fs::path macos = bundle / "Contents" / "MacOS";
    std::vector<std::string> names;
    std::ifstream plist(bundle / "Contents" / "Info.plist", std::ios::binary);
    if (plist) {
        const std::string text((std::istreambuf_iterator<char>(plist)), std::istreambuf_iterator<char>());
        static const std::regex key(R"(<key>\s*CFBundleExecutable\s*</key>\s*<string>\s*([^<]+?)\s*</string>)");
        std::smatch match;
        if (std::regex_search(text, match, key) && match[1].str().find('/') == std::string::npos) {
            names.push_back(match[1].str());
        }
    }
    names.push_back(bundle.stem().string());
    for (const auto &name : names) {
        std::error_code ec;
        const fs::path candidate = macos / name;
        if (!fs::is_regular_file(candidate, ec)) continue;
        const auto perms = fs::status(candidate, ec).permissions();
        if ((perms & (fs::perms::owner_exec | fs::perms::group_exec | fs::perms::others_exec)) == fs::perms::none) continue;
        return candidate;
    }
    return std::nullopt;
}

// Installed Flatpak apps, or Android packages, by id.
struct AppInfo {
    std::string version, branch, installation;
};
using AppList = std::map<std::string, AppInfo>;

json detect_emulator(const Catalog &catalog, const json &emulator, const PathContext &ctx, const AppList &flatpak_apps) {
    (void)catalog;
    const std::string id = get_string(emulator, "id");
    json installs = json::array();
    if (ctx.family == "android") {
        // An emulator is an app package here; flatpak_apps holds the packages.
        for (const auto &package : emulator.value("android_packages", json::array())) {
            if (!package.is_string()) continue;
            const std::string name = package.get<std::string>();
            if (!flatpak_apps.count(name)) continue;
            installs.push_back({{"kind", "android"}, {"variant", "android:" + name},
                                {"app_id", name}, {"path", ""}, {"scope", "user"}});
        }
        const bool installed = !installs.empty();
        bool manual = false;
        for (const auto &method : emulator.value("install_methods", json::array())) {
            const json families = method.value("os", json::object()).value("families", json::array());
            for (const auto &family : families) if (family == "android") manual = true;
        }
        return json{{"id", id}, {"name", get_string(emulator, "name", id)},
                    {"platforms", emulator.value("platforms", json::array())},
                    {"homepage", get_string(emulator, "homepage")},
                    {"capabilities", emulator.value("capabilities", json::object())},
                    {"launcher_ids", emulator.value("launcher_ids", json::array())},
                    {"installed", installed},
                    {"install_state", installed ? "installed" : (manual ? "manual_required" : "unsupported_os")},
                    {"preferred_variant", installed ? installs.front().value("variant", "") : ""},
                    {"installs", installs}, {"install_methods", emulator.value("install_methods", json::array())}};
    }
    for (const auto &method : emulator.value("install_methods", json::array())) {
        if (lower(get_string(method, "type")) != "flatpak") continue;
        const std::string app_id = get_string(method, "app_id");
        if (app_id.empty()) continue;
        const auto app = flatpak_apps.find(app_id);
        if (app == flatpak_apps.end()) continue;
        const std::string scope = lower(app->second.installation);
        installs.push_back({{"kind", "flatpak"}, {"variant", "flatpak:" + app_id}, {"app_id", app_id}, {"path", ""},
                            {"scope", scope.empty() ? get_string(method, "scope", "user") : scope},
                            {"version", app->second.version}, {"branch", app->second.branch}});
    }
    const auto under_home = [&](const std::string &path) { return starts_with(path, path_string(ctx.home) + "/"); };
    std::vector<fs::path> user_bins = {ctx.home / ".local" / "bin", ctx.home / "bin"};
    for (const auto &folder : homebrew_dirs()) user_bins.emplace_back(folder);
    std::string native_path;
    for (const auto &binary : string_list(emulator, "binaries")) {
        if (command_exists(binary, &native_path, user_bins)) {
            installs.push_back({{"kind", "native"}, {"variant", "native"}, {"app_id", ""},
                                {"path", native_path}, {"scope", under_home(native_path) ? "user" : "system"}});
            break;
        }
    }
    // Windows installers land in Program Files or %LOCALAPPDATA% and never add
    // themselves to PATH, so the row carries its real binary paths as templates.
    // A release archive unpacked on Linux or a Mac is not on PATH either.
    if (ctx.family == "windows" || ctx.family == "linux" || ctx.family == "macos") {
        for (const auto &binary_template : string_list(emulator, "binaries_" + ctx.family)) {
            const auto path = ctx.expand(binary_template);
            if (!path || !fs::is_regular_file(*path)) continue;
            const std::string found = path_string(*path);
            const bool seen = std::any_of(installs.begin(), installs.end(), [&](const json &item) {
                return item.value("path", "") == found;
            });
            if (seen) continue;
            installs.push_back({{"kind", "native"}, {"variant", "native"}, {"app_id", ""},
                                {"path", found}, {"scope", under_home(found) ? "user" : "system"}, {"evidence", "installer path"}});
        }
    }
    // winget can remove what it installed, except where the emulator's own
    // uninstaller deletes the player's saves ("uninstall": false) or the
    // package only unpacks a folder ("location").
    if (ctx.family == "windows") {
        const json methods = emulator.value("install_methods", json::array());
        const bool winget = std::any_of(methods.begin(), methods.end(), [](const json &method) {
            return lower(get_string(method, "type")) == "winget" && get_bool(method, "uninstall", true) && get_string(method, "location").empty();
        });
        for (auto &install : installs) {
            if (!winget || get_string(install, "kind") != "native") continue;
            const fs::path program = from_utf8(get_string(install, "path"));
            for (const auto &binary_template : string_list(emulator, "binaries_windows")) {
                if (binary_template.find("/emulibrary/portable/") != std::string::npos) continue;
                const auto path = ctx.expand(binary_template);
                std::error_code ec;
                if (!path || !fs::equivalent(*path, program, ec) || ec) continue;
                install["removable"] = true;
                install["manager"] = "winget";
            }
        }
    }
    // A Mac app is a bundle dragged into /Applications or ~/Applications; it
    // is never on PATH. The catalogue names the bundles ("PCSX2*.app" covers
    // PCSX2's versioned release name) and the install is the executable inside.
    if (ctx.family == "macos") {
        const auto patterns = string_list(emulator, "apps_macos");
        for (const auto &dir : patterns.empty() ? std::vector<fs::path>{} : mac_app_dirs(ctx.home)) {
            std::error_code ec;
            if (!fs::is_directory(dir, ec)) continue;
            std::vector<fs::path> bundles;
            for (const auto &entry : fs::directory_iterator(dir, fs::directory_options::skip_permission_denied, ec)) {
                if (lower(entry.path().extension().string()) == ".app" && entry.is_directory(ec)) bundles.push_back(entry.path());
            }
            std::sort(bundles.begin(), bundles.end());
            for (const auto &pattern : patterns) {
                for (const auto &bundle : bundles) {
                    if (!glob_match(bundle.filename().string(), pattern)) continue;
                    const auto exe = bundle_executable(bundle);
                    if (!exe) continue;
                    const std::string found = path_string(*exe);
                    const bool seen = std::any_of(installs.begin(), installs.end(), [&](const json &item) {
                        return item.value("path", "") == found;
                    });
                    if (seen) continue;
                    const bool user = starts_with(path_string(bundle), path_string(ctx.home) + "/");
                    installs.push_back({{"kind", "native"}, {"variant", "native"}, {"app_id", ""},
                                        {"path", found}, {"bundle", path_string(bundle)},
                                        {"scope", user ? "user" : "system"}, {"evidence", "app bundle"},
                                        {"removable", user}});
                }
            }
        }
    }
    // AppImages live in a few conventional places and are known by their name.
    const std::vector<fs::path> app_dirs = {ctx.home / "Applications", ctx.home / ".local/bin",
                                            ctx.home / "Applications/Emulators", ctx.layout.tools_root,
                                            ctx.data_home / "emulibrary" / "appimages" / id};
    std::vector<std::string> needles = string_list(emulator, "binaries");
    needles.push_back(id);
    needles.push_back(get_string(emulator, "name", id));
    for (auto &needle : needles) needle = lower(needle);
    std::set<fs::path> images;
    for (const auto &dir : app_dirs) {
        std::error_code ec;
        if (dir.empty()) continue;
        for (fs::directory_iterator it(dir, fs::directory_options::skip_permission_denied, ec), end; !ec && it != end; it.increment(ec)) {
            std::error_code entry_ec;
            const std::string name = lower(to_utf8(it->path().filename()));
            if (ends_with(name, ".appimage") && it->is_regular_file(entry_ec) &&
                std::any_of(needles.begin(), needles.end(), [&](const std::string &needle) {
                    return !needle.empty() && name.find(needle) != std::string::npos;
                })) images.insert(it->path());
        }
    }
    for (const auto &image : images) {
        installs.push_back({{"kind", "appimage"}, {"variant", "appimage:" + to_utf8(image.filename())}, {"app_id", ""},
                            {"path", to_utf8(image)}, {"scope", "user"}});
    }
    const bool installed = !installs.empty();
    std::string install_state = installed ? "installed" : "not_installed";
    for (const auto &method : emulator.value("install_methods", json::array())) {
        if (get_string(method, "type") == "appimage" && get_string(method, "repo").empty() && !installed) install_state = "manual_required";
    }
    return json{{"id", id}, {"name", get_string(emulator, "name", id)},
                {"platforms", emulator.value("platforms", json::array())},
                {"homepage", get_string(emulator, "homepage")},
                {"capabilities", emulator.value("capabilities", json::object())},
                {"launcher_ids", emulator.value("launcher_ids", json::array())},
                {"installed", installed}, {"install_state", install_state},
                {"preferred_variant", installed ? installs.front().value("variant", "") : ""},
                {"installs", installs}, {"install_methods", emulator.value("install_methods", json::array())}};
}

[[maybe_unused]] json emudeck_launchers(const EmuDeckInfo &info) {
    json launchers = json::array();
    if (!info.detected || info.tools.empty()) return launchers;
    const fs::path root = info.tools / "launchers";
    if (!fs::is_directory(root)) return launchers;
    for (const auto &entry : fs::directory_iterator(root)) {
        if (!entry.is_regular_file() || entry.path().extension() != ".sh") continue;
        launchers.push_back({{"name", entry.path().stem().string()}, {"path", path_string(entry.path())},
                             {"ready", true}});
    }
    return launchers;
}

[[maybe_unused]] json emudeck_cores(const EmuDeckInfo &info) {
    json cores = json::array();
    if (!info.detected || info.tools.empty()) return cores;
    const fs::path root = info.tools / "retroarch/cores";
    if (!fs::is_directory(root)) return cores;
    for (const auto &entry : fs::directory_iterator(root)) {
        if (!entry.is_regular_file()) continue;
        const std::string name = entry.path().filename().string();
        if (ends_with(name, "_libretro.so") || ends_with(name, "_libretro.dylib") ||
            ends_with(name, "_libretro.dll")) {
            std::string stem = name;
            const auto dot = stem.find("_libretro.");
            if (dot != std::string::npos) stem = stem.substr(0, dot);
            cores.push_back({{"name", stem}, {"path", path_string(entry.path())}});
        }
    }
    return cores;
}

}  // namespace

namespace {


class Library {
public:
    explicit Library(const Config &config) : config_(config), jobs_(config.state_dir) {
        std::error_code ec;
        fs::create_directories(config_.state_dir, ec);
        file_config_ = read_json(config_.config_file);
        if (!file_config_.is_object()) file_config_ = json::object();
        os_ = detect_os();
        emudeck_ = detect_emudeck(config_.home, config_.emulation_root.value_or(fs::path{}));
        layout_ = resolve_layout(config_.home, file_config_.value("layout", json::object()), emudeck_);
        catalog_ = Catalog::load(config_.data_dir);
        bios_data_ = read_json(config_.data_dir / "bios.json");
        configs_data_ = read_json(config_.data_dir / "configs.json");
        launch_data_ = read_json(config_.data_dir / "launch.json");
        os_data_ = read_json(config_.data_dir / "os.json");
        devices_data_ = read_json(config_.data_dir / "devices.json");
        if (config_.create_layout) {
            try {
                create_layout_dirs(layout_);
            } catch (const DomainError &) {
                // A read-only install may not be able to create the tree; status
                // still reports the resolved paths and warnings.
            }
        }
    }

    // catalog.json alone knows platforms and emulators; the other counts come
    // from the sibling data files this handle loaded. Both `status` and
    // `catalog.summary` report this, so they cannot disagree.
    json catalog_summary() const {
        json summary = catalog_.summary();
        summary["bios_groups"] = bios_data_.value("groups", json::array()).size();
        summary["builtin_configs"] = configs_data_.value("configs", json::array()).size();
        summary["devices"] = devices_data_.value("devices", json::array()).size();
        summary["os_families"] = os_data_.value("families", json::array()).size();
        return summary;
    }

    json status() {
        const AppList apps = flatpak_apps();
        const json summary = catalog_summary();
        std::vector<std::string> warnings;
        if (os_.family != "android" && !command_exists("flatpak")) warnings.push_back("flatpak is not installed; Flatpak installs and Flatpak app detection are unavailable");
        json layout = layout_json();
        json android = nullptr;
        if (os_.family == "android") {
            json packages = json::array();
            for (const auto &[name, info] : apps) packages.push_back(name);
            android = {{"api_level", os_.api_level}, {"packages", packages}};
        }
        return json{{"available", true}, {"version", EMULIBRARY_VERSION}, {"os", os_.to_json()},
                    {"device", device_json()}, {"catalog", summary}, {"android", android},
                    {"emudeck", emudeck_.to_json()}, {"layout", layout},
                    {"warnings", warnings}, {"generated_at", now_iso()}};
    }

    json layout_json() {
        json value = layout_.to_json();
        json platforms = json::array();
        for (const auto &platform : catalog_.platforms) {
            platforms.push_back({{"id", get_string(platform, "id")},
                                 {"name", get_string(platform, "name", get_string(platform, "id"))},
                                 {"folder", platform_folder(platform, layout_.naming)}});
        }
        value["platforms"] = platforms;
        return value;
    }

    json set_layout(const json &payload) {
        const std::string preset = lower(get_string(payload, "preset", "auto"));
        if (preset != "auto" && preset != "emudeck" && preset != "romm" && preset != "portable" && preset != "custom") {
            throw DomainError("LAYOUT_PRESET_UNKNOWN", "unknown layout preset '" + preset + "'");
        }
        json normalized = json{{"preset", preset}};
        for (const char *key : {"root", "roms_root", "bios_root", "saves_root", "states_root", "tools_root"}) {
            if ((payload.contains(key) && payload[key].is_string() && !payload[key].get<std::string>().empty())) {
                const fs::path path = expand_user(payload[key].get<std::string>(), config_.home);
                if (!path.is_absolute()) throw DomainError("LAYOUT_PATH_NOT_ABSOLUTE", std::string(key) + " must be an absolute path");
                if (path == path.root_path()) throw DomainError("LAYOUT_PATH_UNSAFE", std::string(key) + " cannot be the filesystem root");
                normalized[key] = path_string(canonical_path(path));
            }
        }
        if (preset == "custom" && !normalized.contains("root") && !normalized.contains("roms_root") &&
            !normalized.contains("bios_root")) {
            throw DomainError("LAYOUT_CUSTOM_ROOTS_REQUIRED", "custom layout needs a root or explicit roms_root/bios_root");
        }
        file_config_["layout"] = normalized;
        if (!write_file_atomic(config_.config_file, file_config_.dump(2) + "\n")) {
            throw DomainError("CONFIG_WRITE_FAILED", "could not write " + path_string(config_.config_file));
        }
        layout_ = resolve_layout(config_.home, normalized, emudeck_);
        if (get_bool(payload, "create", false)) layout_.created = create_layout_dirs(layout_);
        return layout_json();
    }

    // Each install method with whether it can run on this machine.
    void describe_methods(json &rows) const {
        InstallHost host;
        host.family = os_.family;
        host.distro = os_.distro;
        host.env = host_environment();
        for (auto &row : rows) {
            if (os_.family == "android") fit_android_methods(row);
            for (auto &method : row["install_methods"]) {
                method = describe_method(host, method, os_matches(method.value("os", json::object())));
            }
            if (os_.family == "android" || get_bool(row, "installed")) continue;
            bool automatic = false, manual = false;
            for (const auto &method : row["install_methods"]) {
                if (!get_bool(method, "applicable")) continue;
                (get_string(method, "reason") == "MANUAL_INSTALL_REQUIRED" ? manual : automatic) = true;
            }
            row["install_state"] = automatic ? "not_installed" : manual ? "manual_required" : "unsupported_os";
        }
    }

    // Whether code for one of `abis` runs here.  Nothing said, on either side,
    // rules nothing out.
    bool runs_here(const std::vector<std::string> &abis) const {
        if (os_.family != "android" || os_.abis.empty() || abis.empty()) return true;
        return std::any_of(abis.begin(), abis.end(), [&](const std::string &abi) {
            return std::find(os_.abis.begin(), os_.abis.end(), abi) != os_.abis.end();
        });
    }

    // The ways to install an emulator that work on this Android device.  A
    // method's `apk` list becomes the one download for this processor.  A TV has
    // no web browser and its Google Play lists only apps made for TVs, so a
    // method that needs either is left out or says `needs_browser`.
    void fit_android_methods(json &row) const {
        const json *emulator = catalog_.emulator(get_string(row, "id"));
        const auto emulator_abis = emulator ? string_list(*emulator, "android_abis") : std::vector<std::string>();
        const bool runs = runs_here(emulator_abis);
        json methods = json::array();
        for (json method : row["install_methods"]) {
            const json families = method.value("os", json::object()).value("families", json::array());
            if (std::find(families.begin(), families.end(), json("android")) == families.end()) {
                methods.push_back(method);
                continue;
            }
            const auto own = string_list(method, "android_abis");
            if (!runs || !runs_here(own)) continue;
            const json offered = method.value("apk", json::array());
            json apk = nullptr;
            for (const auto &abi : os_.abis) {
                for (const auto &item : offered) {
                    const auto fits = string_list(item, "abis");
                    if (apk.is_null() && std::find(fits.begin(), fits.end(), abi) != fits.end()) apk = item;
                }
            }
            if (!offered.empty() && !os_.abis.empty() && apk.is_null()) continue;
            method["apk"] = apk;
            const bool store = starts_with(get_string(method, "source"), "https://play.google.com/");
            if (os_.tv && store && method.contains("android_tv") && !get_bool(method, "android_tv")) continue;
            method["needs_browser"] = os_.tv && !store && apk.is_null();
            methods.push_back(method);
        }
        row["install_methods"] = methods;
        row["runs_here"] = runs;
        if (!runs && !get_bool(row, "installed")) row["install_state"] = "unsupported_cpu";
    }

    // What the front end says of an Android package's libretro cores.  Only
    // RetroArch's Play Store build shows its cores to other apps, as add-on
    // modules, and only that build is limited to the ones the store carries.
    struct AndroidCores {
        bool store = false;             // the Play Store build
        std::vector<std::string> cores; // installed, when it is
    };

    std::optional<AndroidCores> android_cores(const std::string &package) const {
        const auto told = android_cores_.find(package);
        if (told != android_cores_.end()) return told->second;
        // EMULIBRARY_ANDROID_CORES: "com.retroarch=fceumm,snes9x;other=*".
        const char *given = std::getenv("EMULIBRARY_ANDROID_CORES");
        std::istringstream entries(given ? given : "");
        for (std::string entry; std::getline(entries, entry, ';');) {
            const size_t equals = entry.find('=');
            if (equals == std::string::npos || trim(entry.substr(0, equals)) != package) continue;
            AndroidCores out;
            const std::string value = trim(entry.substr(equals + 1));
            if (value == "*") return out;
            out.store = true;
            std::istringstream names(value);
            for (std::string name; std::getline(names, name, ',');) {
                if (!trim(name).empty()) out.cores.push_back(trim(name));
            }
            return out;
        }
        return std::nullopt;
    }

    // `packages`: {"com.retroarch": {"store": true, "cores": ["fceumm"]}}.
    json set_android_cores(const json &payload) {
        std::map<std::string, AndroidCores> told;
        const json packages = payload.value("packages", json::object());
        for (const auto &[package, row] : packages.items()) {
            told[package] = {get_bool(row, "store"), string_list(row, "cores")};
        }
        android_cores_ = std::move(told);
        // `installed`: every emulator package here now.  The environment has
        // the list from when the app started, before one was installed.
        if (payload.contains("installed") && payload["installed"].is_array()) {
            const auto installed = string_list(payload, "installed");
            if (!android_installed_ || *android_installed_ != installed) flatpak_cache_.reset();
            android_installed_ = installed;
        }
        return {{"packages", android_cores_.size()}};
    }

    // The cores `package` can run `platform` with, an installed one first.
    // Nothing when the emulator takes no core, or this build has none for it.
    std::vector<std::string> android_platform_cores(const json &spec, const std::string &package,
                                                    const std::string &platform) const {
        const json core = spec.value("core", json::object());
        std::vector<std::string> out = string_list(core.value("platform_cores", json::object()), platform);
        const auto told = android_cores(package);
        const json limits = core.value("package_cores", json::object());
        if (limits.contains(package) && (!told || told->store)) {
            const auto offered = string_list(limits, package);
            out.erase(std::remove_if(out.begin(), out.end(), [&](const std::string &name) {
                return std::find(offered.begin(), offered.end(), name) == offered.end();
            }), out.end());
        }
        if (told && told->store) {
            std::stable_partition(out.begin(), out.end(), [&](const std::string &name) {
                return std::find(told->cores.begin(), told->cores.end(), name) != told->cores.end();
            });
        }
        return out;
    }

    // What an emulator is on this machine for one platform.  On Android a
    // RetroArch build without a core for the platform cannot play it, so
    // neither it nor the page to install it from counts for that platform.
    json detect_for(const std::string &platform, const json &emulator, const AppList &apps) const {
        json row = detect_emulator(catalog_, emulator, path_context(), apps);
        if (os_.family != "android") return row;
        row["setup"] = android_setup(emulator, platform);
        const json spec = launch_spec(get_string(emulator, "id"));
        if (!spec.is_object() || !spec.value("core", json::object()).value("required", false)) return row;
        const auto plays = [&](const std::string &package) { return !android_platform_cores(spec, package, platform).empty(); };
        json installs = json::array(), methods = json::array();
        for (const auto &item : row["installs"]) if (plays(get_string(item, "app_id"))) installs.push_back(item);
        for (const auto &method : row["install_methods"]) {
            const auto packages = string_list(method, "android_packages");
            if (packages.empty() || std::any_of(packages.begin(), packages.end(), plays)) methods.push_back(method);
        }
        // Installed, but as the build without this platform's core.
        row["other_build"] = installs.empty() && row.value("installed", false);
        // A build that hides its cores opens on a black screen when one is
        // missing, so the core to download is a step of its own.
        std::string unseen;
        for (const auto &item : installs) {
            const std::string package = get_string(item, "app_id");
            const std::string core = android_platform_cores(spec, package, platform).front();
            const auto told = android_cores(package);
            const bool store = told && told->store;
            if (store && std::find(told->cores.begin(), told->cores.end(), core) != told->cores.end()) {
                unseen.clear();
                break;
            }
            if (!store && unseen.empty()) unseen = core;
        }
        if (!unseen.empty()) {
            const std::string name = get_string(emulator, "name");
            row["setup"].push_back("Open " + name + " once and allow it to use files. Then open Online Updater, Core Downloader, and download the " +
                                   unseen + " core. This version hides its cores from other apps, so a missing one only shows as a black screen.");
        }
        row["installs"] = installs;
        row["install_methods"] = methods;
        row["installed"] = !installs.empty();
        row["preferred_variant"] = installs.empty() ? "" : installs.front().value("variant", "");
        if (installs.empty()) row["install_state"] = "manual_required";
        return row;
    }

    // What a person has to do once inside the emulator: Android lets no other
    // app write its settings or hand it a BIOS file.
    json android_setup(const json &emulator, const std::string &platform) const {
        json out = json::array();
        const json *found = catalog_.platform(platform);
        if (!found) return out;
        const std::string storage = path_context().variable("android_storage") + "/";
        const auto shown = [&](const fs::path &path) {
            const std::string text = path_string(path);
            return starts_with(text, storage) ? text.substr(storage.size()) : text;
        };
        const std::string folder = platform_folder(*found, layout_.naming);
        for (const auto &row : emulator.value("android_setup", json::array())) {
            // A step for some platforms only is an object that names them.
            const auto only = row.is_object() ? string_list(row, "platforms") : std::vector<std::string>();
            if (!only.empty() && std::find(only.begin(), only.end(), get_string(*found, "id")) == only.end()) continue;
            std::string step = row.is_object() ? get_string(row, "text") : row.get<std::string>();
            step = replaced(step, "{bios_folder}", shown(layout_.bios_root / folder));
            out.push_back(replaced(step, "{rom_folder}", shown(layout_.roms_root / folder)));
        }
        return out;
    }

    static std::string replaced(std::string text, const std::string &key, const std::string &value) {
        for (size_t at = text.find(key); at != std::string::npos; at = text.find(key, at + value.size())) {
            text.replace(at, key.size(), value);
        }
        return text;
    }

    // The emulator a platform uses unless another is chosen.  Android has its
    // own answer where the desktop one does not exist there, or cannot be set
    // up without the person's help.
    std::string default_emulator(const json &platform, const json &candidates) const {
        const std::string wanted = get_string(platform, "default_emulator");
        if (os_.family != "android") return wanted;
        for (const std::string &id : {get_string(platform, "android_emulator"), wanted}) {
            for (const auto &item : candidates) if (!id.empty() && get_string(item, "id") == id) return id;
        }
        return candidates.empty() ? "" : get_string(candidates.front(), "id");
    }

    // Flycast opens the generic Arcade platform's NAOMI sets and none of its
    // MAME ones, so on Android it is used there only when a person picks it.
    bool only_by_choice(const json &platform, const std::string &emulator_id) const {
        if (os_.family != "android") return false;
        const auto ids = string_list(platform, "android_by_choice");
        return std::find(ids.begin(), ids.end(), emulator_id) != ids.end();
    }

    // A platform's emulators on this system.  A frontend whose launch here
    // needs a core, and lists none for the platform, cannot play it: RetroArch
    // has no PS2 core on Android, so it is not offered for PS2 there.  Nor is
    // an emulator that has no Android launch, or one that exists only there.
    json platform_emulators(const std::string &id) const {
        json out = json::array();
        const json *found = catalog_.platform(id);
        const std::string canonical = found ? get_string(*found, "id") : id;
        for (const auto &emulator : catalog_.emulators_for_platform(id)) {
            const std::string emulator_id = get_string(emulator, "id");
            const json spec = launch_spec(emulator_id);
            if (os_.family == "android" ? !spec.is_object() : android_only(emulator_id)) continue;
            // An emulator with no code for this processor cannot be installed.
            if (!runs_here(string_list(emulator, "android_abis"))) continue;
            if (spec.is_object()) {
                const json core = spec.value("core", json::object());
                const json listed = core.value("platform_cores", json::object()).value(canonical, json::array());
                if (core.value("required", false) && listed.empty()) continue;
            }
            out.push_back(emulator);
        }
        return out;
    }

    bool android_only(const std::string &emulator_id) const {
        const json item = launch_data_.value("emulators", json::object()).value(emulator_id, json::object());
        return item.contains("android") && !item.contains("linux") && !item.contains("windows") && !item.contains("macos");
    }

    json emulators(const std::string &platform_id) {
        json list = json::array();
        const json *platform = catalog_.platform(platform_id);
        const std::string canonical = platform ? get_string(*platform, "id") : platform_id;
        const AppList apps = flatpak_apps();
        const json candidates = platform_id.empty() ? catalog_.emulators : platform_emulators(platform_id);
        int installed = 0;
        for (const auto &emulator : candidates) {
            json detected = platform_id.empty() ? detect_emulator(catalog_, emulator, path_context(), apps)
                                                : detect_for(canonical, emulator, apps);
            if (detected.value("installed", false)) installed++;
            list.push_back(detected);
        }
        describe_methods(list);
        return json{{"emulators", list}, {"count", list.size()}, {"installed_count", installed},
                    {"host_os", os_.canonical()}, {"platform", platform_id}};
    }

    // `preferred` is the emulator a person chose for this platform, by id or
    // name. It wins even before it is installed.
    json platform_mapping(const std::string &platform_id, const std::string &preferred = {}) {
        const json *platform = catalog_.platform(platform_id);
        if (!platform) return nullptr;
        const std::string id = get_string(*platform, "id");
        const AppList apps = flatpak_apps();
        json chosen;
        json detected = json::array();
        json default_candidate;
        const json offered = platform_emulators(id);
        const std::string default_id = default_emulator(*platform, offered);
        for (const auto &emulator : offered) {
            json candidate = detect_for(id, emulator, apps);
            detected.push_back(candidate);
        }
        describe_methods(detected);
        for (const auto &candidate : detected) if (candidate.value("id", "") == default_id) default_candidate = candidate;
        for (const char *key : {"id", "name"}) {
            for (const auto &candidate : detected) {
                if (chosen.is_null() && !preferred.empty() && lower(get_string(candidate, key)) == lower(preferred)) chosen = candidate;
            }
        }
        const std::string choice = chosen.is_null() ? std::string() : get_string(chosen, "id");
        // On Android an installed emulator that can start the game now goes
        // before RetroArch still waiting for its core.
        const auto ready = [&](const json &candidate) {
            return candidate.value("installed", false) &&
                   (os_.family != "android" || android_core_ready(id, get_string(candidate, "id"), candidate));
        };
        for (const bool any : {false, true}) {
            const auto fits = [&](const json &candidate) {
                if (only_by_choice(*platform, get_string(candidate, "id"))) return false;
                return any ? candidate.value("installed", false) : ready(candidate);
            };
            if (chosen.is_null() && !default_candidate.is_null() && fits(default_candidate)) chosen = default_candidate;
            for (const auto &candidate : detected) if (chosen.is_null() && fits(candidate)) chosen = candidate;
        }
        if (chosen.is_null() && !default_candidate.is_null()) chosen = default_candidate;
        if (chosen.is_null() && !detected.empty()) chosen = detected.front();
        const std::string folder = platform_folder(*platform, layout_.naming);
        const fs::path path = layout_.roms_root / folder;
        const std::string launcher = chosen.is_null() ? std::string() : get_string(chosen, "id");
        json fields = bios_fields(id, launcher);
        fields.update(core_fields(id, launcher, detected));
        std::string launcher_path;
        if (!chosen.is_null() && !chosen["installs"].empty()) launcher_path = get_string(chosen["installs"].front(), "path");
        json result = {
            {"platform", id}, {"slug", id}, {"name", get_string(*platform, "name", id)},
            {"dir", folder}, {"path", path_string(path)}, {"exists", fs::is_directory(path)},
            {"launcher", chosen.is_null() ? "" : chosen.value("id", "")},
            {"launcher_name", chosen.is_null() ? "" : chosen.value("name", "")},
            {"launcher_path", launcher_path}, {"emulator_choice", choice},
            {"states_root", launcher.empty() ? std::string() : states_root(*catalog_.emulator(launcher))},
            {"launcher_ready", !chosen.is_null() && chosen.value("installed", false)},
            {"launcher_url", chosen.is_null() ? "" : chosen.value("homepage", "")},
            {"core", ""}, {"source", "emulibrary"}, {"bios_folder", path_string(layout_.bios_root)},
            {"storage_status", json::array()}, {"storage_missing", json::array()},
            {"storage_folder", ""}, {"emulator", chosen}, {"emulators", detected},
            {"installed_count", 0}, {"layout", layout_json()},
        };
        int installed_count = 0;
        for (const auto &candidate : detected) if (candidate.value("installed", false)) installed_count++;
        result["installed_count"] = installed_count;
        for (auto it = fields.begin(); it != fields.end(); ++it) result[it.key()] = it.value();
        return result;
    }

    // Whether an installed Android emulator has a core for the platform, as far
    // as this machine can tell: a build that hides its cores is taken at its word.
    bool android_core_ready(const std::string &platform, const std::string &emulator, const json &status) const {
        const json spec = launch_spec(emulator);
        if (!spec.is_object() || !spec.value("core", json::object()).value("required", false)) return true;
        for (const auto &item : status.value("installs", json::array())) {
            const std::string package = get_string(item, "app_id");
            const auto told = android_cores(package);
            const auto cores = android_platform_cores(spec, package, platform);
            if (cores.empty()) continue;
            if (!told || !told->store) return true;
            if (std::find(told->cores.begin(), told->cores.end(), cores.front()) != told->cores.end()) return true;
        }
        return false;
    }

    // An intent, not a process, as launch._android_plan builds it: a front-end
    // app sends it with startActivity; `am start` serves Termux or adb shell.
    json android_launch_plan(const json &payload, const std::string &id, const json &platform,
                             const json &chosen, const json &status, const json &spec) const {
        const std::string emulator_id = get_string(chosen, "id");
        const std::string name = get_string(chosen, "name", emulator_id);
        json base = {{"platform", id}, {"platform_name", get_string(platform, "name", id)},
                     {"emulator", emulator_id}, {"emulator_name", name}};
        const json core_spec = spec.value("core", json::object());
        const bool needs_core = core_spec.value("required", false);
        // The build to start: one whose core is installed, else the first that
        // has a core for this platform.
        std::string package, core = needs_core ? get_string(payload, "core") : std::string();
        bool verified = false, without_core = false;
        for (const auto &wanted : string_list(chosen, "android_packages")) {
            const json installs = status.value("installs", json::array());
            const bool here = std::any_of(installs.begin(), installs.end(), [&](const json &item) { return get_string(item, "app_id") == wanted; });
            if (!here || verified) continue;
            if (!needs_core) {
                if (package.empty()) package = wanted;
                continue;
            }
            auto cores = android_platform_cores(spec, wanted, id);
            const std::string asked = get_string(payload, "core");
            if (!asked.empty()) cores = {asked};
            if (cores.empty()) { without_core = true; continue; }
            const auto told = android_cores(wanted);
            const bool has = told && told->store &&
                             std::find(told->cores.begin(), told->cores.end(), cores.front()) != told->cores.end();
            if (package.empty() || has) package = wanted, core = cores.front(), verified = has;
        }
        auto refuse = [&](const std::string &reason, const std::string &message) {
            json out = base;
            out["available"] = false;
            out["reason"] = reason;
            out["message"] = message;
            if (!package.empty()) out["package"] = package;
            return out;
        };
        if (package.empty() && without_core) {
            json out = refuse("CORE_NOT_IN_BUILD", "The installed " + name + " has no core for " + get_string(platform, "name", id) +
                              ". Install " + name + " from its own website, which has every core; both can stay installed.");
            for (const auto &method : string_methods(chosen, id, spec)) if (out.value("install_source", "").empty()) out["install_source"] = method;
            return out;
        }
        if (package.empty()) {
            json out = refuse("EMULATOR_NOT_INSTALLED", "no " + name + " package is installed");
            out["android_packages"] = chosen.value("android_packages", json::array());
            out["install_state"] = status.value("install_state", "not_installed");
            return out;
        }
        const std::string rom_path = get_string(payload, "rom_path");
        const std::string rom_uri = get_string(payload, "rom_uri");
        const std::string rom_kind = get_string(spec, "rom", "uri");
        json notes = spec.value("notes", json::array());
        if (rom_kind == "uri") {
            if (!starts_with(rom_uri, "content://")) {
                return refuse("ROM_URI_REQUIRED", name + " for Android opens games through the Storage Access Framework: "
                              "pass rom_uri, a content:// URI the front-end holds a grant for");
            }
        } else {
            if (rom_path.empty() || rom_path.front() != '/') return refuse("ROM_PATH_NOT_ABSOLUTE", "rom_path must be an absolute path on this device");
            if (os_.api_level >= 30) notes.push_back("On Android 11 and later " + name + " needs All files access to open a file path.");
        }
        if (needs_core && core.empty()) return refuse("CORE_REQUIRED", "no " + name + " core is listed for " + get_string(platform, "name", id));
        // An emulator that starts installed titles needs the game's title ID,
        // which its file name carries or nothing does.
        std::string title_id;
        const std::string title_pattern = get_string(spec, "title_id");
        if (!title_pattern.empty()) {
            std::smatch match;
            const std::string file = to_utf8(from_utf8(rom_path).filename());
            if (std::regex_search(file, match, std::regex(title_pattern))) title_id = match.str();
        }
        const bool titled = title_pattern.empty() || !title_id.empty();
        // A platform of its own: MAME has to be told which machine to run and
        // what the file is.
        const json own = spec.value("platforms", json::object()).value(id, json::object());
        std::string media, media_args, lead_args;
        if (!own.empty()) {
            media = own.value("media", json::object()).value(lower(from_utf8(rom_path).extension().string()), get_string(own, "media_default"));
            const std::string extra = own.value("media_args", json::object()).value(media, std::string());
            if (!extra.empty()) media_args = " " + extra;
            if (!get_string(own, "lead_args").empty()) lead_args = " " + get_string(own, "lead_args");
        }
        const PathContext ctx = path_context();
        // The game's own path goes in last: its name may hold any text.
        const std::vector<std::pair<std::string, std::string>> mapping = {
            {"{package}", package}, {"{core}", core}, {"{title_id}", title_id},
            {"{android_storage}", ctx.variable("android_storage")},
            {"{lead_args}", lead_args}, {"{media_args}", media_args}, {"{media}", media},
            {"{bios_folder}", path_string(layout_.bios_root / platform_folder(platform, layout_.naming))},
            {"{bios_root}", path_string(layout_.bios_root)},
            {"{rom_dir}", path_string(from_utf8(rom_path).parent_path())},
            {"{rom_uri}", rom_uri}, {"{rom_path}", rom_path}};
        auto sub = [&](std::string text) {
            for (const auto &[key, value] : mapping) text = replaced(std::move(text), key, value);
            return text;
        };
        const std::string component = package + "/" + sub(get_string(spec, "activity"));
        std::vector<std::string> command = {"am", "start", "-n", component};
        json intent = {{"package", package}, {"component", component}, {"action", nullptr}, {"data", nullptr},
                       {"categories", json::array()}, {"extras", json::object()}, {"extras_bool", json::object()},
                       {"flags", spec.value("flags", json::array())}};
        if (!get_string(spec, "action").empty()) {
            intent["action"] = sub(get_string(spec, "action"));
            command.insert(command.end(), {"-a", intent["action"].get<std::string>()});
        }
        for (const auto &category : spec.value("categories", json::array())) {
            intent["categories"].push_back(sub(category.get<std::string>()));
            command.insert(command.end(), {"-c", intent["categories"].back().get<std::string>()});
        }
        const std::string data = own.empty() ? get_string(spec, "data") : get_string(own, "data");
        if (!data.empty()) {
            intent["data"] = sub(data);
            command.insert(command.end(), {"-d", intent["data"].get<std::string>()});
        }
        static const std::map<std::string, std::string> am_flags = {
            {"ACTIVITY_CLEAR_TASK", "--activity-clear-task"}, {"ACTIVITY_CLEAR_TOP", "--activity-clear-top"},
            {"ACTIVITY_NEW_TASK", "--activity-new-task"}};
        for (const auto &flag : spec.value("flags", json::array())) {
            const auto found = am_flags.find(flag.get<std::string>());
            if (found != am_flags.end()) command.push_back(found->second);
        }
        const json extras_spec = !titled ? json::object() : spec.value(own.empty() ? "extras" : "platforms_extras", json::object());
        for (const auto &[key, value] : extras_spec.items()) {
            intent["extras"][key] = sub(value.get<std::string>());
            command.insert(command.end(), {"-e", key, intent["extras"][key].get<std::string>()});
        }
        intent["extras_array"] = json::object();
        const json arrays_spec = titled ? spec.value("extras_array", json::object()) : json::object();
        for (const auto &[key, values] : arrays_spec.items()) {
            std::string joined;
            for (const auto &value : values) {
                const std::string item = sub(value.get<std::string>());
                intent["extras_array"][key].push_back(item);
                joined += (joined.empty() ? "" : ",") + item;
            }
            command.insert(command.end(), {"--esa", key, joined});
        }
        if (!titled) notes.push_back("The file name has no title ID, so " + name + " opens at its own list of games.");
        if (!titled && get_bool(spec, "open_app_without_title")) {
            intent["open_app"] = true;
            command = {"monkey", "-p", package, "-c", "android.intent.category.LAUNCHER", "1"};
        }
        const json extras_bool_spec = spec.value("extras_bool", json::object());
        for (const auto &[key, value] : extras_bool_spec.items()) {
            intent["extras_bool"][key] = value.get<bool>();
            command.insert(command.end(), {"--ez", key, value.get<bool>() ? "true" : "false"});
        }
        if (os_.api_level >= 29) {
            notes.push_back("Android 10 and later only let an app start another app's activity while it is in the foreground.");
        }
        json plan = base;
        plan["available"] = true;
        plan["launch"] = "android_intent";
        plan["package"] = package;
        plan["intent"] = intent;
        plan["command"] = command;
        plan["rom"] = {{"kind", rom_kind}, {"path", rom_path}, {"uri", rom_uri.empty() ? json(nullptr) : json(rom_uri)}};
        plan["api_level"] = os_.api_level;
        plan["notes"] = notes;
        plan["setup"] = android_setup(chosen, id);
        if (!core.empty()) {
            const auto told = android_cores(package);
            plan["core"] = {{"name", core}, {"verified", verified}, {"missing", told && told->store && !verified}};
        }
        return plan;
    }

    // The pages that install a build of this emulator which plays the platform.
    std::vector<std::string> string_methods(const json &emulator, const std::string &platform, const json &spec) const {
        std::vector<std::string> out;
        for (const auto &method : emulator.value("install_methods", json::array())) {
            const auto packages = string_list(method, "android_packages");
            if (std::any_of(packages.begin(), packages.end(), [&](const std::string &package) {
                    return !android_platform_cores(spec, package, platform).empty(); })) out.push_back(get_string(method, "source"));
        }
        return out;
    }

    // What a sandboxed emulator must be let into to open a game. A Flatpak sees
    // only what its package asks for: Dolphin, PCSX2 and DuckStation ask for no
    // folder, and "home" leaves out a Steam Deck's SD card in /run/media. The
    // whole game library when the game is in it, as a disc names files outside
    // its own folder; and where a link in it leads.
    std::vector<fs::path> game_folders(const fs::path &rom) const {
        const auto holds = [](const fs::path &folder, const fs::path &path) {
            const fs::path inside = path.lexically_normal().lexically_relative(folder.lexically_normal());
            return !inside.empty() && *inside.begin() != "..";
        };
        std::error_code ec;
        const auto folder_of = [&](const fs::path &path) { return fs::is_directory(path, ec) ? path : path.parent_path(); };
        std::vector<fs::path> out = {holds(layout_.roms_root, rom) ? layout_.roms_root : folder_of(rom)};
        const fs::path real = fs::weakly_canonical(rom, ec);
        if (!ec && !holds(fs::weakly_canonical(out.front(), ec), real)) out.push_back(folder_of(real));
        return out;
    }

    // Flatpak reads ":ro" and the like off the end of a path, so a colon in one
    // is escaped.
    static std::string flatpak_path(const fs::path &path) {
        std::string out;
        for (const char c : path_string(path)) {
            if (c == ':' || c == '\\') out += '\\';
            out += c;
        }
        return out;
    }

    json launch_plan(const json &payload) {
        const std::string platform_id = get_string(payload, "platform");
        const std::string rom_path = get_string(payload, "rom_path");
        const std::string requested_emulator = get_string(payload, "emulator");
        if (platform_id.empty() || rom_path.empty()) {
            throw DomainError("LAUNCH_ARGUMENT_MISSING", "platform and rom_path are required");
        }
        const json *platform = catalog_.platform(platform_id);
        if (!platform) throw DomainError("PLATFORM_NOT_FOUND", "unknown platform " + platform_id);
        const std::string id = get_string(*platform, "id");
        json candidates = platform_emulators(id);
        if (!requested_emulator.empty()) {
            const json *emulator = catalog_.emulator(requested_emulator);
            if (!emulator) throw DomainError("EMULATOR_NOT_FOUND", "unknown emulator " + requested_emulator);
            bool supports = false;
            for (const auto &candidate : (*emulator).value("platforms", json::array())) {
                if (candidate.is_string() && candidate.get<std::string>() == id) supports = true;
            }
            if (!supports) throw DomainError("EMULATOR_PLATFORM_MISMATCH", get_string(*emulator, "name", requested_emulator) + " does not emulate " + get_string(*platform, "name", id));
            candidates = json::array({*emulator});
        }
        const AppList apps = flatpak_apps();
        const std::string default_id = default_emulator(*platform, candidates);
        json chosen;
        json chosen_status;
        json default_status;
        json first_installed;
        json first_installed_status;
        for (const auto &emulator : candidates) {
            json detected = requested_emulator.empty() ? detect_for(id, emulator, apps)
                                                       : detect_emulator(catalog_, emulator, path_context(), apps);
            if (detected.value("id", "") == default_id) {
                default_status = detected;
                if (detected.value("installed", false)) {
                    chosen = emulator;
                    chosen_status = detected;
                }
            }
            const bool offered = !requested_emulator.empty() || !only_by_choice(*platform, get_string(emulator, "id"));
            if (offered && detected.value("installed", false) && first_installed.is_null()) {
                first_installed = emulator;
                first_installed_status = detected;
            }
        }
        if (chosen.is_null() && !first_installed.is_null()) {
            chosen = first_installed;
            chosen_status = first_installed_status;
        }
        if (chosen.is_null() && !default_status.is_null()) {
            chosen = candidates.front();
            for (const auto &emulator : candidates) {
                if (get_string(emulator, "id") == default_id) chosen = emulator;
            }
            chosen_status = default_status;
        }
        if (chosen.is_null() && !candidates.empty()) {
            chosen = candidates.front();
            chosen_status = detect_emulator(catalog_, chosen, path_context(), apps);
        }
        if (chosen.is_null() && os_.family == "android" && !os_.abis.empty()) {
            return json{{"platform", id}, {"available", false}, {"reason", "NO_EMULATOR"},
                        {"message", "No emulator for " + get_string(*platform, "name", id) + " runs on this device's processor (" + os_.abis.front() + ")."}};
        }
        if (chosen.is_null()) return json{{"platform", id}, {"available", false}, {"reason", "NO_EMULATOR"},
                                          {"message", "no emulator is registered for this platform"}};
        const std::string emulator_id = get_string(chosen, "id");
        json spec = launch_spec(emulator_id);
        if (spec.is_null()) return json{{"platform", id}, {"emulator", emulator_id}, {"available", false},
                                        {"reason", "LAUNCH_NOT_SUPPORTED"},
                                        {"message", "no launch contract for " + get_string(chosen, "name", emulator_id)}};
        if (get_string(spec, "kind") == "android") return android_launch_plan(payload, id, *platform, chosen, chosen_status, spec);
        // A platform whose games start differently has args of its own.
        const json own = spec["platforms"].is_object() ? spec["platforms"].value(id, json::object()) : json::object();
        for (const char *key : {"args", "select", "select_extensions", "notes"}) {
            if (own.contains(key)) spec[key] = own[key];
        }
        const json installs = chosen_status.value("installs", json::array());
        json variant;
        for (const auto &kind : {"flatpak", "appimage", "native"}) {
            for (const auto &item : installs) {
                if (item.value("kind", "") == kind) { variant = item; break; }
            }
            if (!variant.is_null()) break;
        }
        if (variant.is_null()) {
            return json{{"platform", id}, {"emulator", emulator_id}, {"emulator_name", get_string(chosen, "name", emulator_id)},
                        {"available", false}, {"reason", "EMULATOR_NOT_INSTALLED"},
                        {"message", get_string(chosen, "name", emulator_id) + " is not installed for launch"},
                        {"install_state", chosen_status.value("install_state", "not_installed")}};
        }
        std::vector<std::string> base;
        fs::path source_rom = expand_user(rom_path, config_.home);
        if (!source_rom.is_absolute()) return json{{"platform", id}, {"emulator", emulator_id}, {"available", false},
                                                   {"reason", "ROM_PATH_NOT_ABSOLUTE"}, {"message", "rom_path must be an absolute local path"}};
        if (!fs::exists(source_rom)) return json{{"platform", id}, {"emulator", emulator_id}, {"available", false},
                                                 {"reason", "ROM_SELECTION_FAILED"}, {"message", "ROM path does not exist: " + path_string(source_rom)}};
        const std::string select = get_string(spec, "select");
        fs::path selected_rom = source_rom;
        if (select == "iso") {
            const std::string ext = lower(source_rom.extension().string());
            if (!(fs::is_regular_file(source_rom) && (ext == ".iso" || ext == ".xiso"))) {
                std::vector<fs::path> candidates_iso;
                if (fs::is_directory(source_rom)) {
                    for (const auto &entry : fs::directory_iterator(source_rom)) {
                        const std::string candidate_ext = lower(entry.path().extension().string());
                        if (entry.is_regular_file() && (candidate_ext == ".iso" || candidate_ext == ".xiso")) candidates_iso.push_back(entry.path());
                    }
                }
                const fs::path sibling = source_rom.parent_path() / (source_rom.stem().string() + ".iso");
                if (fs::is_regular_file(sibling)) candidates_iso.push_back(sibling);
                if (candidates_iso.empty()) return json{{"platform", id}, {"emulator", emulator_id}, {"available", false},
                                                        {"reason", "ROM_SELECTION_FAILED"},
                                                        {"message", "xemu needs an XISO (.iso) image; this install has no ISO"}};
                std::sort(candidates_iso.begin(), candidates_iso.end());
                selected_rom = candidates_iso.front();
            }
        } else if (select == "eboot") {
            // shadPS4 and shadPS5 start from a game folder's eboot.bin.
            // A PKG is not a game it can read, so say that instead of handing it over.
            const std::string ext = lower(source_rom.extension().string());
            const std::string name = get_string(chosen, "name", emulator_id);
            if (fs::is_regular_file(source_rom)) {
                if (ext == ".zar" || ext == ".elf" || lower(source_rom.filename().string()) == "eboot.bin") {
                    selected_rom = source_rom;
                } else if (ext == ".pkg") {
                    return json{{"platform", id}, {"emulator", emulator_id}, {"available", false},
                                {"reason", "ROM_SELECTION_FAILED"},
                                {"message", name + " runs installed game folders, not .pkg files; install or extract the PKG first"}};
                } else {
                    return json{{"platform", id}, {"emulator", emulator_id}, {"available", false},
                                {"reason", "ROM_SELECTION_FAILED"},
                                {"message", name + " needs a game folder with eboot.bin, a .zar archive or an .elf"}};
                }
            } else {
                const fs::path eboot = source_rom / "eboot.bin";
                if (!fs::is_regular_file(eboot)) {
                    return json{{"platform", id}, {"emulator", emulator_id}, {"available", false},
                                {"reason", "ROM_SELECTION_FAILED"},
                                {"message", "this game folder has no eboot.bin; " + name + " can only start an installed game"}};
                }
                selected_rom = eboot;
            }
        } else if (select == "game_file") {
            std::set<std::string> extensions;
            for (const auto &item : spec.value("select_extensions", json::array())) {
                if (item.is_string()) extensions.insert(lower(item.get<std::string>()));
            }
            if (extensions.empty()) extensions = {".nsp", ".xci", ".nca", ".nro", ".kip", ".kipx"};
            bool found = fs::is_regular_file(source_rom) && extensions.count(lower(source_rom.extension().string()));
            if (!found && fs::is_directory(source_rom)) {
                uintmax_t largest = 0;
                for (const auto &entry : fs::recursive_directory_iterator(source_rom,
                         fs::directory_options::skip_permission_denied)) {
                    if (!entry.is_regular_file()) continue;
                    if (!extensions.count(lower(entry.path().extension().string()))) continue;
                    const uintmax_t size = fs::file_size(entry.path());
                    if (size > largest) { largest = size; selected_rom = entry.path(); found = true; }
                }
            }
            if (!found) return json{{"platform", id}, {"emulator", emulator_id}, {"available", false},
                                    {"reason", "ROM_SELECTION_FAILED"},
                                    {"message", "this emulator needs a game file, but the install contains only loose files"}};
        }
        if (variant.value("kind", "") == "flatpak") {
            base = {"flatpak", "run"};
            for (const auto &folder : game_folders(selected_rom)) base.push_back("--filesystem=" + flatpak_path(folder));
            base.push_back(variant.value("app_id", ""));
        } else {
            base = {variant.value("path", "")};
        }
        fs::path core_path;
        std::vector<std::string> available_cores;
        const json core = spec.value("core", json::object());
        if (core.value("required", false)) {
            std::vector<fs::path> core_dirs;
            for (const auto &pattern : core.value("dirs", json::array())) {
                if (!pattern.is_string()) continue;
                const auto expanded = path_context().expand(pattern.get<std::string>(), variant.value("app_id", ""));
                if (expanded) core_dirs.push_back(*expanded);
            }
            std::map<std::string, fs::path> found;
            for (const auto &dir : core_dirs) {
                if (!fs::is_directory(dir)) continue;
                std::error_code ec;
                const std::string suffix = os_.family == "windows" ? "_libretro.dll" : os_.family == "macos" ? "_libretro.dylib" : "_libretro.so";
                for (fs::directory_iterator it(dir, fs::directory_options::skip_permission_denied, ec), end; !ec && it != end; it.increment(ec)) {
                    const std::string name = to_utf8(it->path().filename());
                    if (!ends_with(name, suffix)) continue;
                    const std::string stem = name.substr(0, name.size() - suffix.size());
                    available_cores.push_back(stem);
                    found.emplace(stem, it->path());  // the first folder wins
                }
            }
            std::sort(available_cores.begin(), available_cores.end());
            available_cores.erase(std::unique(available_cores.begin(), available_cores.end()), available_cores.end());
            const std::string requested_core = get_string(payload, "core");
            if (!requested_core.empty()) {
                const auto it = found.find(requested_core);
                if (it == found.end()) return json{{"platform", id}, {"emulator", emulator_id}, {"available", false},
                                                   {"reason", "CORE_REQUIRED"}, {"message", "libretro core '" + requested_core + "' is not installed"},
                                                   {"available_cores", available_cores}};
                core_path = it->second;
            } else {
                std::vector<std::string> preferred;
                const json preferred_json = core.value("platform_cores", json::object()).value(id, json::array());
                for (const auto &item : preferred_json) if (item.is_string()) preferred.push_back(item.get<std::string>());
                for (const auto &name : preferred) {
                    const auto it = found.find(name);
                    if (it != found.end()) { core_path = it->second; break; }
                }
                // A platform that names its cores must not accept a different
                // one: a NES rom in a Game Boy emulator starts, and is wrong.
                if (core_path.empty() && !preferred.empty()) {
                    std::string tried;
                    for (const auto &name : preferred) tried += (tried.empty() ? "" : ", ") + name;
                    return json{{"platform", id}, {"emulator", emulator_id},
                                {"emulator_name", get_string(chosen, "name", emulator_id)},
                                {"available", false}, {"reason", "CORE_REQUIRED"},
                                {"message", "no libretro core for this platform is installed (tried " + tried + ")"},
                                {"available_cores", available_cores}};
                }
                if (core_path.empty() && !found.empty()) core_path = found.begin()->second;
            }
            if (core_path.empty()) return json{{"platform", id}, {"emulator", emulator_id}, {"emulator_name", get_string(chosen, "name", emulator_id)},
                                               {"available", false}, {"reason", "CORE_REQUIRED"},
                                               {"message", "no libretro core is installed for this platform"},
                                               {"available_cores", available_cores}};
        }
        std::string binary_dir = variant.value("path", "");
        binary_dir.erase(std::min(binary_dir.find_last_of("/\\"), binary_dir.size()));
        auto substitute = [&](const std::string &input) {
            std::string text = input;
            const std::map<std::string, std::string> values = {
                {"rom_path", path_string(selected_rom)}, {"source_rom", path_string(source_rom)},
                {"core_path", path_string(core_path)}, {"app_id", variant.value("app_id", "")},
                {"binary", variant.value("path", "")}, {"home", path_string(config_.home)},
                {"binary_dir", binary_dir},
                {"rom_dir", path_string(selected_rom.parent_path())}, {"rom_name", path_string(selected_rom.stem())},
                {"bios_folder", path_string(layout_.bios_root / platform_folder(*platform, layout_.naming))},
                {"data_home", path_string(path_context().data_home)}};
            for (const auto &[key, value] : values) {
                size_t at = 0;
                while ((at = text.find("{" + key + "}", at)) != std::string::npos) {
                    text.replace(at, key.size() + 2, value);
                    at += value.size();
                }
            }
            return text;
        };
        std::vector<std::string> command = base;
        if (!core_path.empty()) {
            for (const auto &arg : core.value("args", json::array({"-L", "{core_path}"}))) {
                if (arg.is_string()) command.push_back(substitute(arg.get<std::string>()));
            }
        }
        json args = spec.value("args", json::array({"{rom_path}"}));
        if (variant.value("kind", "") == "flatpak" && spec["args_flatpak"].is_array()) args = spec["args_flatpak"];
        for (const auto &arg : args) {
            if (arg.is_string()) command.push_back(substitute(arg.get<std::string>()));
        }
        json command_json = command;
        json argv_json = json::array();
        for (size_t i = 1; i < command.size(); ++i) argv_json.push_back(command[i]);
        // A portable emulator (shadPS5 writes user/ beside its working
        // directory) must not be started inside the game folder: that is a
        // read-only RomM share as often as not.
        std::string cwd = path_string(fs::is_regular_file(selected_rom) ? selected_rom.parent_path() : selected_rom);
        const std::string cwd_template = get_string(spec, "cwd");
        const std::string own_cwd = substitute(cwd_template);
        if (!own_cwd.empty()) cwd = own_cwd;  // a Flatpak has no {binary_dir}
        return json{{"platform", id}, {"platform_name", get_string(*platform, "name", id)},
                    {"emulator", emulator_id}, {"emulator_name", get_string(chosen, "name", emulator_id)},
                    {"available", true}, {"variant", variant.value("variant", "")},
                    {"variant_kind", variant.value("kind", "")}, {"base", base},
                    {"command", command_json}, {"argv", argv_json},
                    {"env", spec.value("env", json::object())},
                    {"cwd", cwd},
                    {"rom_path", path_string(selected_rom)}, {"source_rom", path_string(source_rom)},
                    {"core", core_path.empty() ? json(nullptr) : json(path_string(core_path))},
                    {"available_cores", available_cores}, {"bios", nullptr}, {"bios_ready", nullptr},
                    {"warnings", json::array()}, {"notes", spec.value("notes", json::array())},
                    {"install_state", chosen_status.value("install_state", "")},
                    {"requested_os", os_.canonical()}, {"host_os", os_.canonical()}};
    }

    json configs(const json &payload) {
        const std::string emulator = get_string(payload, "emulator");
        const std::string platform = get_string(payload, "platform");
        json items = json::array();
        // A device-specific config (the Steam Deck ones) only applies on that
        // device, exactly as the Python renderer decides it.
        const std::string device_id = get_string(device_json(), "id");
        for (const auto &config : configs_data_.value("configs", json::array())) {
            if (!emulator.empty() && get_string(config, "emulator") != emulator) continue;
            if (!platform.empty()) {
                bool found = false;
                for (const auto &item : config.value("platforms", json::array())) if (item.is_string() && item.get<std::string>() == platform) found = true;
                if (!found) continue;
            }
            json copy = config;
            const std::string device = get_string(config, "device");
            copy["applicable_on_this_host"] = os_matches(config.value("os", json::object())) &&
                                              (device.empty() || device == device_id);
            items.push_back(copy);
        }
        return json{{"configs", items}, {"items", items}, {"total", items.size()}, {"limit", 50}, {"offset", 0}};
    }

    json config_by_slug(const std::string &slug) {
        for (const auto &config : configs_data_.value("configs", json::array())) {
            if (get_string(config, "slug") == slug || get_string(config, "id") == slug) return config;
        }
        throw DomainError("CONFIG_NOT_FOUND", "unknown config " + slug);
    }

    json bios(const json &payload) {
        const std::string platform = get_string(payload, "platform");
        const std::string emulator = get_string(payload, "emulator");
        if (!catalog_.platform(platform)) throw DomainError("PLATFORM_NOT_FOUND", "unknown platform " + platform);
        return bios_scan(platform, emulator);
    }

    json saves(const json &payload) {
        const std::string platform = get_string(payload, "platform");
        const std::string emulator = get_string(payload, "emulator");
        if (!catalog_.platform(platform)) throw DomainError("PLATFORM_NOT_FOUND", "unknown platform " + platform);
        // RetroArch can be started on another folder than its settings name.
        const std::string folder = get_string(payload, "saves_folder");
        if (!folder.empty() && emulator != "retroarch") {
            throw DomainError("UNSUPPORTED", "saves_folder is for RetroArch only");
        }
        return saves_scan(platform, emulator, get_bool(payload, "checksum"), get_bool(payload, "include_locations"), folder);
    }

    json call(const std::string &method, const json &payload) {
        if (method == "status" || method == "system") return status();
        if (method == "layout" || method == "layout.get") return layout_json();
        if (method == "layout.set" || method == "set_layout") return set_layout(payload);
        if (method == "emulators") return emulators(get_string(payload, "platform"));
        if (method == "platform_mapping") {
            json mapping = platform_mapping(get_string(payload, "platform"), get_string(payload, "emulator"));
            if (mapping.is_null()) throw DomainError("PLATFORM_NOT_FOUND", "unknown platform " + get_string(payload, "platform"));
            return mapping;
        }
        if (method == "launch_plan" || method == "launch") return launch_plan(payload);
        if (method == "configs") return configs(payload);
        if (method == "config") return config_by_slug(get_string(payload, "slug"));
        if (method == "config.render") return config_files(payload, config_by_slug(get_string(payload, "slug")), true, false);
        if (method == "config.apply") return apply_config(payload);
        if (method == "config.first_run") return first_run(payload);
        if (method == "cheevos.status") return cheevos_status();
        if (method == "cheevos.support") return cheevos_support(payload);
        if (method == "cheevos.login" || method == "cheevos.logout") return cheevos_write(payload, method == "cheevos.login");
        if (method == "bios") return bios(payload);
        if (method == "bios.repair") return repair_bios(payload);
        if (method == "android.cores") return set_android_cores(payload);
        if (method == "cores") return cores(get_string(payload, "platform"), get_string(payload, "emulator", "retroarch"));
        if (method == "core.uninstall") return uninstall_core(payload);
        if (method == "saves") return saves(payload);
        if (method == "catalog") return catalog_.raw;
        if (method == "catalog.summary") return catalog_summary();
        throw DomainError("METHOD_NOT_FOUND", "unknown method " + method);
    }

    JobRunner &jobs() { return jobs_; }

    // What an install, update or removal needs, as a copy: those ask winget
    // and GitHub, and must not hold the library's lock while they wait.
    InstallHost install_host(const std::string &id) {
        const json *emulator = catalog_.emulator(id);
        if (!emulator) throw DomainError("EMULATOR_NOT_FOUND", "unknown emulator " + id);
        const PathContext ctx = path_context();
        InstallHost host;
        host.emulator = *emulator;
        host.detected = detect_emulator(catalog_, *emulator, ctx, flatpak_apps());
        for (const auto &method : emulator->value("install_methods", json::array())) {
            const json os = method.value("os", json::object());
            if (os_matches(os)) host.matching_os.push_back(os);
        }
        host.expand = [ctx](const std::string &pattern) { return ctx.expand(pattern); };
        host.family = os_.family;
        host.distro = os_.distro;
        host.canonical = os_.canonical();
        host.home = ctx.home;
        host.data_home = ctx.data_home;
        host.tools_root = ctx.layout.tools_root;
        host.env = host_environment();
#if !defined(_WIN32)
        host.env["HOME"] = ctx.home.string();
        host.env["XDG_CONFIG_HOME"] = ctx.config_home.string();
        host.env["XDG_DATA_HOME"] = ctx.data_home.string();
        host.env["XDG_STATE_HOME"] = ctx.state_home.string();
        host.env["XDG_CACHE_HOME"] = ctx.cache_home.string();
#endif
        return host;
    }

    // Trades a username and a password, or an earlier login token, for the
    // token emulators sign in with. Touches no file and no member, so it runs
    // outside the library's lock.
    static json cheevos_sign_in(const json &payload, bool with_password) {
        const std::string username = account_field(payload, "username", "username");
        const std::string secret = with_password ? account_field(payload, "password", "password") : account_field(payload, "token", "login token");
        const std::string replaced = env_value("EMULIBRARY_CHEEVOS_API");
        const HttpResponse answer = http_post_form(replaced.empty() ? "https://retroachievements.org/dorequest.php" : replaced,
            {{"r", "login2"}, {"u", username}, {with_password ? "p" : "t", secret}}, host_environment(), 15);
        if (answer.status == 0) {
            throw DomainError("CHEEVOS_UNREACHABLE", "retroachievements.org could not be reached (" + answer.error + ")",
                              "Check this machine's internet access and try again.");
        }
        const json data = json::parse(answer.body, nullptr, false);
        const json success = data.is_object() ? data.value("Success", json()) : json();
        if (answer.status != 200 || !(success == true || success == 1)) {
            const std::string message = data.is_object() ? get_string(data, "Error") : std::string();
            throw DomainError("CHEEVOS_LOGIN_REJECTED",
                              message.empty() ? "retroachievements.org rejected the sign-in (HTTP " + std::to_string(answer.status) + ")" : message.substr(0, 300),
                              "Check the RetroAchievements username and password, then try again. The Web API key is not a login token.");
        }
        const auto field = [&](const char *key) { return data.contains(key) ? data[key] : json(nullptr); };
        if (get_string(data, "User").empty() || get_string(data, "Token").empty()) {
            throw DomainError("CHEEVOS_BAD_RESPONSE", "retroachievements.org returned no login token");
        }
        return {{"username", field("User")}, {"token", field("Token")},
                {"profile", {{"points", field("Score")}, {"softcore_points", field("SoftcoreScore")},
                             {"messages", field("Messages")}, {"account_type", field("AccountType")}}}};
    }

    CoreInstall core_request(const json &payload) const {
        const std::string name = get_string(payload, "core");
        if (!std::regex_match(name, std::regex("[A-Za-z0-9_.+-]{1,64}"))) throw DomainError("CORE_NAME_INVALID", "Invalid core name.");
        const json info = cores(get_string(payload, "platform"), get_string(payload, "emulator", "retroarch"));
        if (info["supported"] != true) throw DomainError("CORE_NOT_SUPPORTED", get_string(info, "reason"));
        const auto preferred = string_list(info, "preferred"), folders = string_list(info, "core_dirs");
        if (std::find(preferred.begin(), preferred.end(), name) == preferred.end()) {
            throw DomainError("CORE_NOT_PREFERRED", name + " is not a preferred core for this platform.");
        }
        for (const auto &item : info["installed"]) {
            if (item["name"] == name && !get_bool(payload, "force")) throw DomainError("CORE_ALREADY_INSTALLED", name + " is already installed.");
        }
        if (folders.empty()) throw DomainError("CORE_DIRECTORY_MISSING", "No RetroArch core directory was found.");
        CoreInstall request;
        request.core = name;
        request.family = os_.family;
        request.arch = lower(os_.arch);
        std::error_code ec;
        for (const auto &folder : folders) {
            // A distribution's own core folder exists but belongs to root.
            if (request.folder.empty() && fs::is_directory(from_utf8(folder), ec) && writable(from_utf8(folder))) {
                request.folder = from_utf8(folder);
            }
        }
        if (request.folder.empty()) request.folder = from_utf8(folders.front());
        const PathContext ctx = path_context();
        for (const auto &binary : string_list(*catalog_.emulator("retroarch"), "binaries_" + os_.family)) {
            const auto path = ctx.expand(binary);
            if (path && request.retroarch.empty() && fs::is_regular_file(*path, ec)) request.retroarch = *path;
        }
        request.cache = ctx.cache_home / "emulibrary" / "cores";
        request.env = host_environment();
        return request;
    }

    json uninstall_core(const json &payload) const {
        const std::string name = get_string(payload, "core");
        const json info = cores(get_string(payload, "platform"), get_string(payload, "emulator", "retroarch"));
        for (const auto &item : info["installed"]) {
            if (item["name"] != name) continue;
            json out = {{"platform", info["platform"]}, {"emulator", info["emulator"]}, {"core", name}, {"path", item["path"]},
                        {"dry_run", get_bool(payload, "dry_run", true)}};
            if (out["dry_run"] == true) return out;
            std::error_code ec;
            if (!fs::remove(from_utf8(get_string(item, "path")), ec)) {
                throw DomainError("UNINSTALL_FAILED", name + " could not be removed: " + ec.message());
            }
            out["removed"] = true;
            return out;
        }
        throw DomainError("CORE_NOT_INSTALLED", name + " is not installed.");
    }

    // After a removal: the next question asks Flatpak again.
    void forget_installs() { flatpak_cache_.reset(); }

private:
    Config config_;
    json file_config_;
    Catalog catalog_;
    OsInfo os_;
    EmuDeckInfo emudeck_;
    Layout layout_;
    json bios_data_;
    json configs_data_;
    json launch_data_;
    json os_data_;
    json devices_data_;
    std::map<std::string, AndroidCores> android_cores_;
    std::optional<std::vector<std::string>> android_installed_;
    mutable std::optional<AppList> flatpak_cache_;
    mutable std::chrono::steady_clock::time_point flatpak_cache_at_{};
    mutable unsigned flatpak_cache_revision_ = 0;
    JobRunner jobs_;
    BiosScanner bios_;

    PathContext path_context() const {
        PathContext ctx;
        ctx.home = config_.home;
        ctx.family = os_.family;
        if (os_.family == "windows") {
            ctx.win_appdata = env_value("APPDATA").empty() ? config_.home / "AppData" / "Roaming" : fs::path(env_value("APPDATA"));
            ctx.win_documents = config_.home / "Documents";
            ctx.config_home = ctx.win_appdata;
            ctx.data_home = env_value("LOCALAPPDATA").empty() ? config_.home / "AppData" / "Local" : fs::path(env_value("LOCALAPPDATA"));
            ctx.state_home = ctx.data_home / "emulibrary";
            ctx.cache_home = ctx.data_home / "emulibrary" / "cache";
        } else {
            // macOS keeps the XDG roots on purpose: mGBA and PPSSPP really do
            // use ~/.config there, and the catalogue's {config_home} rows are
            // written that way. Emulators that use ~/Library get their own
            // rows through {mac_library}/{mac_appsupport}/{mac_documents}.
            // (This branch used to test for "darwin", which detect_os never
            // reports, so its Application Support mapping never ran.)
            if (os_.family == "macos") ctx.mac_appsupport = config_.home / "Library" / "Application Support";
            ctx.config_home = env_value("XDG_CONFIG_HOME").empty() ? config_.home / ".config" : fs::path(env_value("XDG_CONFIG_HOME"));
            ctx.data_home = env_value("XDG_DATA_HOME").empty() ? config_.home / ".local/share" : fs::path(env_value("XDG_DATA_HOME"));
            ctx.state_home = env_value("XDG_STATE_HOME").empty() ? config_.home / ".local/state" : fs::path(env_value("XDG_STATE_HOME"));
            ctx.cache_home = env_value("XDG_CACHE_HOME").empty() ? config_.home / ".cache" : fs::path(env_value("XDG_CACHE_HOME"));
        }
        ctx.layout = layout_;
        ctx.emudeck = emudeck_;
        return ctx;
    }

    // The flatpak list is asked once every few seconds, not once per process: a
    // person who installs an emulator from the app and comes back to the page
    // must not see "not installed" until the next restart.
    // On Android the same list holds installed packages instead: the caller's
    // EMULIBRARY_ANDROID_PACKAGES (an app targeting Android 11+ sees only what
    // its <queries> names), else the package manager, as Termux or adb shell can.
    AppList flatpak_apps() const {
        const auto now = std::chrono::steady_clock::now();
        const unsigned revision = jobs_.revision();
        if (flatpak_cache_ && flatpak_cache_revision_ == revision &&
            now - flatpak_cache_at_ < std::chrono::seconds(5)) return *flatpak_cache_;
        AppList apps;
#if !defined(_WIN32)
        if (os_.family == "android") {
            const char *given = std::getenv("EMULIBRARY_ANDROID_PACKAGES");
            std::string output;
            if (android_installed_) {
                for (const auto &package : *android_installed_) output += package + "\n";
            } else if (given) {
                output = given;
                std::replace(output.begin(), output.end(), ',', '\n');
            } else {
                output = run_command("cmd package list packages 2>/dev/null");
                if (output.find("package:") == std::string::npos) output = run_command("pm list packages 2>/dev/null");
            }
            std::istringstream stream(output);
            std::string line;
            while (std::getline(stream, line)) {
                line = trim(line);
                if (starts_with(line, "package:")) line = trim(line.substr(8));
                if (!line.empty()) apps[line];
            }
        } else if (command_exists("flatpak")) {
            const std::string output = run_command("flatpak list --app --columns=application,version,branch,installation 2>/dev/null");
            std::istringstream stream(output);
            std::string line;
            while (std::getline(stream, line)) {
                std::vector<std::string> fields;
                std::istringstream row(line);
                for (std::string field; std::getline(row, field, '\t');) fields.push_back(trim(field));
                fields.resize(std::max<size_t>(fields.size(), 4));
                if (!fields[0].empty()) apps[fields[0]] = {fields[1], fields[2], fields[3]};
            }
        }
#endif
        flatpak_cache_ = apps;
        flatpak_cache_at_ = now;
        flatpak_cache_revision_ = revision;
        return apps;
    }

    // Matches devices.json the way the Python core does: vendor against vendor and
    // model, products and boards by exact-or-substring, first match wins. A board
    // with no SMBIOS (a Raspberry Pi) is read from the device tree instead.
    json device_json() const {
        const char *dmi_override = std::getenv("EMULIBRARY_DMI_ROOT");
        const char *tree_override = std::getenv("EMULIBRARY_DEVICE_TREE");
        const fs::path dmi = (dmi_override && *dmi_override) ? fs::path(dmi_override) : fs::path("/sys/class/dmi/id");
        const fs::path tree = (tree_override && *tree_override) ? fs::path(tree_override)
                                                                : fs::path("/proc/device-tree/model");

        std::string product, vendor, board, model;
        // The error_code form: Android's SELinux denies /sys/class/dmi and
        // /proc/device-tree to apps and the shell, and the throwing form turned
        // that "permission denied" into a failed status call.
        auto is_file = [](const fs::path &path) {
            std::error_code ec;
            return fs::is_regular_file(path, ec);
        };
        if (is_file(dmi / "product_name")) product = trim(read_file(dmi / "product_name"));
        if (is_file(dmi / "sys_vendor")) vendor = trim(read_file(dmi / "sys_vendor"));
        if (is_file(dmi / "board_name")) board = trim(read_file(dmi / "board_name"));
        if (os_.family == "android") product = os_.model, vendor = os_.maker;
        if (product.empty() && is_file(tree)) {
            model = read_file(tree);
            while (!model.empty() && (model.back() == '\0' || model.back() == '\n' || model.back() == ' ')) {
                model.pop_back();
            }
            model = trim(model);
            if (!model.empty()) product = model;
        }

        json evidence = {{"product_name", product}, {"sys_vendor", vendor}, {"board_name", board}};
        if (!model.empty()) evidence["device_tree_model"] = model;
        if (os_.family == "android") evidence["android_device"] = os_.device;

        const std::string haystack = lower(vendor + " " + product);
        const std::string product_lower = lower(product);
        const std::string board_lower = lower(board);
        auto any_of = [](const json &items, const std::string &value) {
            for (const auto &item : items) {
                if (!item.is_string()) continue;
                const std::string needle = lower(item.get<std::string>());
                if (value == needle || value.find(needle) != std::string::npos) return true;
            }
            return false;
        };

        json matched = nullptr;
        bool precise = false;
        for (const auto &device : devices_data_.value("devices", json::array())) {
            if (get_string(device, "os_family") != os_.family) continue;
            const json match = device.value("match", json::object());
            if (!match.is_object() || match.empty()) continue;
            bool constrained = false;
            bool ok = true;
            if (match.contains("dmi_vendor") && match["dmi_vendor"].is_string()) {
                constrained = true;
                ok = ok && haystack.find(lower(match["dmi_vendor"].get<std::string>())) != std::string::npos;
            }
            if (match.contains("dmi_product") && match["dmi_product"].is_array() && !match["dmi_product"].empty()) {
                constrained = true;
                ok = ok && any_of(match["dmi_product"], product_lower);
            }
            if (match.contains("dmi_board") && match["dmi_board"].is_array() && !match["dmi_board"].empty()) {
                constrained = true;
                ok = ok && any_of(match["dmi_board"], board_lower);
            }
            if (match.contains("android_tv")) {
                constrained = true;
                ok = ok && get_bool(match, "android_tv") == os_.tv;
            }
            const auto names = string_list(match, "android_device");
            if (!names.empty()) {
                constrained = true;
                ok = ok && std::find(names.begin(), names.end(), os_.device) != names.end();
            }
            if (ok && constrained) {
                matched = device;
                precise = (match.contains("dmi_product") && match.contains("dmi_vendor")) || !names.empty();
                break;
            }
        }
        if (!matched.is_null()) {
            return json{{"id", get_string(matched, "id")},
                        {"label", get_string(matched, "label")},
                        {"os_family", get_string(matched, "os_family", os_.family)},
                        {"detected", true},
                        {"confidence", precise ? "high" : "medium"},
                        {"evidence", evidence},
                        {"display", matched.value("display", json::object())},
                        {"notes", matched.value("notes", json::array())}};
        }

        // Nothing matched: the family's own default profile, unambiguously unnamed.
        for (const auto &device : devices_data_.value("devices", json::array())) {
            const json defaults = device.value("default_for", json::array());
            bool wanted = false;
            for (const auto &item : defaults) {
                if (item.is_string() && item.get<std::string>() == os_.family) wanted = true;
            }
            if (!wanted) continue;
            return json{{"id", get_string(device, "id")},
                        {"label", get_string(device, "label")},
                        {"os_family", get_string(device, "os_family", os_.family)},
                        {"detected", false},
                        {"confidence", "low"},
                        {"evidence", evidence},
                        {"display", device.value("display", json::object())},
                        {"notes", device.value("notes", json::array())}};
        }
        return json{{"id", "unknown"}, {"label", "Unknown device"}, {"os_family", os_.family},
                    {"detected", false}, {"confidence", "low"}, {"evidence", evidence},
                    {"display", json::object()}, {"notes", json::array()}};
    }

    // The Python reference's os_spec_matches: each list is any-of, and a
    // version matches itself, its point releases, or "rolling". Windows is
    // compared by its marketing version ("10"/"11", from the build number),
    // Linux by the full VERSION_ID.
    bool os_matches(const json &os) const {
        if (!os.is_object()) return true;
        auto listed = [&](const char *key) {
            std::vector<std::string> out;
            const json value = os.value(key, json::array());
            if (value.is_string()) out.push_back(lower(value.get<std::string>()));
            if (value.is_array()) {
                for (const auto &item : value) {
                    if (item.is_string()) out.push_back(lower(item.get<std::string>()));
                    else if (item.is_number()) out.push_back(item.dump());
                }
            }
            return out;
        };
        auto contains = [](const std::vector<std::string> &items, const std::string &value) {
            return std::find(items.begin(), items.end(), value) != items.end();
        };
        const auto families = listed("families");
        const auto distros = listed("distros");
        const auto excludes = listed("exclude_distros");
        if (!families.empty() && !contains(families, os_.family)) return false;
        if (!distros.empty() && !contains(distros, os_.distro)) return false;
        if (!excludes.empty() && contains(excludes, os_.distro)) return false;
        const auto versions = listed("versions");
        if (!versions.empty()) {
            const std::string actual =
                os_.family == "linux" && !os_.version_full.empty() ? os_.version_full : os_.version;
            const bool any = std::any_of(versions.begin(), versions.end(), [&](const std::string &query) {
                return version_matches(query, actual);
            });
            if (!any) return false;
        }
        auto arches = listed("arch");
        for (auto &arch : arches) if (arch == "aarch64") arch = "arm64";
        const std::string arch = lower(os_.arch);
        if (!arches.empty() && !contains(arches, arch == "aarch64" ? "arm64" : arch)) return false;
        return true;
    }

    json launch_spec(const std::string &emulator_id) const {
        const json emulators = launch_data_.value("emulators", json::object());
        if (!emulators.contains(emulator_id)) return nullptr;
        const json item = emulators[emulator_id];
        if (get_string(item, "runtime_support", "supported") != "supported") return nullptr;
        // Android starts an app with an intent; no desktop argv falls back to it.
        if (os_.family == "android") {
            const json row = item.value("android", json());
            if (!row.is_object()) return nullptr;
            json spec = row;
            spec["kind"] = "android";
            return spec;
        }
        // The same keys as launch.load_specs: linux, windows, macos.
        const std::string host_key = os_.family == "macos" ? "macos"
                                   : os_.family == "windows" ? "windows" : "linux";
        json host = item.value(host_key, json::object());
        if (host.empty() && host_key != "linux") {
            // Installed native emulators take a ROM argument on every platform.
            // The Linux contract remains the best source for select/extensions,
            // but do not leak Linux-only core or env assumptions to the host.
            const json linux = item.value("linux", json::object());
            host = {{"args", linux.value("args", json::array({"{rom_path}"}))},
                    {"select", get_string(linux, "select")},
                    {"select_extensions", linux.value("select_extensions", json::array())},
                    {"cwd", get_string(linux, "cwd")},
                    {"platforms", linux.value("platforms", json::object())},
                    {"notes", linux.value("notes", json::array())}};
        }
        json spec = {
            {"args", host.value("args", json::array({"{rom_path}"}))},
            {"args_flatpak", host.value("args_flatpak", json())},
            {"platforms", host.value("platforms", json::object())},
            {"select", get_string(host, "select")},
            {"select_extensions", host.value("select_extensions", json::array())},
            {"cwd", get_string(host, "cwd")},
            {"env", host.value("env", json::object())},
            {"notes", host.value("notes", json::array())},
            {"core", host.value("core", json::object())},
            {"runtime_support", item.value("runtime_support", "supported")},
        };
        return spec;
    }

    // Where an emulator keeps one of its settings files on this machine.
    struct SettingsFile {
        fs::path path;
        std::string format;
        std::string error;  // why there is no path
    };
    SettingsFile settings_file(const json &emulator, const std::string &target_id) const {
        for (const auto &target : emulator.value("config_targets", json::array())) {
            if (get_string(target, "id") != target_id) continue;
            SettingsFile file;
            file.format = get_string(target, "format", "ini");
            const json paths = target.value("paths", json::object());
            std::vector<std::string> keys = {os_.family};
            if (os_.family == "linux") {
                const auto apps = flatpak_apps();
                const bool flatpak = apps.count(row_app_id(json::object(), emulator)) > 0;
                keys = {"linux-native"};
                if (flatpak) keys.insert(keys.begin(), "linux-flatpak");
                if (emudeck_.detected) keys.push_back("linux-emudeck");
                keys.push_back("linux-flatpak");
            }
            for (const auto &key : keys) {
                if (!paths.contains(key)) continue;
                const auto path = path_context().expand(get_string(paths, key), row_app_id(json::object(), emulator));
                if (path) file.path = *path;
                else file.error = "unresolved path variables in " + get_string(paths, key);
                return file;
            }
            file.error = "no path is registered for " + os_.family;
            return file;
        }
        return {{}, {}, "target is not registered for this emulator"};
    }

    fs::path backups_root() const { return config_.state_dir / "backups"; }

    // A config's files, merged with what is there. `only_absent` leaves every
    // key that already has a value alone.
    json config_files(const json &payload, const json &config, bool dry_run, bool only_absent) {
        const json *emulator = catalog_.emulator(get_string(config, "emulator"));
        if (!emulator) throw DomainError("EMULATOR_NOT_FOUND", "unknown emulator " + get_string(config, "emulator"));
        const bool os_ok = os_matches(config.value("os", json::object()));
        const std::string device = get_string(config, "device");
        const bool device_ok = device.empty() || device == get_string(device_json(), "id");
        if (!dry_run && !get_bool(payload, "force")) {
            if (!os_ok) throw DomainError("CONFIG_OS_MISMATCH", "this configuration is not for " + os_.canonical());
            if (!device_ok) throw DomainError("CONFIG_DEVICE_MISMATCH", "this configuration is for the device " + device);
        }
        json files = json::array();
        int written = 0, errors = 0;
        for (const auto &entry : config.value("settings", json::object()).value("files", json::array())) {
            const std::string target = get_string(entry, "target");
            json settings = entry.value("settings", json::object());
            const SettingsFile file = settings_file(*emulator, target);
            json row = {{"target", target}, {"format", file.format}, {"settings", settings}, {"path", nullptr}, {"exists", false},
                        {"changed", false}, {"action", "error"}, {"error", nullptr}};
            try {
                if (file.path.empty()) throw DomainError("CONFIG_NO_PATH", file.error);
                std::error_code ec;
                const bool exists = fs::is_regular_file(file.path, ec);
                const std::string existing = exists ? read_file(file.path) : std::string();
                if (only_absent && exists) {
                    json wanted = absent_settings(file.format, existing, settings);
                    // The one value that means "never set up", whatever it is.
                    for (const auto &[section, values] : settings.items()) {
                        if (values.is_object() && values.contains("SetupWizardIncomplete")) {
                            wanted[section]["SetupWizardIncomplete"] = values["SetupWizardIncomplete"];
                        }
                    }
                    settings = wanted;
                }
                const std::string text = settings.empty() ? existing : merge_settings(file.format, existing, settings);
                row["path"] = to_utf8(file.path);
                row["exists"] = exists;
                row["rendered"] = text;
                row.update(write_settings({file.path, text, backups_root(), "config apply", dry_run}));
                if (row["action"] == "written") ++written;
            } catch (const DomainError &error) {
                row["error"] = error.what();
                ++errors;
            }
            files.push_back(row);
        }
        json about = config;
        about.erase("settings");
        return {{"config", about}, {"matches_host", os_ok}, {"device_match", device_ok},
                {"applicable_on_this_host", os_ok && device_ok}, {"dry_run", dry_run}, {"ok", errors == 0},
                {"written", written}, {"errors", errors}, {"files", files}};
    }

    // A curated config by `slug`, or single `settings` for one `target`.
    json apply_config(const json &payload) {
        const bool dry_run = get_bool(payload, "dry_run", true);
        if (!get_string(payload, "slug").empty()) {
            return config_files(payload, config_by_slug(get_string(payload, "slug")), dry_run, false);
        }
        const json settings = payload.value("settings", json());
        if (!settings.is_object() || get_string(payload, "target").empty()) {
            throw DomainError("CONFIG_ARGUMENT_MISSING", "a slug, or an emulator, target and settings, is required");
        }
        return config_files(payload, {{"emulator", get_string(payload, "emulator")},
                                      {"settings", {{"files", json::array({{{"target", get_string(payload, "target")}, {"settings", settings}}})}}}},
                            dry_run, false);
    }

    // What a fresh emulator needs before it opens a game instead of a setup
    // wizard. Settings a person already has are left alone.
    json first_run(const json &payload) {
        const json *emulator = catalog_.emulator(get_string(payload, "emulator"));
        if (!emulator) throw DomainError("EMULATOR_NOT_FOUND", "unknown emulator " + get_string(payload, "emulator"));
        const std::string id = get_string(*emulator, "id");
        for (json config : configs_data_.value("configs", json::array())) {
            const auto tags = string_list(config, "tags");
            if (get_string(config, "emulator") != id || !os_matches(config.value("os", json::object())) ||
                std::find(tags.begin(), tags.end(), "first-run") == tags.end()) continue;
            if (id == "dolphin") {
                // Without an ID in its file, Dolphin writes a new file that
                // holds nothing else.
                std::random_device random;
                std::ostringstream identity;
                for (int i = 0; i < 4; ++i) identity << std::hex << std::setw(8) << std::setfill('0') << random();
                for (auto &file : config["settings"]["files"]) {
                    if (get_string(file, "target") == "dolphin-main") file["settings"]["Analytics"]["ID"] = identity.str();
                }
            }
            json forced = payload;
            forced["force"] = true;
            json out = config_files(forced, config, get_bool(payload, "dry_run", true), true);
            out["applied"] = out["written"] != 0;
            return out;
        }
        return {{"applied", false}, {"files", json::array()}};
    }

    // ---- RetroAchievements: one account, kept in each emulator's own file ----

    const json &emulator_or_throw(const std::string &id) const {
        const json *emulator = catalog_.emulator(id);
        if (!emulator) throw DomainError("EMULATOR_NOT_FOUND", "unknown emulator " + id);
        return *emulator;
    }

    // The catalogue's block, or null for an emulator without known settings.
    static json cheevos_spec(const json &emulator) {
        const json spec = emulator.value("retroachievements", json());
        return spec.is_object() && spec.contains("fields") ? spec : json(nullptr);
    }

    static json cheevos_support_row(const json &emulator, const json &spec, const std::string &platform, const std::string &core) {
        const auto answer = [&](const json &cores, const std::string &reason) {
            return json{{"platform", platform}, {"supported", reason.empty()}, {"cores", cores}, {"core", core}, {"reason", reason}};
        };
        const auto platforms = string_list(emulator, "platforms");
        if (std::find(platforms.begin(), platforms.end(), platform) == platforms.end()) {
            return answer(json::array(), get_string(emulator, "name") + " does not play " + platform + ".");
        }
        if (!spec.contains("cores")) return answer(json::array(), "");
        const auto cores = string_list(spec["cores"], platform);
        if (cores.empty()) return answer(cores, "RetroArch has no RetroAchievements-capable core for " + platform + ".");
        if (core.empty() || std::find(cores.begin(), cores.end(), core) != cores.end()) return answer(cores, "");
        return answer(cores, "RetroArch's " + core + " core is not on RetroAchievements' supported list for " + platform + ".");
    }

    json cheevos_support(const json &payload) const {
        const json &emulator = emulator_or_throw(get_string(payload, "emulator"));
        const json spec = cheevos_spec(emulator);
        json out;
        if (spec.is_null()) {
            const std::string reason = get_string(emulator.value("retroachievements", json::object()), "reason");
            out = {{"platform", get_string(payload, "platform")}, {"supported", false}, {"cores", json::array()},
                   {"core", get_string(payload, "core")}, {"reason", reason.empty() ? kNoCheevos : reason}};
        } else {
            out = cheevos_support_row(emulator, spec, get_string(payload, "platform"), get_string(payload, "core"));
        }
        out["emulator"] = get_string(emulator, "id");
        out["name"] = get_string(emulator, "name");
        return out;
    }

    static constexpr const char *kNoCheevos = "EmuLibrary has no verified RetroAchievements settings for this emulator.";

    static bool truthy(const std::string &value) {
        const std::string text = lower(trim(value));
        return text == "true" || text == "1" || text == "yes" || text == "on";
    }

    json cheevos_status() const {
        json rows = json::array(), unsupported = json::array();
        int signed_in = 0;
        std::vector<json> emulators(catalog_.emulators.begin(), catalog_.emulators.end());
        std::stable_sort(emulators.begin(), emulators.end(), [](const json &left, const json &right) {
            return lower(get_string(left, "name")) < lower(get_string(right, "name"));
        });
        const auto apps = flatpak_apps();
        for (const auto &emulator : emulators) {
            if (!detect_emulator(catalog_, emulator, path_context(), apps).value("installed", false)) continue;
            const json spec = cheevos_spec(emulator);
            const std::string id = get_string(emulator, "id"), name = get_string(emulator, "name", id);
            if (spec.is_null()) {
                const json block = emulator.value("retroachievements", json::object());
                const std::string reason = get_string(block, "reason");
                unsupported.push_back({{"emulator", id}, {"name", name}, {"reason", reason.empty() ? kNoCheevos : reason},
                                       {"source", get_string(block, "source")}, {"verified", block.contains("supported")}});
                continue;
            }
            const json &fields = spec["fields"];
            const SettingsFile file = settings_file(emulator, get_string(spec, "target"));
            std::error_code ec;
            const bool exists = !file.path.empty() && fs::is_regular_file(file.path, ec);
            const std::string text = exists ? read_file(file.path) : std::string();
            const auto value = [&](const char *role) {
                return fields.contains(role) ? read_setting(file.format, text, get_string(spec, "section"), get_string(fields, role))
                                             : std::nullopt;
            };
            const std::string username = value("username").value_or("");
            bool token = !value("token").value_or("").empty();
            if (spec.contains("token_store") && !file.path.empty()) {
                const json &store = spec["token_store"];
                const fs::path path = file.path.parent_path() / get_string(store, "file");
                if (fs::is_regular_file(path, ec)) {
                    const std::string held = read_file(path);
                    token = token || !(store.contains("section")
                        ? read_setting("ini", held, get_string(store, "section"), get_string(store, "key")).value_or("") : trim(held)).empty();
                }
            }
            const auto hardcore = value("hardcore");
            const bool in = truthy(value("enabled").value_or("")) && !username.empty() && token;
            signed_in += in;
            json platforms = json::object();
            for (const auto &platform : string_list(emulator, "platforms")) platforms[platform] = cheevos_support_row(emulator, spec, platform, "");
            const bool writable = get_string(spec, "token_cipher").empty() || !machine_key().empty();
            rows.push_back({{"emulator", id}, {"name", name}, {"supported", true}, {"target", get_string(spec, "target")},
                            {"format", file.format}, {"path", file.path.empty() ? json(nullptr) : json(to_utf8(file.path))},
                            {"exists", exists}, {"signed_in", in}, {"username", username}, {"token_set", token},
                            {"hardcore", hardcore && !hardcore->empty() ? json(truthy(*hardcore)) : json(nullptr)},
                            {"supports_hardcore", fields.contains("hardcore")}, {"source", get_string(spec, "source")},
                            {"error", file.error}, {"writable", writable}, {"write_reason", writable ? "" : kNoMachineKey},
                            {"note", get_string(spec, "note")}, {"platforms", platforms}});
        }
        const size_t count = rows.size();
        return {{"accounts", rows}, {"unsupported", unsupported}, {"count", count}, {"signed_in", signed_in},
                {"host", os_.to_json()}, {"generated_at", now_iso()}};
    }

    static constexpr const char *kNoMachineKey =
        "DuckStation encrypts its login token with this machine's identifier, and that identifier cannot be read here. "
        "Sign in inside DuckStation.";

    static std::string account_field(const json &payload, const char *key, const std::string &name) {
        const std::string text = trim(get_string(payload, key));
        if (text.empty()) throw DomainError("CHEEVOS_FIELD_EMPTY", name + " is required");
        if (text.size() > 200 || std::any_of(text.begin(), text.end(), [](unsigned char ch) { return ch < 32; })) {
            throw DomainError("CHEEVOS_FIELD_INVALID", name + " contains characters an emulator would not read");
        }
        return text;
    }

    // Puts the account into one emulator, or takes it out.
    json cheevos_write_one(const json &emulator, const json &spec, const std::string &username, const std::string &token,
                           const json &hardcore, bool dry_run) const {
        const std::string name = get_string(emulator, "name");
        const SettingsFile file = settings_file(emulator, get_string(spec, "target"));
        if (file.path.empty()) {
            throw DomainError("CHEEVOS_NO_CONFIG", file.error, "Launch the emulator once so it writes its configuration, then sign in again.");
        }
        std::string held = token;
        if (!token.empty() && get_string(spec, "token_cipher") == "duckstation") {
            const std::string machine = machine_key();
            if (machine.empty()) throw DomainError("CHEEVOS_TOKEN_CIPHER", kNoMachineKey);
            held = duckstation_token(token, username, machine);
        }
        const json &fields = spec["fields"];
        const json on = spec.value("enabled", json(true)), off = spec.value("disabled", json(false));
        json settings = {{get_string(fields, "enabled"), token.empty() ? off : on},
                         {get_string(fields, "username"), username}, {get_string(fields, "token"), held}};
        if (fields.contains("hardcore") && hardcore.is_boolean()) settings[get_string(fields, "hardcore")] = hardcore.get<bool>() ? on : off;
        const std::string section = get_string(spec, "section");
        std::error_code ec;
        const auto current = [&](const fs::path &path) { return fs::is_regular_file(path, ec) ? read_file(path) : std::string(); };
        const std::string text = merge_settings(file.format, current(file.path), section.empty() ? settings : json{{section, settings}});
        json writes = json::array({write_settings({file.path, text, backups_root(), "retroachievements", dry_run})});
        if (spec.contains("token_store")) {
            const json &store = spec["token_store"];
            const fs::path path = file.path.parent_path() / get_string(store, "file");
            const std::string part = get_string(store, "section");
            const std::string stored = part.empty() ? token
                : merge_settings("ini", current(path), {{part, {{get_string(store, "key"), token}}}});
            writes.push_back(write_settings({path, stored, backups_root(), "retroachievements", dry_run, true, part.empty()}));
        }
        const bool changed = std::any_of(writes.begin(), writes.end(), [](const json &write) { return write["changed"] == true; });
        settings[get_string(fields, "token")] = "***";
        return {{"emulator", get_string(emulator, "id")}, {"name", name}, {"target", get_string(spec, "target")},
                {"path", to_utf8(file.path)}, {"changed", changed}, {"dry_run", dry_run}, {"settings", settings}, {"writes", writes},
                {"action", !changed ? "unchanged" : dry_run ? "would_write" : "written"}};
    }

    json cheevos_write(const json &payload, bool login) const {
        const bool dry_run = get_bool(payload, "dry_run", true);
        const std::string username = login ? account_field(payload, "username", "username") : std::string();
        const std::string token = login ? account_field(payload, "token", "login token") : std::string();
        const json hardcore = login ? payload.value("hardcore", json()) : json(false);
        const std::string wanted = get_string(payload, "emulator");
        if (!wanted.empty()) {
            const json &emulator = emulator_or_throw(wanted);
            const json spec = cheevos_spec(emulator);
            if (spec.is_null()) {
                throw DomainError("CHEEVOS_UNSUPPORTED", "EmuLibrary has no verified RetroAchievements settings for " + get_string(emulator, "name"));
            }
            return cheevos_write_one(emulator, spec, username, token, hardcore, dry_run);
        }
        json results = json::array();
        std::map<std::string, int> counts;
        const auto apps = flatpak_apps();
        for (const auto &emulator : catalog_.emulators) {
            const json spec = cheevos_spec(emulator);
            if (spec.is_null() || !detect_emulator(catalog_, emulator, path_context(), apps).value("installed", false)) continue;
            try {
                results.push_back(cheevos_write_one(emulator, spec, username, token, hardcore, dry_run));
            } catch (const DomainError &error) {
                results.push_back({{"emulator", get_string(emulator, "id")}, {"name", get_string(emulator, "name")},
                                   {"action", "error"}, {"code", error.code()}, {"error", error.what()}});
            }
            ++counts[get_string(results.back(), "action")];
        }
        return {{"results", results}, {"written", counts["written"]}, {"would_write", counts["would_write"]},
                {"unchanged", counts["unchanged"]}, {"errors", counts["error"]}, {"dry_run", dry_run}, {"at", now_iso()}};
    }

    // The app id a catalogue row's {flatpak_*} variables refer to.
    static std::string row_app_id(const json &row, const json &emulator) {
        for (const auto &variant : string_list(row, "variants")) {
            if (starts_with(variant, "flatpak:")) return variant.substr(8);
        }
        for (const auto &method : emulator.value("install_methods", json::array())) {
            if (lower(get_string(method, "type")) == "flatpak") return get_string(method, "app_id");
        }
        return {};
    }

    // The folder RetroArch's own retroarch.cfg names for `key`, which outranks
    // the catalogue's default. Empty when no config names one.
    std::optional<fs::path> retroarch_dir(const std::string &key) const {
        const json *emulator = catalog_.emulator("retroarch");
        if (!emulator) return std::nullopt;
        const PathContext ctx = path_context();
        std::vector<fs::path> configs;
        const auto add = [&](const std::optional<fs::path> &path) { if (path) configs.push_back(*path); };
        const std::string app_id = row_app_id(json::object(), *emulator);
        const auto apps = flatpak_apps();
        const bool flatpak = apps.count(app_id) > 0;
        for (const auto &target : emulator->value("config_targets", json::array())) {
            const json paths = target.value("paths", json::object());
            if (os_.family != "linux") add(paths.contains(os_.family) ? ctx.expand(get_string(paths, os_.family)) : std::nullopt);
            for (const char *kind : {flatpak ? "linux-flatpak" : "linux-native", flatpak ? "linux-native" : "linux-flatpak"}) {
                if (os_.family == "linux" && paths.contains(kind)) add(ctx.expand(get_string(paths, kind), app_id));
            }
        }
        configs.push_back(config_.home / ".retroarch" / "retroarch.cfg");
        // A portable build keeps it beside the executable.
        for (const auto &binary : string_list(*emulator, "binaries_" + os_.family)) {
            if (const auto path = ctx.expand(binary)) configs.push_back(path->parent_path() / "retroarch.cfg");
        }
        for (const auto &config : configs) {
            std::error_code ec;
            if (!fs::is_regular_file(config, ec)) continue;
            std::istringstream stream(read_file(config));
            std::string line, value;
            while (std::getline(stream, line)) {
                const size_t equals = line.find('=');
                if (equals == std::string::npos || trim(line.substr(0, equals)) != key) continue;
                value = trim(line.substr(equals + 1));
                if (value.size() >= 2 && value.front() == value.back() && (value.front() == '"' || value.front() == '\'')) {
                    value = value.substr(1, value.size() - 2);
                }
            }
            if (value.empty() || lower(value) == "default") continue;
            // ":" is RetroArch's "beside this file".
            if (value.front() == ':') value = value.substr(std::min(value.size(), value.find_first_not_of("\\/", 1)));
            fs::path folder = value.empty() ? fs::path() : value.front() == '~' ? expand_user(value, config_.home) : from_utf8(value);
            if (!folder.is_absolute()) folder = config.parent_path() / folder;
            folder = folder.lexically_normal();
            return folder.has_filename() ? folder : folder.parent_path();
        }
        return std::nullopt;
    }

    // Where `emulator` keeps this platform's save states: the first folder
    // that exists, else the first the catalogue names.
    std::string states_root(const json &emulator) const {
        if (get_string(emulator, "id") == "retroarch") {
            if (const auto folder = retroarch_dir("savestate_directory")) return to_utf8(*folder);
        }
        std::string first;
        for (const auto &location : emulator.value("locations", json::array())) {
            if (get_string(location, "kind") != "state" || android_row_state(location, os_) != "applies" ||
                linux_row_on_mac(location, emulator["locations"], os_)) continue;
            const auto path = path_context().expand(get_string(location, "path"), row_app_id(location, emulator));
            if (!path) continue;
            std::error_code ec;
            if (fs::is_directory(*path, ec)) return to_utf8(*path);
            if (first.empty()) first = to_utf8(*path);
        }
        return first;
    }

    json bios_fields(const std::string &platform, const std::string &emulator) {
        const json result = bios_scan(platform, emulator);
        json required = json::array(), missing = json::array(), statuses = json::array();
        for (const auto &group : result["groups"]) {
            if (group["required"] == true) for (const auto &name : group["missing"]) missing.push_back(name);
            for (const auto &entry : group["files"]) {
                const std::string state = get_string(entry, "status");
                const bool present = state == "valid" || state == "present_unverified";
                if (entry["required"] == true) required.push_back(entry["name"]);
                json row = {{"name", entry["name"]}, {"status", present ? "present" : state},
                            {"path", entry["path"]}, {"hash_status", state}};
                // A front end shows many files as one, and has to know which.
                if (get_string(entry, "match") == "set") {
                    row["pattern"] = entry["pattern"];
                    row["min_files"] = entry["min_files"];
                }
                statuses.push_back(row);
            }
        }
        return json{{"bios_required", required}, {"bios_missing", missing}, {"bios_status", statuses}};
    }

    json bios_scan(const std::string &platform_value, const std::string &emulator_value) {
        const json &platform = *catalog_.platform(platform_value);
        const std::string id = get_string(platform, "id");
        const json *emulator = nullptr;
        if (!emulator_value.empty()) {
            emulator = catalog_.emulator(emulator_value);
            if (!emulator) throw DomainError("EMULATOR_NOT_FOUND", "unknown emulator " + emulator_value);
            const auto platforms = string_list(*emulator, "platforms");
            if (std::find(platforms.begin(), platforms.end(), id) == platforms.end()) {
                throw DomainError("EMULATOR_PLATFORM_MISMATCH", get_string(*emulator, "name", emulator_value) +
                                  " does not emulate " + get_string(platform, "name", id));
            }
        }
        const std::string emulator_id = emulator ? get_string(*emulator, "id") : std::string();
        std::vector<json> groups;
        for (const auto &wanted : string_list(platform, "bios_group_ids")) {
            for (const auto &group : bios_data_.value("groups", json::array())) {
                if (get_string(group, "id") == wanted) groups.push_back(group);
            }
        }
        json result = {{"platform", id}, {"platform_known", true}, {"platform_name", get_string(platform, "name", id)},
                       {"emulator", emulator ? json(emulator_id) : json(nullptr)},
                       {"emulator_name", emulator ? json(get_string(*emulator, "name", emulator_id)) : json(nullptr)}};
        result.update(bios_.scan(groups, bios_dirs(platform, emulator), emulator_id));
        return result;
    }

    std::vector<BiosDir> bios_dirs(const json &platform, const json *emulator) const {
        std::vector<BiosDir> dirs;
        const auto add = [&](const fs::path &path, const std::string &source, const std::string &id,
                             const std::string &variant, const std::string &subdir) {
            for (auto &known : dirs) {
                if (canonical_path(known.path) != canonical_path(path)) continue;
                if (!id.empty() && known.source.find(id) == std::string::npos) known.source += ", " + id;
                return;
            }
            dirs.push_back({path, source, id, variant, subdir});
        };
        const PathContext ctx = path_context();
        const std::string id = get_string(platform, "id");
        // An emulator's own folders come first: Ryujinx reads its keys from
        // {config_home}/Ryujinx/system, not from the shared BIOS folder.
        const json emulators = emulator ? json::array({*emulator}) : platform_emulators(id);
        for (const auto &item : emulators) {
            const std::string emulator_id = get_string(item, "id");
            if (emulator_id == "retroarch") {
                if (const auto folder = retroarch_dir("system_directory")) add(*folder, "emulator config", emulator_id, "", "");
            }
            for (const auto &row : item.value("bios_dirs", json::array())) {
                const auto platforms = string_list(row, "platforms");
                if (!platforms.empty() && std::find(platforms.begin(), platforms.end(), id) == platforms.end()) continue;
                if (android_row_state(row, os_) != "applies" || linux_row_on_mac(row, item["bios_dirs"], os_)) continue;
                const auto path = ctx.expand(get_string(row, "path"), row_app_id(row, item));
                const auto variants = string_list(row, "variants");
                if (path) add(*path, emulator_id + ":" + get_string(row, "confidence", "community"), emulator_id,
                              variants.empty() ? "" : variants.front(), get_string(row, "subdir"));
            }
            if (const auto installed = firmware_dir(item, id)) {
                add(installed->first, emulator_id + ":firmware", emulator_id, "", "");
            }
        }
        if (!emudeck_.bios.empty()) {
            const std::string folder = get_string(platform, "emudeck_dir");
            add(emudeck_.bios, "emudeck", "", "emudeck", "");
            if (!folder.empty()) add(emudeck_.bios / folder, "emudeck", "", "emudeck", folder);
        }
        const std::string folder = platform_folder(platform, layout_.naming), preset = "layout:" + layout_.preset;
        add(layout_.bios_root, "layout", "", preset, "");
        if (!folder.empty()) add(layout_.bios_root / folder, "layout", "", preset, folder);
        return dirs;
    }

    // Where an emulator keeps firmware that is many files, and the name each of
    // them has there: "folder" is <id>.nca/00, "flat" the file as it came.
    std::optional<std::pair<fs::path, std::string>> firmware_dir(const json &emulator, const std::string &platform) const {
        std::optional<std::pair<fs::path, std::string>> out;
        for (const auto &row : emulator.value("firmware_dirs", json::array())) {
            const auto platforms = string_list(row, "platforms");
            if (std::find(platforms.begin(), platforms.end(), platform) == platforms.end()) continue;
            if (os_.family == "android" || linux_row_on_mac(row, emulator["firmware_dirs"], os_)) continue;
            const auto path = path_context().expand(get_string(row, "path"), row_app_id(row, emulator));
            if (!path) continue;
            // The build that has been started here, else the first.
            std::error_code ec;
            const std::string home = get_string(row, "home");
            const auto base = path_context().expand(home, row_app_id(row, emulator));
            const bool used = base && fs::is_directory(*base, ec);
            if (!out || used) out = {*path, get_string(row, "layout", "flat")};
            if (used) break;
        }
        return out;
    }

    // Installs a set of firmware files, each written whole before it has its
    // name. One that is there already stays: two versions must not mix.
    void install_firmware(const json &emulator, const std::string &platform, const json &file, bool dry_run, json &out) const {
        const auto target = firmware_dir(emulator, platform);
        const fs::path from = from_utf8(get_string(file, "path"));
        std::error_code ec;
        if (!target || !fs::is_directory(from, ec) || canonical_path(from) == canonical_path(target->first)) return;
        const std::string pattern = lower(get_string(file, "pattern"));
        size_t copied = 0;
        const auto failed = [&](const std::string &reason) { out["failed"].push_back({{"name", file["name"]}, {"reason", reason}}); };
        for (fs::directory_iterator it(from, ec), end; !ec && it != end; it.increment(ec)) {
            const std::string name = to_utf8(it->path().filename());
            std::error_code bad;
            if (!it->is_regular_file(bad) || !wildcard(pattern.c_str(), lower(name).c_str())) continue;
            const fs::path wanted = target->second == "folder"
                ? target->first / from_utf8(name.substr(0, name.find('.')) + name.substr(name.rfind('.'))) / "00"
                : target->first / it->path().filename();
            if (fs::exists(wanted, bad)) continue;
            ++copied;
            if (dry_run) continue;
            fs::create_directories(wanted.parent_path(), bad);
            const fs::path part = target->first.parent_path() / from_utf8("." + name + ".part");
            if (!bad) fs::copy_file(it->path(), part, fs::copy_options::overwrite_existing, bad);
            if (!bad) fs::rename(part, wanted, bad);
            if (bad) {
                const std::string reason = bad.message();
                fs::remove(part, bad);
                return failed(reason);
            }
        }
        if (ec) return failed(ec.message());
        if (copied) out["copied"].push_back({{"name", file["name"]}, {"from", to_utf8(from)}, {"to", to_utf8(target->first)}, {"files", copied}});
    }

    // Copies BIOS files found elsewhere into the folder the emulator reads.
    json repair_bios(const json &payload) {
        const std::string platform = get_string(payload, "platform");
        if (!catalog_.platform(platform)) throw DomainError("PLATFORM_NOT_FOUND", "unknown platform " + platform);
        const bool dry_run = get_bool(payload, "dry_run", true);
        const std::string wanted = get_string(payload, "emulator", "retroarch");
        const json scan = bios_scan(platform, wanted);
        const std::string id = get_string(scan, "emulator");
        const json &emulator = *catalog_.emulator(id);
        std::error_code ec;
        std::optional<fs::path> target;
        std::vector<fs::path> targets;
        if (id == "retroarch") target = retroarch_dir("system_directory");
        if (!target) {
            // The installed build's folder, one that exists if there is one.
            std::set<std::string> variants;
            const json status = detect_emulator(catalog_, emulator, path_context(), flatpak_apps());
            for (const auto &install : status.value("installs", json::array())) {
                const std::string kind = get_string(install, "kind");
                variants.insert(kind == "flatpak" || kind == "android" ? get_string(install, "variant") : "native");
            }
            std::vector<fs::path> own_folders;  // Android: every folder an installed build may read
            int best = 4;
            for (const auto &row : emulator.value("bios_dirs", json::array())) {
                if (android_row_state(row, os_) != "applies" || linux_row_on_mac(row, emulator["bios_dirs"], os_)) continue;
                const auto path = path_context().expand(get_string(row, "path"), row_app_id(row, emulator));
                if (!path) continue;
                const auto own = string_list(row, "variants");
                const bool fits = std::any_of(own.begin(), own.end(), [&](const std::string &item) { return variants.count(item) > 0; });
                // An Android emulator reads only its own folders; a desktop
                // path resolves inside the front end's private storage.
                if (os_.family == "android") {
                    if (fits) own_folders.push_back(*path);
                    continue;
                }
                const int score = (fits ? 0 : 2) + (fs::is_directory(*path, ec) ? 0 : 1);
                if (score < best) best = score, target = path;
            }
            // The last row is the newest Android's folder, used until one exists.
            for (const auto &folder : own_folders) if (fs::is_directory(folder, ec)) targets.push_back(folder);
            if (targets.empty() && !own_folders.empty()) targets.push_back(own_folders.back());
            if (!targets.empty()) target = targets.back();
        }
        if (targets.empty() && target) targets.push_back(*target);
        json out = {{"platform", get_string(scan, "platform")}, {"emulator", id}, {"dry_run", dry_run},
                    {"target", target ? to_utf8(*target) : ""}, {"copied", json::array()}, {"failed", json::array()},
                    {"installers", json::array()}};
        if (os_.family == "android") out["setup"] = android_setup(emulator, platform);
        if (!target && (os_.family == "android" || !emulator.contains("firmware_dirs"))) {
            if (os_.family == "android") out["manual"] = true;
            return out;
        }
        for (const auto &group : scan["groups"]) {
            for (const auto &file : group["files"]) {
                const std::string status = get_string(file, "status");
                // Never a bad dump, nor an archive under a BIOS file's name.
                if (status != "valid" && status != "present_unverified") continue;
                if (get_string(file, "match") == "set") {
                    install_firmware(emulator, get_string(scan, "platform"), file, dry_run, out);
                    continue;
                }
                const fs::path found = from_utf8(get_string(file, "path"));
                if (!fs::is_regular_file(found, ec)) continue;
                // The emulator unpacks this one itself and never reads a copy.
                if (get_bool(file, "installer")) {
                    out["installers"].push_back({{"name", file["name"]}, {"path", to_utf8(found)}});
                    continue;
                }
                for (fs::path folder : targets) {
                    // A libretro core looks in its own folder under system/: the
                    // file's RetroArch folder when it names one (LRPS2 reads
                    // pcsx2/bios/, where standalone PCSX2 reads its own root),
                    // else the first folder every emulator expects.
                    const json &subdirs = file["expected_subdirs"];
                    const std::string core_dir = get_string(file, "retroarch_subdir");
                    if (id == "retroarch" && !core_dir.empty()) folder /= from_utf8(core_dir);
                    else if (id == "retroarch" && !subdirs.empty()) folder /= from_utf8(subdirs.front().get<std::string>());
                    const fs::path destination = folder / from_utf8(get_string(file, "name")).filename();
                    if (fs::exists(destination, ec)) continue;
                    if (!dry_run) {
                        fs::create_directories(folder, ec);
                        if (!ec) fs::copy_file(found, destination, ec);
                        if (ec) {
                            out["failed"].push_back({{"name", file["name"]}, {"reason", ec.message()}});
                            continue;
                        }
                    }
                    out["copied"].push_back({{"name", file["name"]}, {"from", to_utf8(found)}, {"to", to_utf8(destination)}});
                }
            }
        }
        out["status"] = bios_scan(platform, id);
        return out;
    }

    // The libretro cores on this machine, and those the platform prefers.
    json cores(const std::string &platform_value, const std::string &emulator_value) const {
        const json *platform = catalog_.platform(platform_value);
        if (!platform) throw DomainError("PLATFORM_NOT_FOUND", "unknown platform " + platform_value);
        const json *emulator = catalog_.emulator(emulator_value);
        if (!emulator) throw DomainError("EMULATOR_NOT_FOUND", "unknown emulator " + emulator_value);
        const std::string id = get_string(*platform, "id"), emulator_id = get_string(*emulator, "id");
        const json spec = launch_spec(emulator_id);
        const json core = spec.is_object() ? spec.value("core", json::object()) : json::object();
        if (core.value("required", false) && os_.family == "android") {
            const json status = detect_for(id, *emulator, flatpak_apps());
            for (const auto &install : status["installs"]) {
                const std::string package = get_string(install, "app_id");
                const auto told = android_cores(package);
                if (!told || !told->store) continue;
                json installed = json::array(), missing = json::array(), chosen = nullptr;
                for (const auto &name : told->cores) installed.push_back({{"name", name}, {"path", ""}, {"size_bytes", nullptr}});
                const auto preferred = android_platform_cores(spec, package, id);
                for (const auto &name : preferred) {
                    if (std::find(told->cores.begin(), told->cores.end(), name) == told->cores.end()) missing.push_back(name);
                    else if (chosen.is_null()) chosen = name;
                }
                return {{"platform", id}, {"emulator", emulator_id}, {"supported", true}, {"core_required", true},
                        {"core_dirs", json::array()}, {"installed", installed}, {"preferred", preferred}, {"missing", missing},
                        {"platform_core", chosen}, {"can_install", false}, {"package", package},
                        {"install_note", "In RetroArch, open Online Updater, then Core Downloader, to add a core."}};
            }
        }
        if (!core.value("required", false) || os_.family == "android") {
            return {{"platform", id}, {"emulator", emulator_id}, {"supported", false}, {"reason", "NO_CORE_CONTRACT"},
                    {"installed", json::array()}, {"preferred", json::array()}, {"missing", json::array()}};
        }
        const std::string suffix = os_.family == "windows" ? "_libretro.dll" : os_.family == "macos" ? "_libretro.dylib" : "_libretro.so";
        std::string app_id;
        const json status = detect_emulator(catalog_, *emulator, path_context(), flatpak_apps());
        for (const auto &install : status["installs"]) if (app_id.empty()) app_id = get_string(install, "app_id");
        json dirs = json::array();
        std::map<std::string, fs::path> found;  // the first folder that has a core wins
        for (const auto &pattern : string_list(core, "dirs")) {
            const auto folder = path_context().expand(pattern, app_id);
            if (!folder) continue;
            dirs.push_back(to_utf8(*folder));
            std::error_code ec;
            for (fs::directory_iterator it(*folder, ec), end; !ec && it != end; it.increment(ec)) {
                const std::string name = to_utf8(it->path().filename());
                if (ends_with(name, suffix)) found.emplace(name.substr(0, name.size() - suffix.size()), it->path());
            }
        }
        json installed = json::array(), missing = json::array(), chosen = nullptr;
        for (const auto &[name, path] : found) {
            std::error_code ec;
            const auto size = fs::file_size(path, ec);
            installed.push_back({{"name", name}, {"path", to_utf8(path)}, {"size_bytes", ec ? json(nullptr) : json(size)}});
        }
        const auto preferred = string_list(core.value("platform_cores", json::object()), id);
        for (const auto &name : preferred) {
            if (!found.count(name)) missing.push_back(name);
            else if (chosen.is_null()) chosen = name;
        }
        const bool can_install = os_.family == "linux" || os_.family == "windows" || os_.family == "macos";
        return {{"platform", id}, {"emulator", emulator_id}, {"supported", true}, {"core_required", true},
                {"core_dirs", dirs}, {"installed", installed}, {"preferred", preferred}, {"missing", missing},
                {"platform_core", chosen}, {"can_install", can_install},
                {"install_note", can_install ? "Install downloads a core from the Libretro buildbot."
                                             : "Core installation is not implemented for this OS; use RetroArch's online updater."}};
    }

    // Whether the launcher can run this platform: RetroArch is one app, and
    // without a core for the platform it only looks ready. Another installed
    // emulator still counts as a way to play.
    json core_fields(const std::string &platform, const std::string &emulator, const json &detected) const {
        json out = {{"core", ""}, {"core_ready", true}, {"core_missing", json::array()}, {"core_required", false}};
        if (emulator != "retroarch") return out;
        const json info = cores(platform, emulator);
        if (info["supported"] != true) return out;
        out["core_required"] = true;
        if (info["platform_core"].is_string()) {
            out["core"] = info["platform_core"];
            return out;
        }
        out["core_missing"] = info["missing"];
        out["core_ready"] = std::any_of(detected.begin(), detected.end(), [](const json &row) {
            return get_string(row, "id") != "retroarch" && row.value("installed", false);
        });
        return out;
    }

    // Folders an emulator's own settings name for its saves.
    std::vector<SaveLocation> configured_saves(const json &emulator, const std::string &platform, const std::string &chosen) const {
        const std::string id = get_string(emulator, "id");
        const auto location = [](const fs::path &path, json row) {
            row["confidence"] = "documented";
            row["note"] = "Folder taken from the emulator's own settings.";
            return SaveLocation{std::move(row), path, {}, {}, true};
        };
        if (id == "retroarch") {
            const auto folder = chosen.empty() ? retroarch_dir("savefile_directory") : std::optional<fs::path>(from_utf8(chosen).lexically_normal());
            if (!folder) return {};
            const std::string suffix = sha256_text(to_utf8(*folder)).substr(0, 8);
            std::vector<SaveLocation> out;
            // Flycast names its cards by product code. Only a row of the
            // Dreamcast's own says whose they are: this folder serves every system.
            for (const auto &row : emulator.value("locations", json::array())) {
                const auto platforms = string_list(row, "platforms");
                if (get_string(row, "format") != "vmu" || std::find(platforms.begin(), platforms.end(), platform) == platforms.end()) continue;
                out.push_back(location(*folder, {{"id", "configured-vmu-" + suffix}, {"kind", "memory_card"}, {"format", "vmu"},
                                                 {"scope", "card"}, {"depth", 3}, {"platforms", platforms}, {"globs", row["globs"]}}));
                break;
            }
            out.push_back(location(*folder, {{"id", "configured-save-" + suffix}, {"kind", "save"}, {"format", "auto"}, {"depth", 3},
                                             {"globs", {"*.srm", "*.sav", "*.eep", "*.sra", "*.fla", "*.dsv", "*.rtc"}}}));
            return out;
        }
        if (id != "pcsx2") return {};
        // PCSX2 opens only the folder its settings name, and EmuDeck's is not
        // the one it documents.
        const fs::path file = settings_file(emulator, "pcsx2-ini").path;
        const auto value = read_setting("ini", read_file(file), "Folders", "MemoryCards");
        if (!value || value->empty()) return {};
        fs::path folder = value->front() == '~' ? expand_user(*value, config_.home) : from_utf8(*value);
        if (!folder.is_absolute()) folder = file.parent_path().parent_path() / folder;
        return {location(folder.lexically_normal(), {{"id", "pcsx2-memcards-configured"}, {"kind", "memory_card"},
                                                     {"format", "ps2-memcard"}, {"scope", "card"}, {"depth", 1},
                                                     {"globs", {"*.ps2", "*.mcd"}}})};
    }

    json saves_scan(const std::string &platform, const std::string &emulator, bool checksum, bool include_locations,
                    const std::string &folder = "") const {
        json by_emulator = json::array(), saves = json::array();
        const PathContext ctx = path_context();
        int total = 0, existing = 0, writable = 0, private_locations = 0;
        const auto by_key = [](json &rows) {
            std::stable_sort(rows.begin(), rows.end(), [](const json &a, const json &b) {
                return std::make_pair(lower(get_string(a, "rom_key")), get_string(a, "path")) <
                       std::make_pair(lower(get_string(b, "rom_key")), get_string(b, "path"));
            });
        };
        for (const auto &candidate : platform_emulators(platform)) {
            const std::string emulator_id = get_string(candidate, "id");
            if (!emulator.empty() && emulator_id != emulator) continue;
            std::vector<SaveLocation> locations = configured_saves(candidate, platform, folder);
            for (const auto &row : candidate.value("locations", json::array())) {
                if (!folder.empty()) break;  // only the folder that was asked for
                if (!save_kind(get_string(row, "kind", "save"))) continue;
                const auto platforms = string_list(row, "platforms");
                if (!platforms.empty() && std::find(platforms.begin(), platforms.end(), platform) == platforms.end()) continue;
                const std::string android = android_row_state(row, os_);
                if (android == "other_version" || linux_row_on_mac(row, candidate["locations"], os_)) continue;
                SaveLocation location{row, std::nullopt, {}, {}, false};
                const std::string app_id = row_app_id(row, candidate);
                if (get_string(row, "mode") == "rom_adjacent") {
                    location.reason = "this emulator keeps saves beside the game";
                } else if (!(location.path = ctx.expand(get_string(row, "path"), app_id))) {
                    location.reason = "unresolved path variables";
                } else if (android == "app_private") {
                    location.reason = "ANDROID_APP_PRIVATE: Android 11 and later keep another app's Android/data folder "
                                      "private, even with All files access";
                    ++private_locations;
                }
                if (const auto index = ctx.expand(get_string(row, "game_ids"), app_id)) location.title_index = *index;
                locations.push_back(std::move(location));
            }
            json found = json::array(), statuses = json::array();
            std::set<std::string> seen;
            for (const auto &location : locations) {
                SaveScan scan = scan_save_location(candidate, platform, location, checksum);
                ++total;
                existing += scan.status["exists"] == true;
                writable += scan.status["writable"] == true;
                for (auto &item : scan.artifacts) {
                    if (seen.insert(get_string(item, "path")).second) found.push_back(std::move(item));
                }
                statuses.push_back(std::move(scan.status));
            }
            std::map<std::string, std::string> by_hash;
            for (auto &item : found) {
                if (!item["sha256"].is_string()) continue;
                const auto [first, fresh] = by_hash.emplace(get_string(item, "sha256"), get_string(item, "id"));
                if (!fresh) item["duplicate_of"] = first->second;
            }
            by_key(found);
            for (const auto &item : found) saves.push_back(item);
            json group = {{"emulator", emulator_id}, {"emulator_name", get_string(candidate, "name")},
                          {"count", found.size()}, {"saves", std::move(found)}};
            if (include_locations) group["locations"] = std::move(statuses);
            by_emulator.push_back(std::move(group));
        }
        by_key(saves);
        return json{{"platform", platform}, {"platform_name", get_string(*catalog_.platform(platform), "name")},
                    {"count", saves.size()}, {"saves", saves}, {"by_emulator", by_emulator},
                    {"kinds", json::array({"memory_card", "save"})}, {"checksum", checksum},
                    {"location_summary", {{"total", total}, {"existing", existing}, {"writable", writable},
                                          {"android_private", private_locations}}},
                    {"generated_at", now_iso()}};
    }
};

}  // namespace


// ------------------------------------------------------------------- C ABI --
struct EmuLibraryHandle {
    std::mutex mutex;
    std::unique_ptr<Library> library;
};

// Jobs have their own lock, so a long call never stops a progress bar.
static json dispatch(EmuLibraryHandle &handle, const std::string &method, const json &payload) {
    Library &library = *handle.library;
    const auto job = [&] { return get_string(payload, "id"); };
    if (method == "jobs") return library.jobs().list(payload);
    if (method == "job") return library.jobs().get(job());
    if (method == "job.cancel") return library.jobs().cancel(job());
    if (method == "cheevos.connect" || method == "cheevos.verify") {
        return Library::cheevos_sign_in(payload, method == "cheevos.connect");
    }
    if (method == "core.install") {
        CoreInstall request;
        {
            std::lock_guard<std::mutex> lock(handle.mutex);
            request = library.core_request(payload);
        }
        return install_core(request, get_bool(payload, "dry_run", true));
    }
    if (method == "install" || method == "update" || method == "uninstall") {
        InstallHost host;
        {
            std::lock_guard<std::mutex> lock(handle.mutex);
            host = library.install_host(get_string(payload, "emulator"));
        }
        // Changing the machine has to be asked for.
        if (method == "install") return library.jobs().create(plan_install(host, payload), get_bool(payload, "dry_run", true));
        if (method == "update") return library.jobs().create(plan_update(host, payload), get_bool(payload, "dry_run", true));
        const json removed = uninstall(host, payload);
        std::lock_guard<std::mutex> lock(handle.mutex);
        library.forget_installs();
        return removed;
    }
    std::lock_guard<std::mutex> lock(handle.mutex);
    return library.call(method, payload);
}

extern "C" {

EMULIB_EXPORT int emulibrary_abi_version(void) { return kAbiVersion; }

EMULIB_EXPORT const char *emulibrary_version(void) { return EMULIBRARY_VERSION; }

EMULIB_EXPORT EmuLibraryHandle *emulibrary_create(const char *config_json) {
    try {
        json config = config_json ? json::parse(config_json) : json::object();
        auto handle = std::make_unique<EmuLibraryHandle>();
        handle->library = std::make_unique<Library>(config_from_json(config));
        g_last_error.clear();
        return handle.release();
    } catch (const std::exception &error) {
        g_last_error = error.what();
        return nullptr;
    }
}

EMULIB_EXPORT void emulibrary_destroy(EmuLibraryHandle *handle) {
    delete handle;
}

EMULIB_EXPORT char *emulibrary_call(EmuLibraryHandle *handle, const char *method, const char *payload_json) {
    auto result_json = json{{"ok", false}, {"error", {{"code", "INTERNAL_ERROR"}, {"message", "invalid handle"}}}};
    if (handle && handle->library && method) {
        try {
            const json payload = payload_json && *payload_json ? json::parse(payload_json) : json::object();
            const json data = dispatch(*handle, method, payload);
            result_json = json{{"ok", true}, {"data", data}};
            g_last_error.clear();
        } catch (const DomainError &error) {
            g_last_error = error.what();
            result_json = json{{"ok", false}, {"error", {{"code", error.code()}, {"message", error.what()}}}};
            if (!error.remediation().empty()) result_json["error"]["remediation"] = error.remediation();
        } catch (const std::exception &error) {
            g_last_error = error.what();
            result_json = json{{"ok", false}, {"error", {{"code", "INTERNAL_ERROR"}, {"message", error.what()}}}};
        }
    }
    const std::string text = dump_json(result_json);
    auto *buffer = static_cast<char *>(std::malloc(text.size() + 1));
    if (!buffer) return nullptr;
    std::memcpy(buffer, text.c_str(), text.size() + 1);
    return buffer;
}

EMULIB_EXPORT void emulibrary_free_string(char *value) { std::free(value); }

EMULIB_EXPORT const char *emulibrary_last_error(void) { return g_last_error.c_str(); }

}  // extern "C"
