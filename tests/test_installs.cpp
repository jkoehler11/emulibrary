// Installs, updates, removals and their jobs, against stand-in host programs:
// this test binary, copied under the names `flatpak`, `winget`, `curl`, `wget`, `pkexec` and `apt-get`.

#include "emulibrary/emulibrary.h"
#include "nlohmann/json.hpp"

#include <cassert>
#include <chrono>
#include <cstdlib>
#include <filesystem>
#include <fstream>
#include <iostream>
#include <sstream>
#include <string>
#include <thread>
#include <vector>
#if defined(__linux__)
#  include <unistd.h>
#endif

namespace fs = std::filesystem;
using nlohmann::json;

namespace {

#if defined(_WIN32)
const char kSeparator = ';';
const std::string kExe = ".exe";
void set_env(const char *name, const std::string &value) { _putenv_s(name, value.c_str()); }
#else
const char kSeparator = ':';
const std::string kExe;
void set_env(const char *name, const std::string &value) {
    if (value.empty()) unsetenv(name); else setenv(name, value.c_str(), 1);
}
#endif

std::string env_of(const char *name) {
    const char *value = std::getenv(name);
    return value ? value : "";
}

std::string slurp(const fs::path &path) {
    std::ifstream file(path, std::ios::binary);
    std::ostringstream out;
    out << file.rdbuf();
    return out.str();
}

void write(const fs::path &path, const std::string &text) {
    fs::create_directories(path.parent_path());
    std::ofstream(path, std::ios::binary) << text;
}

json reply(EmuLibraryHandle *h, const std::string &method, const json &payload) {
    char *raw = emulibrary_call(h, method.c_str(), payload.dump().c_str());
    const json out = json::parse(raw);
    emulibrary_free_string(raw);
    return out;
}

json data(EmuLibraryHandle *h, const std::string &method, const json &payload = json::object()) {
    const json out = reply(h, method, payload);
    if (!out.value("ok", false)) {
        std::cerr << method << " failed: " << out << "\n";
        std::abort();
    }
    return out["data"];
}

std::string refusal(EmuLibraryHandle *h, const std::string &method, const json &payload) {
    const json out = reply(h, method, payload);
    if (out.value("ok", true)) {
        std::cerr << method << " should have been refused: " << out << "\n";
        std::abort();
    }
    return out["error"]["code"];
}

json finished(EmuLibraryHandle *h, const json &job) {
    for (int i = 0; i < 1200; ++i) {
        const json now = data(h, "job", {{"id", job["id"]}});
        const std::string state = now["state"];
        if (state != "queued" && state != "running" && state != "cancelling") return now;
        std::this_thread::sleep_for(std::chrono::milliseconds(25));
    }
    std::cerr << "the job never ended: " << data(h, "job", {{"id", job["id"]}}) << "\n";
    std::abort();
}

void expect(const json &actual, const json &wanted, const json &whole, int line) {
    if (actual == wanted) return;
    std::cerr << "test_installs.cpp:" << line << ": got " << actual << ", wanted " << wanted << "\nin " << whole.dump(1) << "\n";
    std::abort();
}
#define EXPECT(actual, wanted, whole) expect((actual), (wanted), (whole), __LINE__)

}  // namespace

