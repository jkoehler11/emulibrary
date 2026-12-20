// Emulator settings files: curated configs, first-run settings, and the
// RetroAchievements account.

#include "emulibrary/emulibrary.h"
#include "hash.hpp"
#include "nlohmann/json.hpp"
#include "tokenbox.hpp"

#include <cassert>
#include <cstdlib>
#include <filesystem>
#include <fstream>
#include <iostream>
#include <sstream>
#include <string>

namespace fs = std::filesystem;
using nlohmann::json;

namespace {

void write(const fs::path &path, const std::string &text) {
    fs::create_directories(path.parent_path());
    std::ofstream(path, std::ios::binary) << text;
}

std::string slurp(const fs::path &path) {
    std::ifstream file(path, std::ios::binary);
    std::ostringstream out;
    out << file.rdbuf();
    return out.str();
}

std::string bytes(const std::string &hex) {
    std::string out;
    for (size_t i = 0; i < hex.size(); i += 2) out.push_back(static_cast<char>(std::stoi(hex.substr(i, 2), nullptr, 16)));
    return out;
}

void expect(const json &actual, const json &wanted, const json &whole, int line) {
    if (actual == wanted) return;
    std::cerr << "test_settings.cpp:" << line << ": got " << actual << ", wanted " << wanted << "\nin " << whole.dump(1) << "\n";
    std::abort();
}
#define EXPECT(actual, wanted, whole) expect((actual), (wanted), (whole), __LINE__)

}  // namespace

