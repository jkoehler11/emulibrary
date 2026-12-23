// BIOS scanning and repair, and libretro cores, against a made-up home.

#include "emulibrary/emulibrary.h"
#include "nlohmann/json.hpp"
#include "support.hpp"

#include <cassert>
#include <cstdlib>
#include <filesystem>
#include <fstream>
#include <iostream>
#include <string>

#if !defined(_WIN32)
#  include <unistd.h>
#endif

namespace fs = std::filesystem;
using nlohmann::json;

namespace {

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

void expect(const json &actual, const json &wanted, const json &whole, int line) {
    if (actual == wanted) return;
    std::cerr << "test_bios.cpp:" << line << ": got " << actual << ", wanted " << wanted << "\nin " << whole.dump(1) << "\n";
    std::abort();
}
#define EXPECT(actual, wanted, whole) expect((actual), (wanted), (whole), __LINE__)

// A stored zip with one five-byte entry.
std::string zip_of(const std::string &name) {
    const auto number = [](unsigned value, int bytes) {
        std::string out;
        for (int i = 0; i < bytes; ++i) out.push_back(static_cast<char>(i < 4 ? value >> (8 * i) : 0));
        return out;
    };
    const std::string sizes = number(0x3610a686, 4) + number(5, 4) + number(5, 4) + number(static_cast<unsigned>(name.size()), 2) + number(0, 2);
    const std::string local = "PK\3\4" + number(20, 2) + number(0, 8) + sizes + name + "hello";
    const std::string central = "PK\1\2" + number(20, 2) + number(20, 2) + number(0, 8) + sizes + number(0, 6) + number(0, 8) + name;
    return local + central + "PK\5\6" + number(0, 4) + number(1, 2) + number(1, 2) +
           number(static_cast<unsigned>(central.size()), 4) + number(static_cast<unsigned>(local.size()), 4) + number(0, 2);
}

}  // namespace