// What the stand-ins do. State lives in FAKE_STATE: a file per installed
// package, and `log` with every command line. -1: not a stand-in.
int fake_program(int argc, char **argv) {
    const std::string name = fs::path(argv[0]).stem().string();
    if (name != "flatpak" && name != "winget" && name != "curl" && name != "wget" && name != "pkexec" && name != "apt-get" &&
        name != "apt-cache") return -1;
    const std::vector<std::string> args(argv + 1, argv + argc);
    const fs::path state = env_of("FAKE_STATE");
    // The host's programs die on an AppImage's libraries.
    if (env_of("LD_LIBRARY_PATH").find("/.mount_") != std::string::npos) return 127;
    std::string line = name;
    for (const auto &arg : args) line += " " + arg;
    std::ofstream(state / "log", std::ios::app) << line << "\n";
    const auto after = [&](const std::string &flag) {
        for (size_t i = 0; i + 1 < args.size(); ++i) if (args[i] == flag) return args[i + 1];
        return std::string();
    };
    const auto mode = env_of("FAKE_MODE");
    if (name == "pkexec" || name == "apt-get") {  // flatpak, or a library
        if (mode == "declined") return 126;
        if (mode == "refused") return 127;
        if (mode == "fail") return 100;
        if (args.back() == "flatpak") fs::copy_file(argv[0], fs::path(argv[0]).parent_path() / "flatpak", fs::copy_options::overwrite_existing);
        else write(fs::path(env_of("EMULIBRARY_LIBRARY_DIRS")) / "libfuse.so.2", "");
        return 0;
    }
    if (name == "apt-cache") return 0;
    if (name == "wget") {
        std::cout << "  HTTP/1.1 302 Found\n  HTTP/1.1 " << (mode == "offline" ? 503 : 200) << " OK\n";
        for (const auto &arg : args) {
            if (arg.rfind("--post-file=", 0) != 0) continue;
            const fs::path form = arg.substr(12);
            if ((fs::status(form).permissions() & (fs::perms::group_all | fs::perms::others_all)) != fs::perms::none) return 1;
            write(state / "form", slurp(form));
            std::ofstream(state / "form-path") << form.string();
        }
        write(after("-O"), slurp(state / fs::path(args.back()).filename()));
        return 0;
    }
    if (name == "curl") {
        if (mode == "offline") {
            std::cout << "curl: (6) Could not resolve host\n";
            return 6;
        }
        std::ostringstream input;
        if (after("--config") == "-") input << std::cin.rdbuf();
        std::ofstream(state / "config", std::ios::app) << input.str();
        const std::string body = slurp(state / fs::path(args.back().substr(0, args.back().find('?'))).filename());
        if (after("--output").empty()) {  // a form: the answer goes to stdout
            std::cout << body << "\nstatus:200";
            return 0;
        }
        if (!after("--dump-header").empty()) write(after("--dump-header"), "HTTP/2 302\r\ncontent-length: 5\r\n\r\nHTTP/2 200\r\nContent-Length: " + std::to_string(body.size()) + "\r\n\r\n");
        write(after("--output"), body);
        if (!after("--write-out").empty()) std::cout << "\nstatus:" << (body.empty() ? 404 : 200);
        return 0;
    }
    const std::string package = name == "winget" ? after("--id") : args.back();
    const fs::path mark = state / ("installed-" + package);
    if (args[0] == "remotes") {
        if (fs::exists(state / "remote")) std::cout << "flathub\n";
    } else if (args[0] == "remote-add") {
        write(state / "remote", "");
    } else if (args[0] == "install" || args[0] == "update" || args[0] == "upgrade") {
        std::cout << "Installing 1/1\xff\r" << std::flush;  // not UTF-8, on purpose
        if (mode == "slow") std::this_thread::sleep_for(std::chrono::seconds(60));
        if (mode == "fail") return 3;
        if (mode == "elevation") {
            std::cout << "You cancelled the installation.\n";
            return 5;
        }
        write(mark, args[0] == "install" ? "1.2.3" : "1.3.0");
        std::cout << "Installation complete.\n";
        if (mode == "odd-exit") return 43;
    } else if (args[0] == "uninstall") {
        if (mode == "stays") return 0;
        fs::remove(name == "winget" && package.empty() ? state / ("installed-" + after("--product-code").substr(0, after("--product-code").find('_'))) : mark);
        if (name == "winget") fs::remove(env_of("FAKE_PROGRAM"));
    } else if (args[0] == "info") {
        if (!fs::exists(mark)) return 1;
        std::cout << "ID: " << package << "\nVersion: " << slurp(mark) << "\n";
    } else if (args[0] == "list" && name == "winget") {
        const bool hidden = mode == "unlisted" || (mode == "inexact" && std::find(args.begin(), args.end(), "--exact") != args.end());
        if (mode == "inexact") std::cout << "Emu 64 beta  " << package << ".Beta  9.9  winget\n";
        if (fs::exists(mark) && !hidden) std::cout << "Name      Id      Version\n----\nEmu 64 2.0  " << package << "  " << slurp(mark) << "  winget\n";
        else std::cout << "No installed package found matching input criteria.\n";
    } else if (args[0] == "list") {
        const bool scopes = line.find("installation") != std::string::npos;
        for (const auto &entry : fs::directory_iterator(state)) {
            const std::string file = entry.path().filename().string();
            if (file.rfind("installed-", 0) != 0) continue;
            if (line.find(",version,") != std::string::npos) {
                std::cout << file.substr(10) << "\t" << slurp(entry.path()) << "\tstable\t" << (mode == "system" ? "system" : "user") << "\n";
                continue;
            }
            std::cout << file.substr(10) << (scopes ? (mode == "system" ? "\tsystem" : "\tuser") : "") << "\n";
        }
    }
    return 0;
}