int settings_tests(const std::string &root) {
    // Published values: FIPS-197 appendix B, FIPS 180-2, RFC 1321.
    assert(emulib::aes128_encrypt(bytes("2b7e151628aed2a6abf7158809cf4f3c"), bytes("3243f6a8885a308d313198a2e0370734")) ==
           bytes("3925841d02dc09fbdc118597196a0b32"));
    assert(emulib::sha256_text("abc") == "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad");
    std::istringstream long_text("12345678901234567890123456789012345678901234567890123456789012345678901234567890");
    assert(emulib::md5_stream(long_text) == "57edf4a22be3c955ac49da2e2107b67a");
    // What the Python core, checked against DuckStation's source, writes.
    EXPECT(emulib::duckstation_token("tok123", "Some User", "0123456789abcdef\n"), "oroElNBHB6VIkcEGPvdaGw==", nullptr);

#if !defined(__ANDROID__)
    const fs::path base = fs::absolute(fs::path(root)) / "settings-tests";
    fs::remove_all(base);
    const fs::path home = base / "home", data = base / "data", ini = home / "emu" / "emu.ini", cfg = home / "flat" / "flat.cfg";
    const auto paths = [](const std::string &path) { return json{{"linux-native", path}, {"windows", path}, {"macos", path}}; };
    const auto emulator = [&](const std::string &id, const std::string &format, const std::string &path, const json &spec) {
        return json{{"id", id}, {"name", id}, {"platforms", {"p"}}, {"binaries", json::array()}, {"install_methods", json::array()},
                    {"config_targets", json::array({{{"id", "main"}, {"format", format}, {"paths", paths(path)}}})}, {"retroachievements", spec}};
    };
    const json fields = {{"username", "User"}, {"token", "Token"}, {"enabled", "Enabled"}, {"hardcore", "Hard"}};
    write(data / "catalog.json", json{{"platforms", {{{"id", "p"}, {"name", "P"}}}}, {"emulators", {
        emulator("emu", "ini", "{home}/emu/emu.ini", {{"target", "main"}, {"section", "Ach"}, {"fields", fields}, {"token_store", {{"file", "token.dat"}}}}),
        emulator("flat", "cfg", "{home}/flat/flat.cfg", {{"target", "main"}, {"fields", fields}, {"cores", {{"p", {"good"}}}}}),
        emulator("data", "json", "{home}/data/data.json", {{"supported", false}, {"reason", "It has none."}})}}}.dump());
    const auto config = [](const std::string &slug, const json &tags, const json &settings) {
        return json{{"id", slug}, {"slug", slug}, {"emulator", "emu"}, {"tags", tags}, {"settings", {{"files", json::array({{{"target", "main"}, {"settings", settings}}})}}}};
    };
    json foreign = config("foreign", json::array(), {{"A", {{"k", "v"}}}});
    foreign["os"] = {{"families", {"amiga"}}};
    write(data / "configs.json", json{{"configs", {foreign,
        config("first", {"first-run"}, {{"UI", {{"SetupWizardIncomplete", "false"}}}, {"GS", {{"scale", "3"}, {"vsync", "1"}}}})}}}.dump());
    EmuLibraryHandle *h = emulibrary_create(json{{"home", home.string()}, {"data_dir", data.string()}, {"state_dir", (base / "state").string()}}.dump().c_str());
    assert(h);
    const auto reply = [&](const std::string &method, const json &payload) {
        char *raw = emulibrary_call(h, method.c_str(), payload.dump().c_str());
        const json out = json::parse(raw);
        emulibrary_free_string(raw);
        return out;
    };
    const auto data_of = [&](const std::string &method, const json &payload) {
        const json out = reply(method, payload);
        EXPECT(out["ok"], true, out);
        return out["data"];
    };
    const auto code_of = [&](const std::string &method, const json &payload) { return reply(method, payload)["error"]["code"]; };

    // Only the asked keys change: comments, order and line ends stay.
    write(ini, "; mine\r\n[A]\r\nkeep = 1\r\n\r\n[B]\r\nk = old\r\n");
    json set = {{"emulator", "emu"}, {"target", "main"}, {"settings", {{"A", {{"new", true}}}, {"B", {{"k", "x"}}}}}};
    EXPECT(data_of("config.apply", set)["files"][0]["action"], "would_write", nullptr);
    assert(slurp(ini).find("new") == std::string::npos);
    set["dry_run"] = false;
    json done = data_of("config.apply", set);
    EXPECT(slurp(ini), "; mine\r\n[A]\r\nkeep = 1\r\nnew = True\r\n\r\n[B]\r\nk = x\r\n", done);
    EXPECT(slurp(done["files"][0]["backup"]["path"].get<std::string>()), "; mine\r\n[A]\r\nkeep = 1\r\n\r\n[B]\r\nk = old\r\n", done);
    EXPECT(data_of("config.apply", set)["files"][0]["action"], "unchanged", done);
    EXPECT(code_of("config.apply", {{"slug", "foreign"}, {"dry_run", false}}), "CONFIG_OS_MISMATCH", nullptr);
    EXPECT(data_of("config.render", {{"slug", "foreign"}})["applicable_on_this_host"], false, nullptr);

    // JSON keeps what it had, and an unreadable file is not replaced.
    const fs::path file = home / "data" / "data.json";
    json tree = {{"emulator", "data"}, {"target", "main"}, {"settings", {{"a", {{"b", 2}}}}}, {"dry_run", false}};
    write(file, "{\"a\":{\"c\":1}}");
    data_of("config.apply", tree);
    EXPECT(json::parse(slurp(file)), json::parse("{\"a\":{\"c\":1,\"b\":2}}"), nullptr);
    write(file, "{broken");
    EXPECT(data_of("config.apply", tree)["ok"], false, nullptr);
    assert(slurp(file) == "{broken");

    // First run: finish the wizard, fill gaps, and leave a person's choices.
    write(ini, "[UI]\nSetupWizardIncomplete = true\n[GS]\nscale = 6\n");
    const json first = {{"emulator", "emu"}, {"dry_run", false}};
    EXPECT(data_of("config.first_run", first)["applied"], true, nullptr);
    EXPECT(slurp(ini), "[UI]\nSetupWizardIncomplete = false\n[GS]\nscale = 6\nvsync = 1\n", nullptr);
    EXPECT(data_of("config.first_run", first)["applied"], false, nullptr);
    EXPECT(data_of("config.first_run", {{"emulator", "flat"}, {"dry_run", false}})["applied"], false, nullptr);

    // The account: in the settings, and the token in its own private file.
    write(ini, "[Ach]\nOther = 1\n");
    json login = {{"emulator", "emu"}, {"username", "me"}, {"token", "s3cret"}, {"hardcore", true}};
    EXPECT(data_of("cheevos.login", login)["action"], "would_write", nullptr);
    login["dry_run"] = false;
    done = data_of("cheevos.login", login);
    EXPECT(slurp(ini), "[Ach]\nOther = 1\nEnabled = True\nUser = me\nToken = s3cret\nHard = True\n", done);
    EXPECT(slurp(home / "emu" / "token.dat"), "s3cret", done);
    assert(done.dump().find("s3cret") == std::string::npos);
#if !defined(_WIN32)
    assert((fs::status(home / "emu" / "token.dat").permissions() & fs::perms::others_read) == fs::perms::none);
#endif
    data_of("cheevos.logout", {{"emulator", "emu"}, {"dry_run", false}});
    EXPECT(slurp(ini), "[Ach]\nOther = 1\nEnabled = False\nUser = \nToken = \nHard = False\n", nullptr);
    assert(!fs::exists(home / "emu" / "token.dat"));
    login["emulator"] = "flat";
    data_of("cheevos.login", login);
    EXPECT(slurp(cfg), "Enabled = true\nUser = \"me\"\nToken = \"s3cret\"\nHard = true\n", nullptr);
    EXPECT(code_of("cheevos.login", {{"emulator", "data"}, {"username", "a"}, {"token", "b"}}), "CHEEVOS_UNSUPPORTED", nullptr);
    EXPECT(code_of("cheevos.login", {{"username", "a\nb"}, {"token", "b"}}), "CHEEVOS_FIELD_INVALID", nullptr);
    EXPECT(code_of("cheevos.connect", {{"username", "a"}}), "CHEEVOS_FIELD_EMPTY", nullptr);
    EXPECT(data_of("cheevos.support", {{"emulator", "flat"}, {"platform", "p"}, {"core", "good"}})["supported"], true, nullptr);
    EXPECT(data_of("cheevos.support", {{"emulator", "flat"}, {"platform", "p"}, {"core", "bad"}})["supported"], false, nullptr);
    EXPECT(data_of("cheevos.support", {{"emulator", "data"}, {"platform", "p"}})["reason"], "It has none.", nullptr);
    EXPECT(data_of("cheevos.status", json::object())["count"], 0, nullptr);
    emulibrary_destroy(h);

    // Saves: an emulator's own folder setting, dates, checksums, folder sizes.
    const fs::path cards = home / "cards";
    json pcsx2 = emulator("pcsx2", "ini", "{home}/PCSX2/inis/PCSX2.ini", nullptr);
    pcsx2["config_targets"][0]["id"] = "pcsx2-ini";
    json folders = emulator("folders", "ini", "{home}/none.ini", nullptr);
    folders["locations"] = json::array({
        {{"id", "dirs"}, {"kind", "save"}, {"mode", "dir"}, {"format", "folder"}, {"depth", 2}, {"globs", {"savedata/*"}}, {"path", "{home}/ps"}},
        {{"id", "files"}, {"kind", "save"}, {"format", "auto"}, {"depth", 1}, {"globs", {"*.srm"}}, {"path", "{home}/files"}},
        {{"id", "gone"}, {"kind", "save"}, {"globs", {"*"}}, {"path", "{home}/gone"}},
        {{"id", "states"}, {"kind", "state"}, {"globs", {"*"}}, {"path", "{home}/files"}}});
    write(data / "catalog.json", json{{"platforms", {{{"id", "p"}, {"name", "P"}}}}, {"emulators", {pcsx2, folders}}}.dump());
    write(home / "PCSX2" / "inis" / "PCSX2.ini", "[Folders]\nMemoryCards = ../cards\n");
    write(cards / "Mcd001.ps2", "abc");
    write(home / "ps" / "savedata" / "BLUS30001" / "a", "12");
    write(home / "ps" / "savedata" / "BLUS30001" / "deep" / "b", "345");
    write(home / "files" / "Game (USA).srm", "abc");
    write(home / "files" / "one" / "Copy.srm", "abc");
    write(home / "files" / "one" / "two" / "TooDeep.srm", "abc");
    write(home / "files" / ".git" / "Tool.srm", "abc");
    h = emulibrary_create(json{{"home", home.string()}, {"data_dir", data.string()}, {"state_dir", (base / "state").string()}}.dump().c_str());
    assert(h);
    const json saves = data_of("saves", {{"platform", "p"}, {"checksum", true}, {"include_locations", true}});
    const auto save = [&](const std::string &name) {
        for (const auto &item : saves["saves"]) if (item["filename"] == name) return item;
        std::cerr << "no " << name << " in " << saves.dump(1) << "\n";
        std::abort();
    };
    EXPECT(saves["count"], 4, saves);
    const json card = save("Mcd001.ps2"), folder = save("BLUS30001"), first_copy = save("Game (USA).srm"), second_copy = save("Copy.srm");
    EXPECT(card["kind"], "memory_card", saves);
    EXPECT(card["sha256"], "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad", saves);
    assert(card["mtime"].get<std::string>().size() == 20 && card["mtime"].get<std::string>().back() == 'Z');
    EXPECT(folder["size_bytes"], 5, saves);
    EXPECT(folder["file_count"], 2, saves);
    EXPECT(folder["game_id"], "BLUS30001", saves);
    EXPECT(first_copy["rom_key"], "Game (USA)", saves);
    EXPECT(first_copy["format"], "sram", saves);
    EXPECT(second_copy["duplicate_of"], first_copy["id"], saves);
    EXPECT(saves["location_summary"]["total"], 4, saves);
    EXPECT(saves["location_summary"]["existing"], 3, saves);
    for (const auto &group : saves["by_emulator"]) {
        if (group["emulator"] == "folders") EXPECT(group["locations"][2]["reason"], "directory does not exist", saves);
    }
    EXPECT(data_of("saves", {{"platform", "p"}})["saves"][0]["sha256"], nullptr, nullptr);
    emulibrary_destroy(h);
    fs::remove_all(base);
#else
    (void)root;
#endif
    return 0;
}