int bios_tests(const std::string &root) {
    const fs::path base = fs::absolute(fs::path(root)) / "bios-tests";
    fs::remove_all(base);
    const fs::path home = base / "home", data = base / "data", own = home / "ra" / "system", cores = home / "ra" / "cores";
    const auto file = [](const std::string &name) { return json{{"name", name}}; };
    // MD5 of "hello" and of nothing: published values.
    json known = file("known.bin");
    known["md5"] = json::array({"5D41402ABC4B2A76B9719D911017C592", "d41d8cd98f00b204e9800998ecf8427e"});
    json sized = file("sized.bin");
    sized["size_bytes"] = 4;
    json nested = file("nested.bin");
    nested["expected_subdirs"] = json::array({"dc"});
    // LRPS2's folder: only RetroArch puts the file there (#ps2 via RetroArch).
    json core_only = file("core.bin");
    core_only["retroarch_subdir"] = "pcsx2/bios";
    json extra = file("extra.key");
    extra["required"] = false;
    const auto group = [](const std::string &id, const std::string &mode, const json &files) {
        return json{{"id", id}, {"platform", "p"}, {"mode", mode}, {"required", true}, {"required_for", {"retroarch"}}, {"files", files}};
    };
    json open = group("open", "any_of", json::array({file("listed.rom")}));
    open["allow_unknown"] = true;
    open["filename_patterns"] = json::array({"dump*.rom"});
    write(data / "bios.json", json{{"groups", {group("all", "all_of", {known, extra}), group("any", "any_of", {sized, nested, core_only}), open,
        {{"id", "fw"}, {"platform", "f"}, {"mode", "all_of"}, {"required", true}, {"required_for", {"fw"}},
         {"files", json::array({{{"name", "Firmware"}, {"match", "set"}, {"pattern", "*.nca"}, {"min_files", 2}}})}}}}}.dump());
    const json retroarch = {{"id", "retroarch"}, {"name", "RetroArch"}, {"platforms", {"p", "q"}}, {"binaries", json::array()},
        {"install_methods", json::array()},
        {"config_targets", json::array({{{"id", "cfg"}, {"paths", {{"linux-native", "{home}/ra/retroarch.cfg"}, {"macos", "{home}/ra/retroarch.cfg"}, {"windows", "{home}/ra/retroarch.cfg"}}}}})},
        {"bios_dirs", json::array({{{"path", "{home}/default/system"}, {"variants", {"native"}}}})},
        {"locations", json::array({{{"id", "s"}, {"kind", "state"}, {"path", "{home}/default/states"}}})}};
    const json other = {{"id", "other"}, {"name", "Other"}, {"platforms", {"p"}}, {"binaries", json::array()}, {"install_methods", json::array()},
        {"bios_dirs", json::array({{{"path", "{home}/other"}}})}};
    const json firmware = {{"id", "fw"}, {"name", "Firmware"}, {"platforms", {"f"}}, {"binaries", json::array()}, {"install_methods", json::array()},
        {"firmware_dirs", json::array({{{"platforms", {"f"}}, {"home", "{home}/fw"}, {"path", "{home}/fw/registered"}, {"layout", "folder"}}})}};
    // "q" claims "p" as its folder: a platform's own id must win.
    write(data / "catalog.json", json{{"schema", 1}, {"platforms", {
        {{"id", "p"}, {"name", "P"}, {"default_emulator", "other"}, {"bios_group_ids", {"all", "any", "open"}}},
        {{"id", "q"}, {"name", "Q"}, {"emudeck_dir", "p"}},
        {{"id", "f"}, {"name", "F"}, {"default_emulator", "fw"}, {"bios_group_ids", {"fw"}}}}}, {"emulators", {retroarch, other, firmware}}}.dump());
    const json core = {{"core", {{"required", true}, {"dirs", {"{home}/ra/cores"}}, {"platform_cores", {{"p", {"best", "second"}}}}}}};
    write(data / "launch.json", json{{"emulators", {{"retroarch", {{"linux", core}, {"windows", core}, {"macos", core}}}}}}.dump());
    write(home / "ra" / "retroarch.cfg", "# a comment\nsystem_directory = \":/system\"\nsavestate_directory = \"default\"\n");
    EmuLibraryHandle *h = emulibrary_create(json{{"home", home.string()}, {"data_dir", data.string()}, {"state_dir", (base / "state").string()}}.dump().c_str());
    assert(h);
    const auto data_of = [&](const std::string &method, const json &payload) {
        const json out = reply(h, method, payload);
        EXPECT(out["ok"], true, out);
        return out["data"];
    };
    const auto code_of = [&](const std::string &method, const json &payload) { return reply(h, method, payload)["error"]["code"]; };
    const json ask = {{"platform", "p"}, {"emulator", "retroarch"}};
    const auto status = [&](int group_index, int file_index) {
        return data_of("bios", ask)["groups"][group_index]["files"][file_index]["status"];
    };

    json scan = data_of("bios", ask);
    EXPECT(scan["ready"], false, scan);
    EXPECT(scan["groups"][0]["missing"], json::array({"known.bin"}), scan);  // not the optional key
    EXPECT(scan["groups"][1]["missing"], json::array({"sized.bin", "nested.bin", "core.bin"}), scan);
    EXPECT(code_of("bios", {{"platform", "q"}, {"emulator", "other"}}), "EMULATOR_PLATFORM_MISMATCH", nullptr);
#if !defined(__ANDROID__)
    EXPECT(scan["search_dirs"][0]["path"], own.string(), scan);

    const fs::path shared = home / "default" / "system";
    write(shared / "known.bin", "wrong");
    EXPECT(status(0, 0), "invalid_hash", scan);
    write(shared / "known.bin", "hello");
    EXPECT(status(0, 0), "valid", scan);
    write(shared / "known.bin", "");
    EXPECT(status(0, 0), "valid", scan);
    write(shared / "sub" / "SIZED.BIN", "12345");
    EXPECT(status(1, 0), "invalid_size", scan);
    EXPECT(data_of("bios", ask)["groups"][1]["files"][0]["case_mismatch"], true, scan);
    write(shared / "pack.zip", zip_of("in/nested.bin"));
    EXPECT(status(1, 1), "packed", scan);
    write(shared / "broken.zip", "no zip at all");
    write(shared / "nested.bin", "n");
    EXPECT(data_of("bios", ask)["groups"][1]["files"][1]["misplaced"], true, scan);
    write(shared / "core.bin", "c");
    EXPECT(data_of("bios", ask)["groups"][1]["files"][2]["misplaced"], false, scan);
    write(shared / "DUMP-1.ROM", "x");
    scan = data_of("bios", ask);
    EXPECT(scan["ready"], true, scan);
    EXPECT(scan["groups"][2]["files"][1]["name"], "DUMP-1.ROM", scan);

    // Repair copies good files to the folder RetroArch's own config names.
    json repair = data_of("bios.repair", ask);
    EXPECT(repair["target"], own.string(), repair);
    assert(!fs::exists(own));
    json real = ask;
    real["dry_run"] = false;
    repair = data_of("bios.repair", real);
    EXPECT(repair["copied"].size(), 4, repair);
    assert(fs::exists(own / "known.bin") && fs::exists(own / "dc" / "nested.bin") && !fs::exists(own / "sized.bin"));
    assert(fs::exists(own / "pcsx2" / "bios" / "core.bin"));
    EXPECT(data_of("bios.repair", real)["copied"].size(), 0, repair);

    // Firmware that is many files: whole only with enough of them, installed
    // once under the names the emulator uses, and never over another version.
    {
        const json ask_fw = {{"platform", "f"}, {"emulator", "fw"}, {"dry_run", false}};
        const auto row = [&] { return data_of("bios", ask_fw)["groups"][0]["files"][0]; };
        const fs::path from = home / "EmuLibrary" / "bios" / "f", to = home / "fw" / "registered";
        EXPECT(row()["status"], "missing", nullptr);
        write(from / "a1.nca", "a");
        EXPECT(row()["status"], "incomplete", nullptr);
        EXPECT(data_of("bios.repair", ask_fw)["copied"].size(), 0, nullptr);
        write(from / "B2.cnmt.nca", "b");
        write(from / "prod.keys", "k");
        EXPECT(row()["status"], "present_unverified", nullptr);
        EXPECT(data_of("bios", ask_fw)["ready"], true, nullptr);
        json done = data_of("bios.repair", ask_fw);
        EXPECT(done["copied"].size(), 1, done);
        EXPECT(done["copied"][0]["files"], 2, done);
        assert(fs::is_regular_file(to / "a1.nca" / "00") && fs::is_regular_file(to / "B2.nca" / "00"));
        EXPECT(std::distance(fs::directory_iterator(to), fs::directory_iterator()), 2, done);
        EXPECT(row()["path"], to.string(), nullptr);
        write(from / "c3.nca", "newer");
        EXPECT(data_of("bios.repair", ask_fw)["copied"].size(), 0, nullptr);
        assert(!fs::exists(to / "c3.nca"));
    }

    // RetroArch without a core only looks ready.
    json mapping = data_of("platform_mapping", ask);
    EXPECT(mapping["platform"], "p", mapping);
    EXPECT(mapping["emulator_choice"], "retroarch", mapping);
    EXPECT(mapping["core_ready"], false, mapping);
    EXPECT(mapping["core_missing"], json::array({"best", "second"}), mapping);
    EXPECT(mapping["states_root"], (home / "default" / "states").string(), mapping);
    EXPECT(data_of("platform_mapping", {{"platform", "p"}})["launcher"], "other", mapping);
#if defined(_WIN32)
    const std::string suffix = "_libretro.dll";
#elif defined(__APPLE__)
    const std::string suffix = "_libretro.dylib";
#else
    const std::string suffix = "_libretro.so";
#endif
    write(cores / ("second" + suffix), "core");
    EXPECT(data_of("platform_mapping", ask)["core"], "second", mapping);
    json wanted = {{"platform", "p"}, {"core", "best"}};
    EXPECT(code_of("core.install", {{"platform", "p"}, {"core", "../x"}}), "CORE_NAME_INVALID", nullptr);
    EXPECT(code_of("core.install", {{"platform", "p"}, {"core", "nope"}}), "CORE_NOT_PREFERRED", nullptr);
    EXPECT(code_of("core.install", {{"platform", "p"}, {"core", "second"}}), "CORE_ALREADY_INSTALLED", nullptr);
    const json planned = data_of("core.install", wanted);
    EXPECT(planned["path"], (cores / ("best" + suffix)).string(), nullptr);
#if defined(__APPLE__)
    assert(planned["source"].get<std::string>().find("/nightly/apple/osx/") != std::string::npos);
#endif
    assert(!fs::exists(cores / ("best" + suffix)));
    EXPECT(code_of("core.uninstall", wanted), "CORE_NOT_INSTALLED", nullptr);
    wanted = {{"platform", "p"}, {"core", "second"}, {"dry_run", false}};
    EXPECT(data_of("core.uninstall", wanted)["removed"], true, nullptr);
    assert(!fs::exists(cores / ("second" + suffix)));
#endif
    emulibrary_destroy(h);

#if !defined(__ANDROID__)
#  if !defined(_WIN32)
    // Debian's core folder exists but only root writes there: a download goes
    // to the person's own folder, which RetroArch may not have made yet.
    if (geteuid() != 0) {
        const fs::path shared = home / "shared-cores";
        fs::create_directories(shared);
        fs::permissions(shared, fs::perms::owner_read | fs::perms::owner_exec);
        const json launch = {{"core", {{"required", true}, {"dirs", {"{home}/new/cores", "{home}/shared-cores"}}, {"platform_cores", {{"p", {"best"}}}}}}};
        write(data / "launch.json", json{{"emulators", {{"retroarch", {{"linux", launch}, {"macos", launch}}}}}}.dump());
        h = emulibrary_create(json{{"home", home.string()}, {"data_dir", data.string()}, {"state_dir", (base / "state").string()}}.dump().c_str());
        const json planned = reply(h, "core.install", {{"platform", "p"}, {"core", "best"}});
        EXPECT(fs::path(planned["data"]["path"].get<std::string>()).parent_path().string(), (home / "new" / "cores").string(), planned);
        emulibrary_destroy(h);
        fs::permissions(shared, fs::perms::owner_all);
    }
#  endif

    // Raspberry Pi OS 12 has glibc 2.36; the buildbot's ARM cores ask for 2.38.
    const std::string needs_238("\x7f" "ELF\0GLIBC_2.17\0GLIBC_2.38\0GLIBC_2.4\0GLIBC_PRIVATE\0", 55);
    EXPECT(emulib::newer_glibc(needs_238, "2.36"), "2.38", nullptr);
    EXPECT(emulib::newer_glibc(needs_238, "2.38"), "", nullptr);
    EXPECT(emulib::newer_glibc("no versions here", "2.36"), "", nullptr);

    // One real core from the buildbot, when asked to.
    if (std::getenv("EMULIBRARY_TEST_REAL_CORE")) {
        // The test catalogue prefers "best"; ask for one that exists instead.
        const json launch = {{"core", {{"required", true}, {"dirs", {"{home}/ra/cores"}}, {"platform_cores", {{"p", {"gambatte"}}}}}}};
        write(data / "launch.json", json{{"emulators", {{"retroarch", {{"linux", launch}, {"windows", launch}, {"macos", launch}}}}}}.dump());
        h = emulibrary_create(json{{"home", home.string()}, {"data_dir", data.string()}, {"state_dir", (base / "state").string()}}.dump().c_str());
        const json got = reply(h, "core.install", {{"platform", "p"}, {"core", "gambatte"}, {"dry_run", false}});
        std::cout << "real core: " << got << "\n";
        EXPECT(got["ok"], true, got);
        EXPECT(std::distance(fs::directory_iterator(cores), fs::directory_iterator()), 1, got);
        assert(fs::file_size(cores / ("gambatte" + suffix)) > 100000);
        emulibrary_destroy(h);
    }
#endif
    fs::remove_all(base);
    return 0;
}