// Mac apps from a zip and from a disk image, made and opened by macOS's own tools.
void mac_tests(const fs::path &base, const fs::path &bin, const fs::path &state, const fs::path &catalog) {
#if defined(__APPLE__)
    const fs::path home = base / "mac-home", made = base / "made", app = made / "Tool-v1.app";
    const auto sh = [](const std::string &command) { assert(std::system(command.c_str()) == 0); };
    const auto quoted = [](const fs::path &path) { return "'" + path.string() + "'"; };
    fs::create_directories(home);
    write(app / "Contents" / "Info.plist", "<plist><dict><key>CFBundleExecutable</key><string>tool</string></dict></plist>");
    write(app / "Contents" / "MacOS" / "tool", "#!/bin/sh\nexit 0\n");
    sh("chmod +x " + quoted(app / "Contents" / "MacOS" / "tool"));
    fs::create_symlink("MacOS/tool", app / "Contents" / "link");
    // What a disk image often holds beside the app.
    fs::create_symlink("/Applications", made / "Applications");
    write(made / "Remove Tool.app" / "Contents" / "MacOS" / "Remove Tool", "x");
    sh("ditto -c -k --keepParent " + quoted(app) + " " + quoted(state / "tool.zip"));
    sh("hdiutil create -quiet -fs HFS+ -volname Tool -srcfolder " + quoted(made) + " " + quoted(state / "tool.dmg"));
    const auto hash = [&](const char *name) {
        sh("shasum -a 256 " + quoted(state / name) + " | cut -c1-64 > " + quoted(base / "sum"));
        return slurp(base / "sum").substr(0, 64);
    };
    const auto emulator = [](const std::string &id, const std::string &pattern, const json &method) {
        return json{{"id", id}, {"name", id}, {"platforms", {"snes"}}, {"binaries", json::array()},
                    {"apps_macos", json::array({pattern})}, {"install_methods", json::array({method})}};
    };
    const auto method = [](const std::string &file, const std::string &sha, const char *arch = nullptr) {
        json out = {{"id", "app"}, {"type", "mac_app"}, {"url", "https://example.org/" + file}, {"sha256", sha},
                    {"os", {{"families", json::array({"macos"})}}}};
        if (arch) out["os"]["arch"] = json::array({arch});
        return out;
    };
    const fs::path emulators = catalog / "catalog.json";
    write(emulators, json{{"schema", 1}, {"platforms", json::array({{{"id", "snes"}, {"name", "SNES"}}})}, {"emulators", json::array({
        emulator("zipped", "Tool-v*.app", method("tool.zip", hash("tool.zip"))),
        emulator("image", "Tool-v*.app", method("tool.dmg", hash("tool.dmg"))),
        emulator("absent", "Other.app", method("tool.dmg", hash("tool.dmg"))),
        emulator("forged", "Other.app", method("tool.dmg", std::string(64, '0'))),
        emulator("foreign", "Other.app", method("tool.zip", hash("tool.zip"), "riscv")),
    })}}.dump());
    set_env("EMULIBRARY_MAC_APP_DIRS", (home / "Applications").string());
    set_env("FAKE_MODE", "");
    const std::string config = json{{"home", home.string()}, {"data_dir", catalog.string()}, {"state_dir", (base / "mac-state").string()}}.dump();
    EmuLibraryHandle *h = emulibrary_create(config.c_str());
    assert(h);
    const fs::path installed = home / "Applications" / "Tool-v1.app";
    const auto entries = [&] { return std::distance(fs::directory_iterator(home / "Applications"), fs::directory_iterator()); };
    for (const char *id : {"zipped", "image"}) {
        EXPECT(data(h, "install", {{"emulator", id}})["state"], "planned", id);
        json job = finished(h, data(h, "install", {{"emulator", id}, {"dry_run", false}}));
        EXPECT(job["state"], "succeeded", job);
        EXPECT(job["result"]["path"], installed.string(), job);
        assert(fs::is_symlink(installed / "Contents" / "link"));
        EXPECT(entries(), 1, job);  // nothing of the download is left
        const json row = data(h, "emulators")["emulators"][0];
        EXPECT(row["installed"], true, row);
        EXPECT(row["installs"][0]["removable"], true, row);
        EXPECT(data(h, "install", {{"emulator", id}, {"dry_run", false}})["result"]["already_installed"], true, id);
        EXPECT(data(h, "uninstall", {{"emulator", id}, {"kind", "native"}})["path"], fs::canonical(installed).string(), id);
        assert(fs::exists(installed));
        EXPECT(data(h, "uninstall", {{"emulator", id}, {"dry_run", false}})["removed"], true, id);
        assert(!fs::exists(installed));
    }
    for (const auto &[id, code] : std::vector<std::pair<std::string, std::string>>{{"absent", "INSTALL_VERIFY_FAILED"}, {"forged", "CHECKSUM_MISMATCH"}}) {
        const json job = finished(h, data(h, "install", {{"emulator", id}, {"dry_run", false}}));
        EXPECT(job["error"]["code"], code, job);
        EXPECT(entries(), 0, job);
    }
    EXPECT(refusal(h, "install", {{"emulator", "foreign"}}), "NO_INSTALL_METHOD", nullptr);
    emulibrary_destroy(h);
    set_env("EMULIBRARY_MAC_APP_DIRS", "");
#else
    (void)base, (void)state, (void)catalog;
#endif
    (void)bin;
}

// A Linux without Flatpak, as Ubuntu comes: the distribution's package is part
// of the plan, with a password the desktop asks for.
void flatpak_setup_tests(const std::string &self, const fs::path &base, const fs::path &state, const fs::path &catalog) {
#if defined(__linux__) && !defined(__ANDROID__)
    if (::geteuid() == 0) return;  // root is asked for nothing
    const fs::path bin = base / "bare-bin", home = base / "bare-home";
    for (const auto &dir : {bin, home}) fs::create_directories(dir);
    for (const char *name : {"pkexec", "apt-get"}) fs::copy_file(fs::absolute(fs::path(self)), bin / name);
    const std::string path_before = env_of("PATH"), display_before = env_of("DISPLAY"), wayland_before = env_of("WAYLAND_DISPLAY");
    set_env("PATH", bin.string());
    set_env("WAYLAND_DISPLAY", "");
    set_env("DISPLAY", ":9");
    for (const char *file : {"remote", "installed-org.example.Flat", "log"}) fs::remove(state / file);
    const auto open = [&](const std::string &distro) {
        write(base / "os-release", "ID=" + distro + "\nVERSION_ID=26.04\n");
        set_env("EMULIBRARY_OS_RELEASE", (base / "os-release").string());
        const std::string config = json{{"home", home.string()}, {"data_dir", catalog.string()},
                                        {"state_dir", (base / "bare-state").string()}}.dump();
        EmuLibraryHandle *h = emulibrary_create(config.c_str());
        assert(h);
        return h;
    };
    const auto offered = [](EmuLibraryHandle *h, const std::string &type) {
        const json row = data(h, "emulators")["emulators"][0];
        for (const auto &method : row["install_methods"]) if (method["type"] == type) return method;
        return json();
    };
    EmuLibraryHandle *h = open("ubuntu");
    json method = offered(h, "flatpak");
    EXPECT(method["available"], true, method);
    EXPECT(method["setup"], "flatpak", method);
    EXPECT(method["needs_admin"], true, method);
    json job = data(h, "install", {{"emulator", "flat"}});
    EXPECT(job["plan"]["steps"][0]["id"], "setup-flatpak", job);
    EXPECT(job["plan"]["steps"][0]["command_display"],
           "pkexec apt-get -o APT::Update=true -o DPkg::Lock::Timeout=600 install -y flatpak", job);
    EXPECT(job["plan"]["steps"][1]["id"], "ensure-remote", job);

    for (const auto &[mode, code] : std::vector<std::pair<std::string, std::string>>{
             {"declined", "ADMIN_DECLINED"}, {"refused", "ADMIN_REFUSED"}, {"fail", "INSTALL_COMMAND_FAILED"}}) {
        set_env("FAKE_MODE", mode);
        job = finished(h, data(h, "install", {{"emulator", "flat"}, {"dry_run", false}}));
        EXPECT(job["error"]["code"], code, job);
        assert(job["error"]["remediation"].get<std::string>().find("`sudo apt-get install -y flatpak`") != std::string::npos);
        assert(!fs::exists(bin / "flatpak"));
    }
    set_env("FAKE_MODE", "");
    job = finished(h, data(h, "install", {{"emulator", "flat"}, {"dry_run", false}}));
    EXPECT(job["state"], "succeeded", job);
    EXPECT(job["result"]["version"], "1.2.3", job);
    method = offered(h, "flatpak");  // from now on it is like any other
    EXPECT(method["available"], true, method);
    assert(!method.contains("setup") && !method.contains("needs_admin"));
    emulibrary_destroy(h);

    // No curl either: signing in to RetroAchievements uses wget, and leaves
    // no password behind.
    fs::copy_file(fs::absolute(fs::path(self)), bin / "wget");
    write(state / "account", R"({"Success":true,"User":"Me","Token":"t0ken"})");
    set_env("EMULIBRARY_CHEEVOS_API", "https://example.org/account");
    h = open("ubuntu");
    EXPECT(data(h, "cheevos.connect", {{"username", "me"}, {"password", "p&ss w0rd"}})["token"], "t0ken", nullptr);
    EXPECT(json(slurp(state / "form")), "r=login2&u=me&p=p%26ss%20w0rd", nullptr);
    assert(slurp(state / "log").find("w0rd") == std::string::npos);
    assert(!fs::exists(slurp(state / "form-path")));
    emulibrary_destroy(h);
    set_env("EMULIBRARY_CHEEVOS_API", "");

    // An AppImage that would install and never start gets its library first.
    fs::copy_file(fs::absolute(fs::path(self)), bin / "apt-cache");
    set_env("EMULIBRARY_LIBRARY_DIRS", (base / "lib").string());
    h = open("ubuntu");
    const auto needy = [&] {
        const json all = data(h, "emulators");
        for (const auto &row : all["emulators"]) if (row["id"] == "needy") return json(row["install_methods"][0]);
        return json();
    };
    EXPECT(needy()["setup"], "libraries", needy());
    EXPECT(needy()["needs_admin"], true, needy());
    set_env("FAKE_MODE", "declined");
    job = finished(h, data(h, "install", {{"emulator", "needy"}, {"dry_run", false}}));
    EXPECT(job["error"]["code"], "ADMIN_DECLINED", job);
    set_env("FAKE_MODE", "");
    job = finished(h, data(h, "install", {{"emulator", "needy"}, {"dry_run", false}}));
    EXPECT(job["state"], "succeeded", job);
    EXPECT(job["plan"]["steps"][0]["description"], "Install libfuse2t64 using apt-get", job);
    assert(fs::is_regular_file(job["result"]["path"].get<std::string>()));
    assert(!needy().contains("setup"));
    job = data(h, "install", {{"emulator", "needy"}});  // the library is there now
    EXPECT(job["plan"]["steps"][0]["id"], "download", job);
    emulibrary_destroy(h);
    // Where nothing can add it, the install goes on with a warning.
    fs::remove_all(base / "lib");
    set_env("DISPLAY", "");
    h = open("ubuntu");
    job = data(h, "install", {{"emulator", "needy"}});
    EXPECT(job["plan"]["steps"][0]["id"], "download", job);
    EXPECT(job["plan"]["warnings"].size(), 1u, job);
    emulibrary_destroy(h);
    set_env("DISPLAY", ":9");
    set_env("EMULIBRARY_LIBRARY_DIRS", "");

    // Nothing to ask with, and a system that takes no packages.
    fs::remove(bin / "flatpak");
    set_env("DISPLAY", "");
    h = open("ubuntu");
    EXPECT(offered(h, "flatpak")["reason"], "FLATPAK_NOT_AVAILABLE", nullptr);
    job = finished(h, data(h, "install", {{"emulator", "flat"}, {"dry_run", false}}));
    EXPECT(job["error"]["code"], "FLATPAK_NOT_AVAILABLE", job);
    EXPECT(job["error"]["remediation"], "Run `sudo apt-get install flatpak` in a terminal, then retry.", job);
    emulibrary_destroy(h);
    set_env("DISPLAY", ":9");
    h = open("steamos");
    EXPECT(offered(h, "flatpak")["reason"], "FLATPAK_NOT_AVAILABLE", nullptr);
    emulibrary_destroy(h);

    set_env("PATH", path_before);
    set_env("DISPLAY", display_before);
    set_env("WAYLAND_DISPLAY", wayland_before);
    set_env("EMULIBRARY_OS_RELEASE", "");
#else
    (void)self, (void)base, (void)state, (void)catalog;
#endif
}

int install_tests(const std::string &self, const std::string &root) {
#if defined(__ANDROID__)
    (void)self, (void)root;
    return 0;  // nothing here installs on Android
#else
    const fs::path base = fs::absolute(fs::path(root)) / "installs";
    fs::remove_all(base);
    const fs::path home = base / "home", bin = base / "bin", state = base / "fake", catalog = base / "data";
    for (const auto &dir : {home, bin, state, catalog}) fs::create_directories(dir);
    for (const char *name : {"flatpak", "winget", "curl"}) {
        fs::copy_file(fs::absolute(fs::path(self)), bin / (name + kExe), fs::copy_options::overwrite_existing);
    }
    const std::string path_before = env_of("PATH"), token_before = env_of("GITHUB_TOKEN");
    set_env("FAKE_STATE", state.string());
#if !defined(_WIN32)
    set_env("LD_LIBRARY_PATH", "/tmp/.mount_RomMArcade/usr/lib");
#endif
    set_env("PATH", bin.string() + kSeparator + fs::absolute(fs::path(self)).parent_path().string() + kSeparator + path_before);

    // SHA-256 of "hello": the published value, not one this code worked out.
    const std::string hello = "2cf24dba5fb0a30e26e83b2ac5b9e29e1b161e5c1fa7425e73043362938b9824";
    write(state / "Tool.AppImage", "hello");
    const auto emulator = [](const std::string &id, const json &methods) {
        return json{{"id", id}, {"name", "Emu " + id}, {"platforms", json::array({"snes"})}, {"binaries", json::array()}, {"install_methods", methods}};
    };
    write(catalog / "catalog.json", json{{"schema", 1}, {"platforms", json::array({{{"id", "snes"}, {"name", "SNES"}}})}, {"emulators", json::array({
        emulator("flat", json::array({{{"id", "manual"}, {"type", "manual"}, {"source", "https://example.org"}},
                                      {{"id", "flatpak"}, {"type", "flatpak"}, {"app_id", "org.example.Flat"}}})),
        emulator("win", json::array({{{"id", "winget"}, {"type", "winget"}, {"package", "Example.Win"}}})),
        [&] {
            json row = emulator("winapp", json::array({{{"id", "winget"}, {"type", "winget"}, {"package", "Example.App"}, {"installer_type", "inno"},
                                                        {"portable_data", json::array({"portable"})}}}));
            row["binaries_windows"] = json::array({"{home}/winapp/app.exe"});
            return row;
        }(),
        [&] {
            json row = emulator("winkeep", json::array({{{"id", "winget"}, {"type", "winget"}, {"package", "Example.Keep"}, {"uninstall", false}}}));
            row["binaries_windows"] = json::array({"{home}/winkeep/app.exe"});
            return row;
        }(),
        emulator("image", json::array({{{"id", "appimage"}, {"type", "appimage"}, {"url", "https://example.org/Tool.AppImage"}, {"sha256", hello}}})),
        emulator("needy", json::array({{{"id", "appimage"}, {"type", "appimage"}, {"url", "https://example.org/Tool.AppImage"}, {"sha256", hello},
                                        {"needs", json::array({"libfuse.so.2"})}}})),
        emulator("forged", json::array({{{"id", "appimage"}, {"type", "appimage"}, {"url", "https://example.org/Tool.AppImage"}, {"sha256", std::string(64, '0')}}})),
        emulator("unpinned", json::array({{{"id", "appimage"}, {"type", "appimage"}, {"url", "https://example.org/Tool.AppImage"}}})),
        emulator("released", json::array({{{"id", "flatpak"}, {"type", "flatpak"}, {"app_id", "org.example.Released"}},
                                          {{"id", "appimage"}, {"type", "appimage"}, {"preferred", true}, {"repo", "example/released"}, {"asset", "^tool-.*\\.AppImage$"}}})),
        emulator("zip", json::array({{{"id", "portable"}, {"type", "portable_zip"}, {"repo", "example/zip"}, {"asset", "^tool-.*\\.zip$"},
                                      {"dest", "{home}/portable/zip"}, {"binaries", json::array({"tool.exe"})}}})),
        emulator("beta", json::array({{{"id", "portable"}, {"type", "portable_zip"}, {"prerelease", true}, {"repo", "example/zip"}, {"asset", "^beta-.*\\.zip$"},
                                       {"dest", "{home}/portable/beta"}, {"binaries", json::array({"tool.exe"})}}})),
        emulator("elsewhere", json::array({{{"id", "x"}, {"type", "flatpak"}, {"app_id", "x"}, {"os", {{"families", json::array({"amiga"})}}}}})),
    })}}.dump());
    write(catalog / "launch.json", json{{"schema", 1}, {"emulators", {{"flat", {{"linux", {{"args", json::array({"{rom_path}"})}}}}}}}}.dump());
    const std::string config = json{{"home", home.string()}, {"data_dir", catalog.string()}, {"state_dir", (base / "state").string()}}.dump();
    EmuLibraryHandle *h = emulibrary_create(config.c_str());
    assert(h);

    // Nothing runs unless it was asked to.
    json job = data(h, "install", {{"emulator", "flat"}});
    EXPECT(job["state"], "planned", job);
    EXPECT(job["plan"]["method"], "flatpak", job);
    EXPECT(job["plan"]["steps"][0]["id"], "ensure-remote", job);
    EXPECT(job["plan"]["steps"][1]["command_display"], "flatpak install --user --noninteractive flathub org.example.Flat", job);
    assert(slurp(state / "log").find("install --user") == std::string::npos);

    job = finished(h, data(h, "install", {{"emulator", "flat"}, {"dry_run", false}}));
    EXPECT(job["state"], "succeeded", job);
    EXPECT(job["result"]["version"], "1.2.3", job);
    EXPECT(job["progress"], 100, job);
    assert(!job.contains("pid"));
    job = data(h, "install", {{"emulator", "flat"}, {"dry_run", false}});
#if defined(_WIN32)
    EXPECT(job["state"], "queued", job);  // Flatpak apps are only looked for off Windows
    finished(h, job);
#else
    EXPECT(job["result"]["already_installed"], true, job);
    // The job's end is seen at once, not when the Flatpak list next expires.
    const json row = data(h, "emulators")["emulators"][0];
    EXPECT(row["installed"], true, row);
    EXPECT(row["installs"][0]["version"], "1.2.3", row);
    EXPECT(row["installs"][0]["branch"], "stable", row);
    EXPECT(row["installs"][0]["scope"], "user", row);
    for (const auto &method : row["install_methods"]) {
        if (method["id"] == "flatpak") EXPECT(method["available"], true, row);
    }

#if defined(__linux__)
    // Its sandbox sees a game's folder only when the launch says so.
    const std::string rom = (home / "a card" / "Game.sfc").string();
    write(rom, "game");
    const json plan = data(h, "launch_plan", {{"platform", "snes"}, {"emulator", "flat"}, {"rom_path", rom}});
    EXPECT(plan["command"], json::array({"flatpak", "run", "--filesystem=" + (home / "a card").string(), "org.example.Flat", rom}), plan);
#endif

    job = finished(h, data(h, "update", {{"emulator", "flat"}, {"kind", "flatpak"}, {"app_id", "org.example.Flat"}, {"dry_run", false}}));
    EXPECT(job["result"]["version"], "1.3.0", job);
    set_env("FAKE_MODE", "system");
    EXPECT(refusal(h, "update", {{"emulator", "flat"}, {"kind", "flatpak"}, {"app_id", "org.example.Flat"}}), "UPDATE_SYSTEM_MANAGED", nullptr);
    EXPECT(refusal(h, "uninstall", {{"emulator", "flat"}, {"dry_run", false}}), "UNINSTALL_SYSTEM_MANAGED", nullptr);
    set_env("FAKE_MODE", "");
    EXPECT(data(h, "uninstall", {{"emulator", "flat"}}).contains("removed"), false, nullptr);
    EXPECT(data(h, "uninstall", {{"emulator", "flat"}, {"dry_run", false}})["removed"], true, nullptr);
    EXPECT(refusal(h, "uninstall", {{"emulator", "flat"}}), "EMULATOR_NOT_INSTALLED", nullptr);

    // A cancel ends the program, and other calls answer meanwhile.
    set_env("FAKE_MODE", "slow");
    const auto started = std::chrono::steady_clock::now();
    job = data(h, "install", {{"emulator", "flat"}, {"dry_run", false}});
    EXPECT(refusal(h, "install", {{"emulator", "flat"}, {"dry_run", false}}), "JOB_ACTIVE", nullptr);
    std::this_thread::sleep_for(std::chrono::milliseconds(300));
    data(h, "status");
    EXPECT(data(h, "job.cancel", {{"id", job["id"]}})["cancel_requested"], true, job);
    EXPECT(finished(h, job)["state"], "cancelled", job);
    assert(std::chrono::steady_clock::now() - started < std::chrono::seconds(20));
    EXPECT(refusal(h, "job.cancel", {{"id", job["id"]}}), "JOB_TERMINAL", nullptr);
    set_env("FAKE_MODE", "fail");
    job = finished(h, data(h, "install", {{"emulator", "flat"}, {"dry_run", false}}));
    EXPECT(job["error"]["code"], "INSTALL_COMMAND_FAILED", job);
    set_env("FAKE_MODE", "");
#endif

    // winget: its list decides, not its exit code.
    set_env("FAKE_MODE", "elevation");
    job = finished(h, data(h, "install", {{"emulator", "win"}, {"dry_run", false}}));
    EXPECT(job["error"]["code"], "INSTALL_NEEDS_ELEVATION", job);
    set_env("FAKE_MODE", "odd-exit");
    job = finished(h, data(h, "install", {{"emulator", "win"}, {"dry_run", false}}));
    EXPECT(job["state"], "succeeded", job);
    EXPECT(job["result"]["version"], "1.2.3", job);
    set_env("FAKE_MODE", "fail");
    job = finished(h, data(h, "update", {{"emulator", "win"}, {"kind", "winget"}, {"package_id", "Example.Win"}, {"dry_run", false}}));
    EXPECT(job["state"], "failed", job);  // the old version being there is no success
    set_env("FAKE_MODE", "");

    // Some packages are in winget's list but not found with --exact, and MAME's is in neither: its program is the evidence.
    const fs::path app = home / "winapp" / "app.exe";
    set_env("FAKE_MODE", "unlisted");
    job = finished(h, data(h, "install", {{"emulator", "winapp"}, {"dry_run", false}}));
    EXPECT(job["error"]["code"], "INSTALL_VERIFY_FAILED", job);
    write(app, "x");
    job = finished(h, data(h, "install", {{"emulator", "winapp"}, {"dry_run", false}}));
    EXPECT(job["state"], "succeeded", job);
    set_env("FAKE_MODE", "inexact");
    job = data(h, "install", {{"emulator", "winapp"}});
    EXPECT(job["plan"]["already_installed"], true, job);
    const json change = {{"emulator", "winapp"}, {"kind", "winget"}, {"package_id", "Example.App"}};
    job = data(h, "update", change);
    EXPECT(job["plan"]["steps"][0]["command"][1], "install", job);
    set_env("FAKE_MODE", "");
    job = data(h, "update", change);
    EXPECT(job["plan"]["steps"][0]["command"][1], "upgrade", job);
    assert(slurp(state / "log").find("--id Example.App --exact --silent --accept-package-agreements --accept-source-agreements "
                                     "--disable-interactivity --installer-type inno") != std::string::npos);
#if defined(_WIN32)
    // A removal: what winget installed, unless saves would go with it.
    const auto listed = [&](const std::string &id) {
        const json all = data(h, "emulators");
        for (const auto &row : all["emulators"]) if (row["id"] == id) return json(row);
        return json();
    };
    json found = listed("winapp");
    EXPECT(found["installs"][0]["removable"], true, found);
    EXPECT(found["installs"][0]["manager"], "winget", found);
    write(app.parent_path() / "portable" / "save", "mine");
    EXPECT(refusal(h, "uninstall", {{"emulator", "winapp"}, {"dry_run", false}}), "UNINSTALL_WOULD_LOSE_DATA", nullptr);
    EXPECT(refusal(h, "update", change), "UPDATE_WOULD_LOSE_DATA", nullptr);
    fs::remove_all(app.parent_path() / "portable");
    set_env("FAKE_PROGRAM", app.string());
    EXPECT(data(h, "uninstall", {{"emulator", "winapp"}, {"kind", "native"}})["command"][3], "Example.App", nullptr);
    assert(fs::exists(app));
    set_env("FAKE_MODE", "inexact");
    json removed = data(h, "uninstall", {{"emulator", "winapp"}, {"dry_run", false}});
    EXPECT(removed["removed"], true, removed);
    EXPECT(removed["command"][3], "Example.App_Microsoft.Winget.Source_8wekyb3d8bbwe", removed);
    assert(!fs::exists(app));
    set_env("FAKE_MODE", "");
    write(app, "x");  // a copy winget never installed
    EXPECT(refusal(h, "uninstall", {{"emulator", "winapp"}, {"dry_run", false}}), "UNINSTALL_SYSTEM_MANAGED", nullptr);
    write(home / "winkeep" / "app.exe", "x");
    found = listed("winkeep");
    EXPECT(found["installs"][0].contains("removable"), false, found);
    EXPECT(refusal(h, "uninstall", {{"emulator", "winkeep"}, {"dry_run", false}}), "UNINSTALL_SYSTEM_MANAGED", nullptr);
#endif
    fs::remove_all(app.parent_path());

    // AppImage: verified, then put in place in one step.
    job = finished(h, data(h, "install", {{"emulator", "image"}, {"dry_run", false}}));
    EXPECT(job["state"], "succeeded", job);
    const fs::path installed = job["result"]["path"].get<std::string>();
    assert(slurp(installed) == "hello");
    job = finished(h, data(h, "install", {{"emulator", "forged"}, {"dry_run", false}}));
    EXPECT(job["error"]["code"], "CHECKSUM_MISMATCH", job);
    assert(fs::is_empty(installed.parent_path().parent_path() / "forged"));
    job = data(h, "install", {{"emulator", "unpinned"}, {"dry_run", false}});
    EXPECT(job["error"]["code"], "UNVERIFIED_DOWNLOAD_REFUSED", job);
    fs::remove_all(installed.parent_path().parent_path());
    set_env("FAKE_MODE", "offline");
    job = finished(h, data(h, "install", {{"emulator", "image"}, {"dry_run", false}}));
    EXPECT(job["error"]["code"], "DOWNLOAD_FAILED", job);
    EXPECT(job["error"]["message"], "curl: (6) Could not resolve host", job);
    set_env("FAKE_MODE", "");

    // An update only replaces, and a removal only deletes, what is known here.
    const fs::path mine = home / "Applications" / "Image.AppImage", other = home / "Documents" / "Image.AppImage";
    write(mine, "old");
    write(other, "old");
    const json update = {{"emulator", "image"}, {"kind", "appimage"}, {"url", "https://example.org/Tool.AppImage"}, {"sha256", hello}, {"dry_run", false}};
    json wrong = update;
    wrong["path"] = other.string();
    EXPECT(refusal(h, "update", wrong), "UPDATE_NOT_OWNED", nullptr);
    const fs::path neighbour = home / "Applications" / "Something-else.AppImage";
    write(neighbour, "theirs");
    json right = update;
    right["path"] = mine.string();
    EXPECT(finished(h, data(h, "update", right))["state"], "succeeded", nullptr);
    assert(slurp(mine) == "hello" && slurp(neighbour) == "theirs");
    fs::remove(neighbour);
    EXPECT(data(h, "uninstall", {{"emulator", "image"}, {"dry_run", false}})["removed"], true, nullptr);
    assert(!fs::exists(mine) && fs::exists(other));

    // A release archive: GitHub's digest is required, and the token stays off
    // the command line.
    set_env("GITHUB_TOKEN", "s3cret");
    set_env("EMULIBRARY_GITHUB_API", "https://one.example");
    const auto release = [&](const json &digest) {
        write(state / "latest", json{{"tag_name", "v9"}, {"assets", json::array({{{"name", "tool-9.zip"}, {"browser_download_url", "https://example.org/tool-9.zip"}, {"digest", digest}}})}}.dump());
    };
    release(nullptr);
    job = data(h, "install", {{"emulator", "zip"}});
    EXPECT(job["plan"]["reason"], "UNVERIFIED_DOWNLOAD_REFUSED", job);
    job = data(h, "install", {{"emulator", "released"}, {"method", "appimage"}});
    EXPECT(job["plan"]["reason"], "RELEASE_ASSET_MISSING", job);
    set_env("EMULIBRARY_GITHUB_API", "https://two.example");
    release("sha256:" + hello);
    write(state / "tool-9.zip", "hello");
    job = data(h, "install", {{"emulator", "zip"}});
    EXPECT(job["plan"]["applicable"], true, job);
    EXPECT(job["plan"]["notes"][0], "Installs from example/zip release v9.", job);
    job = finished(h, data(h, "install", {{"emulator", "zip"}, {"dry_run", false}}));
    EXPECT(job["error"]["code"], "EXTRACT_FAILED", job);  // "hello" is no archive
    for (const auto &entry : fs::recursive_directory_iterator(home / "portable")) assert(!entry.is_regular_file());
    // Test builds count where the catalogue says so. The newest one with a build
    // for this system is used, though a newer one has none yet.
    const auto build = [&](const std::string &tag, const std::string &name, bool draft = false) {
        return json{{"tag_name", tag}, {"prerelease", true}, {"draft", draft}, {"assets", json::array({{{"name", name}, {"browser_download_url", "https://example.org/" + name}, {"digest", "sha256:" + hello}}})}};
    };
    write(state / "releases", json::array({build("v12", "beta-12.zip", true), build("v11", "other-11.zip"), build("v10", "beta-10.zip"), build("v9", "beta-9.zip")}).dump());
    job = data(h, "install", {{"emulator", "beta"}});
    EXPECT(job["plan"]["applicable"], true, job);
    EXPECT(job["plan"]["notes"][0], "Installs from example/zip release v10.", job);
    // An AppImage from a release, which this emulator prefers to its Flatpak.
    write(state / "latest", json{{"tag_name", "v9"}, {"assets", json::array({{{"name", "tool-9.AppImage"}, {"browser_download_url", "https://example.org/Tool.AppImage"}, {"digest", "sha256:" + hello}}})}}.dump());
    job = finished(h, data(h, "install", {{"emulator", "released"}, {"dry_run", false}}));
    EXPECT(job["state"], "succeeded", job);
    EXPECT(job["result"]["method"], "appimage", job);
    const fs::path fetched = job["result"]["path"].get<std::string>();
    EXPECT(fetched.filename().string(), "tool-9.AppImage", job);
    assert(slurp(fetched) == "hello");
    // Installed again beside an older release, which goes; removing it is allowed there.
    const fs::path older = fetched.parent_path() / "tool-8.AppImage";
    write(older, "old");
    job = finished(h, data(h, "install", {{"emulator", "released"}, {"dry_run", false}}));
    EXPECT(job["state"], "succeeded", job);
    assert(fs::exists(fetched) && !fs::exists(older));
    assert(slurp(state / "log").find("s3cret") == std::string::npos);
    assert(slurp(state / "config").find("Bearer s3cret") != std::string::npos);
    set_env("GITHUB_TOKEN", "");
    set_env("EMULIBRARY_GITHUB_API", "");

    // Signing in: the password reaches curl, but no command line.
    write(state / "account", R"({"Success":true,"User":"Me","Token":"t0ken","Score":5})");
    set_env("EMULIBRARY_CHEEVOS_API", "https://example.org/account");
    EXPECT(data(h, "cheevos.connect", {{"username", "me"}, {"password", "p&ss w0rd"}})["token"], "t0ken", nullptr);
    assert(slurp(state / "config").find("p=p%26ss%20w0rd") != std::string::npos);
    assert(slurp(state / "log").find("w0rd") == std::string::npos);
    write(state / "account", R"({"Success":false,"Error":"Invalid user/password"})");
    EXPECT(refusal(h, "cheevos.verify", {{"username", "me"}, {"token", "old"}}), "CHEEVOS_LOGIN_REJECTED", nullptr);
    set_env("FAKE_MODE", "offline");
    EXPECT(refusal(h, "cheevos.connect", {{"username", "me"}, {"password", "x"}}), "CHEEVOS_UNREACHABLE", nullptr);
    set_env("FAKE_MODE", "");
    set_env("EMULIBRARY_CHEEVOS_API", "");

    EXPECT(refusal(h, "install", {{"emulator", "nope"}}), "EMULATOR_NOT_FOUND", nullptr);
    EXPECT(refusal(h, "install", {{"emulator", "elsewhere"}}), "NO_INSTALL_METHOD", nullptr);
    EXPECT(refusal(h, "install", {{"emulator", "flat"}, {"method", "nope"}}), "INSTALL_METHOD_NOT_FOUND", nullptr);
    EXPECT(refusal(h, "job", {{"id", "nope"}}), "JOB_NOT_FOUND", nullptr);

    // Another run sees the same history, and a job nobody runs any more as cut off.
    const json jobs = data(h, "jobs", {{"limit", 200}});
    const std::string last = jobs["jobs"][0]["id"];
    EXPECT(data(h, "jobs", {{"limit", 2}})["count"], 2, jobs);
    EXPECT(data(h, "jobs", {{"emulator", "zip"}})["jobs"][0]["emulator"], "zip", jobs);
    emulibrary_destroy(h);
    json orphan = json::parse(slurp(base / "state" / "jobs" / (last + ".json")));
    orphan["id"] = "job_orphan";
    orphan["state"] = "running";
    orphan["created_at"] = "2999-01-01T00:00:00Z";
    orphan["pid"] = 0;
    write(base / "state" / "jobs" / "job_orphan.json", orphan.dump());
    h = emulibrary_create(config.c_str());
    const json again = data(h, "jobs", {{"limit", 200}});
    EXPECT(again["count"], jobs["count"].get<int>() + 1, again);
    EXPECT(again["jobs"][0]["error"]["code"], "JOB_INTERRUPTED", again["jobs"][0]);
    emulibrary_destroy(h);

    flatpak_setup_tests(self, base, state, catalog);
    mac_tests(base, bin, state, catalog);

    // With EMULIBRARY_TEST_REAL_INSTALL, one real emulator from its real
    // release: curl, GitHub's answer, the hash and the host's own tar.
    set_env("LD_LIBRARY_PATH", "");
    set_env("PATH", path_before);
    set_env("GITHUB_TOKEN", token_before);
    const std::string real = env_of("EMULIBRARY_TEST_REAL_INSTALL");
    if (!real.empty()) {
#if defined(__APPLE__)
        // The machine's own apps would count as installed already.
        set_env("EMULIBRARY_MAC_APP_DIRS", (home / "Applications").string());
        const json way = nullptr;
#else
        const json way = "portable";
#endif
        h = emulibrary_create(json{{"home", home.string()}, {"data_dir", EMULIBRARY_TEST_DATA}, {"state_dir", (base / "real").string()}}.dump().c_str());
        std::stringstream names(real);  // one, or a comma list
        for (std::string name; std::getline(names, name, ',');) {
            json request = {{"emulator", name}, {"dry_run", false}};
            if (way.is_string()) request["method"] = way;
            job = finished(h, data(h, "install", request));
            std::cout << "real install of " << name << ": " << job["result"] << job["error"] << std::endl;
            EXPECT(job["state"], "succeeded", job);
            assert(fs::exists(fs::u8path(job["result"]["path"].get<std::string>())));
            const json listed = data(h, "emulators");
            for (const auto &item : listed["emulators"]) {
                if (item["id"] == name) EXPECT(item["installed"], true, item);
            }
        }
        emulibrary_destroy(h);
        set_env("EMULIBRARY_MAC_APP_DIRS", "");
    }
    fs::remove_all(base);
    return 0;
#endif
}
