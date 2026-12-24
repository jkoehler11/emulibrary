#include "emulibrary/emulibrary.h"
#include "nlohmann/json.hpp"

#include <cassert>
#include <cstdlib>
#include <cstring>
#include <filesystem>
#include <fstream>
#include <iostream>
#include <map>
#include <set>
#include <string>
#if !defined(_WIN32)
#include <unistd.h>
#endif

int install_tests(const std::string &self, const std::string &root);
int bios_tests(const std::string &root);
int settings_tests(const std::string &root);
int fake_program(int argc, char **argv);

static std::string call(EmuLibraryHandle* h, const char* method, const char* payload = "{}") {
    char* raw = emulibrary_call(h, method, payload);
    assert(raw != nullptr);
    std::string result(raw);
    emulibrary_free_string(raw);
    return result;
}

static bool has(const std::string &text, const std::string &needle) {
    return text.find(needle) != std::string::npos;
}

static void put(const std::string &path, const std::string &body) {
    std::filesystem::create_directories(std::filesystem::path(path).parent_path());
    std::ofstream file(path, std::ios::binary);
    file << body;
}

#if !defined(_WIN32) && !defined(__APPLE__)
// Android, by API level. On Linux EMULIBRARY_ANDROID_SDK stands in for a
// device; on an Android emulator the same checks run against the real system
// properties first, then the per-version matrix through the same hook.
static nlohmann::json data_of(EmuLibraryHandle *h, const char *method, const char *payload = "{}") {
    const std::string raw = call(h, method, payload);
    const nlohmann::json reply = nlohmann::json::parse(raw);
    if (!reply.value("ok", false)) {
        std::cerr << method << " failed: " << raw << "\n";
        std::abort();
    }
    return reply["data"];
}

// Google TV: which box it is, and what a 32-bit one without a browser can install.
static void android_tv_tests(const std::string &config) {
    using nlohmann::json;
    const auto on = [&](const char *abis, const char *tv, const char *device) {
        setenv("EMULIBRARY_ANDROID_SDK", "34:14", 1);
        setenv("EMULIBRARY_ANDROID_PACKAGES", "", 1);
        setenv("EMULIBRARY_ANDROID_ABIS", abis, 1);
        setenv("EMULIBRARY_ANDROID_TV", tv, 1);
        setenv("EMULIBRARY_ANDROID_DEVICE", device, 1);
        EmuLibraryHandle *h = emulibrary_create(config.c_str());
        assert(h != nullptr);
        return h;
    };
    const auto row_of = [](const json &data, const std::string &id) {
        for (const auto &row : data["emulators"]) if (row["id"] == id) return row;
        return json();
    };
    const auto method_of = [](const json &row, const std::string &id) {
        for (const auto &method : row["install_methods"]) if (method["id"] == id) return method;
        return json();
    };
    {
        EmuLibraryHandle *h = on("armeabi-v7a,armeabi", "tv", "kirkwood");
        const json status = data_of(h, "status");
        assert(status["os"]["tv"] == true && status["os"]["abis"][0] == "armeabi-v7a");
        assert(status["device"]["id"] == "google-tv-streamer" && status["device"]["confidence"] == "high");
        const json all = data_of(h, "emulators");
        for (const char *id : {"dolphin", "cemu", "armsx2", "mame4droid"}) {
            const json row = row_of(all, id);
            assert(row["runs_here"] == false && row["install_state"] == "unsupported_cpu");
            for (const auto &method : row["install_methods"]) assert(method["applicable"] == false);
        }
        const json website = method_of(row_of(all, "retroarch"), "android-website");
        assert(website["apk"]["package"] == "com.retroarch.ra32" && website["needs_browser"] == false);
        assert(row_of(all, "ppsspp")["runs_here"] == true);
        // A game that no 32-bit emulator plays says why.
        const json gc = data_of(h, "launch_plan", "{\"platform\":\"gc\",\"rom_path\":\"/sdcard/a.iso\"}");
        assert(gc["available"] == false && gc["reason"] == "NO_EMULATOR");
        assert(has(gc["message"].get<std::string>(), "armeabi-v7a"));
        assert(data_of(h, "platform_mapping", "{\"platform\":\"gc\"}")["emulators"].empty());
        const json snes = data_of(h, "platform_mapping", "{\"platform\":\"snes\"}");
        assert(snes["launcher"] == "retroarch" && snes["launcher_ready"] == false);
        // Installed while the app runs: the next answer knows it, and removal too.
        data_of(h, "android.cores", "{\"packages\":{},\"installed\":[\"com.retroarch.ra32\"]}");
        assert(data_of(h, "platform_mapping", "{\"platform\":\"snes\"}")["launcher_ready"] == true);
        data_of(h, "android.cores", "{\"packages\":{}}");                  // not said: as it was
        assert(data_of(h, "platform_mapping", "{\"platform\":\"snes\"}")["launcher_ready"] == true);
        data_of(h, "android.cores", "{\"packages\":{},\"installed\":[]}");
        assert(data_of(h, "platform_mapping", "{\"platform\":\"snes\"}")["launcher_ready"] == false);
        emulibrary_destroy(h);
    }
    {
        // Another box, 64-bit: its own Android decides, not a list of names.
        EmuLibraryHandle *h = on("arm64-v8a,armeabi-v7a", "1", "songshan");
        assert(data_of(h, "status")["device"]["id"] == "google-tv");
        const json all = data_of(h, "emulators");
        assert(method_of(row_of(all, "retroarch"), "android-website")["apk"]["package"] == "com.retroarch.aarch64");
        assert(method_of(row_of(all, "armsx2"), "android").is_null());     // not on Google Play for TVs
        assert(method_of(row_of(all, "armsx2"), "android-github")["apk"]["repo"] == "ARMSX2/ARMSX2");
        assert(method_of(row_of(all, "eden"), "android")["needs_browser"] == true);
        emulibrary_destroy(h);
    }
    {
        EmuLibraryHandle *h = on("arm64-v8a,armeabi-v7a", "0", "akita");   // a phone is as it was
        assert(data_of(h, "status")["device"]["id"] == "android-device");
        const json all = data_of(h, "emulators");
        assert(!method_of(row_of(all, "armsx2"), "android").is_null());
        assert(method_of(row_of(all, "eden"), "android")["needs_browser"] == false);
        emulibrary_destroy(h);
    }
    for (const char *name : {"EMULIBRARY_ANDROID_SDK", "EMULIBRARY_ANDROID_PACKAGES", "EMULIBRARY_ANDROID_ABIS",
                             "EMULIBRARY_ANDROID_TV", "EMULIBRARY_ANDROID_DEVICE"}) unsetenv(name);
}

static void android_tests(const std::string &home, const std::string &config) {
    using nlohmann::json;
    const std::string storage = home + "/storage";
    setenv("EXTERNAL_STORAGE", storage.c_str(), 1);
    setenv("EMULIBRARY_ANDROID_PACKAGES", "com.retroarch.aarch64,org.ppsspp.ppsspp,org.dolphinemu.dolphinemu,com.armsx2,xyz.aethersx2.android", 1);
    // A 64-bit phone, whatever this really runs on: the emulators CI boots are x86_64.
    setenv("EMULIBRARY_ANDROID_ABIS", "arm64-v8a,armeabi-v7a", 1);
    setenv("EMULIBRARY_ANDROID_TV", "0", 1);
    put(storage + "/RetroArch/saves/Shared (USA).srm", "save");
    put(storage + "/Android/media/com.retroarch.aarch64/RetroArch/saves/Media (USA).srm", "save");
    put(storage + "/dolphin-emu/GC/MemoryCardA.USA.raw", "card");
    put(storage + "/Android/data/org.dolphinemu.dolphinemu/files/GC/MemoryCardB.USA.raw", "card");

    auto open = [&](const char *sdk) {
        if (sdk) setenv("EMULIBRARY_ANDROID_SDK", sdk, 1); else unsetenv("EMULIBRARY_ANDROID_SDK");
        EmuLibraryHandle *h = emulibrary_create(config.c_str());
        assert(h != nullptr);
        return h;
    };
#if defined(__ANDROID__)
    {
        // The real device: system properties, and the real package manager.
        unsetenv("EMULIBRARY_ANDROID_PACKAGES");
        unsetenv("EMULIBRARY_ANDROID_ABIS");
        // As the package manager says it: an emulated TV has no "tv" in
        // ro.build.characteristics.
        const char *tv = std::getenv("EMULIBRARY_TEST_TV");
        if (tv && *tv) setenv("EMULIBRARY_ANDROID_TV", tv, 1); else unsetenv("EMULIBRARY_ANDROID_TV");
        EmuLibraryHandle *h = open(nullptr);
        const json status = data_of(h, "status");
        assert(status["os"]["family"] == "android");
        assert(status["os"]["api_level"].get<int>() >= 26);
        assert(status["os"]["source"] == "system properties");
        bool settings = false;
        for (const auto &package : status["android"]["packages"]) {
            // A TV has its own settings app.
            if (package == "com.android.settings" || package == "com.android.tv.settings") settings = true;
        }
        assert(settings);
        assert(!status["os"]["abis"].empty());
        if (tv && *tv) assert(status["os"]["tv"] == (std::string(tv) == "1"));
        std::cout << "device: " << status["os"].dump() << " " << status["device"].dump() << "\n";
        emulibrary_destroy(h);
        setenv("EMULIBRARY_ANDROID_ABIS", "arm64-v8a,armeabi-v7a", 1);
        setenv("EMULIBRARY_ANDROID_TV", "0", 1);
        setenv("EMULIBRARY_ANDROID_PACKAGES", "com.retroarch.aarch64,org.ppsspp.ppsspp,org.dolphinemu.dolphinemu,com.armsx2,xyz.aethersx2.android", 1);
    }
#endif
    {
        EmuLibraryHandle *h = open("29:10");
        const std::string status = call(h, "status");
        assert(has(status, "\"canonical\":\"android/android/10\""));
        assert(has(status, "\"api_level\":29"));
        assert(!has(status, "flatpak is not installed"));
        const std::string snes = call(h, "saves", "{\"platform\":\"snes\",\"emulator\":\"retroarch\"}");
        assert(has(snes, "RetroArch/saves/Shared (USA).srm"));
        assert(!has(snes, "Media (USA).srm"));               // media folder is Android 11+
        const std::string gc = call(h, "saves", "{\"platform\":\"gc\",\"emulator\":\"dolphin\"}");
        assert(has(gc, "dolphin-emu/GC/MemoryCardA.USA.raw"));
        assert(has(gc, "MemoryCardB.USA.raw"));              // Android/data still readable on 10
        emulibrary_destroy(h);
    }
    {
        EmuLibraryHandle *h = open("34");
        const json status = data_of(h, "status");
        assert(status["os"]["version"] == "14");
        assert(status["os"]["pretty"] == "Android 14 (API 34)");
        const std::string snes = call(h, "saves", "{\"platform\":\"snes\",\"emulator\":\"retroarch\"}");
        assert(has(snes, "Shared (USA).srm") && has(snes, "Media (USA).srm"));
        const json gc = data_of(h, "saves", "{\"platform\":\"gc\",\"emulator\":\"dolphin\"}");
        assert(gc["count"] == 0);                             // legacy unused, Android/data private
        assert(gc["location_summary"]["android_private"].get<int>() > 0);

        const json emulators = data_of(h, "emulators", "{\"platform\":\"nes\"}");
        bool retroarch = false;
        for (const auto &item : emulators["emulators"]) {
            if (item["id"] == "retroarch") {
                retroarch = item["installed"].get<bool>();
                assert(item["preferred_variant"] == "android:com.retroarch.aarch64");
            }
        }
        assert(retroarch);

        const json plan = data_of(h, "launch_plan",
            "{\"platform\":\"nes\",\"emulator\":\"retroarch\",\"rom_path\":\"/storage/emulated/0/ROMs/Game.nes\"}");
        assert(plan["available"] == true);
        assert(plan["intent"]["component"] == "com.retroarch.aarch64/com.retroarch.browser.retroactivity.RetroActivityFuture");
        assert(plan["intent"]["extras"]["LIBRETRO"] == "/data/data/com.retroarch.aarch64/cores/fceumm_libretro_android.so");
        assert(plan["intent"]["extras"]["CONFIGFILE"] == storage + "/Android/data/com.retroarch.aarch64/files/retroarch.cfg");
        assert(plan["intent"]["flags"] == json::array({"ACTIVITY_CLEAR_TASK"}));
        assert(plan["command"][0] == "am" && plan["command"][3] == plan["intent"]["component"]);

        const json refused = data_of(h, "launch_plan",
            "{\"platform\":\"psp\",\"emulator\":\"ppsspp\",\"rom_path\":\"/sdcard/Game.iso\"}");
        assert(refused["reason"] == "ROM_URI_REQUIRED");
        const json psp = data_of(h, "launch_plan",
            "{\"platform\":\"psp\",\"emulator\":\"ppsspp\",\"rom_path\":\"/sdcard/Game.iso\","
            "\"rom_uri\":\"content://com.android.externalstorage.documents/document/primary%3AGame.iso\"}");
        assert(psp["intent"]["action"] == "android.intent.action.VIEW");
        assert(psp["intent"]["data"] == "content://com.android.externalstorage.documents/document/primary%3AGame.iso");

        const json ps2 = data_of(h, "launch_plan",
            "{\"platform\":\"ps2\",\"emulator\":\"pcsx2\",\"rom_path\":\"/sdcard/Game.iso\"}");
        assert(ps2["reason"] == "LAUNCH_NOT_SUPPORTED");     // no desktop argv on Android
        // PS2 on Android: ARMSX2, then NetherSX2.  RetroArch has no PS2 core
        // there, so it is not offered for PS2 at all.
        std::vector<std::string> ps2_ids;
        const json ps2_rows = data_of(h, "emulators", "{\"platform\":\"ps2\"}");
        for (const auto &row : ps2_rows["emulators"]) ps2_ids.push_back(row["id"]);
        assert((ps2_ids == std::vector<std::string>{"armsx2", "nethersx2"}));
        const std::string uri = "content://com.android.externalstorage.documents/document/primary%3AGame.iso";
        const json armsx2 = data_of(h, "launch_plan",
            (std::string("{\"platform\":\"ps2\",\"emulator\":\"armsx2\",\"rom_path\":\"/sdcard/Game.iso\",\"rom_uri\":\"") + uri + "\"}").c_str());
        assert(armsx2["intent"]["component"] == "com.armsx2/com.armsx2.MainActivity");
        assert(armsx2["intent"]["action"] == "android.intent.action.VIEW" && armsx2["intent"]["data"] == uri);
        const json nether = data_of(h, "launch_plan",
            (std::string("{\"platform\":\"ps2\",\"emulator\":\"nethersx2\",\"rom_path\":\"/sdcard/Game.iso\",\"rom_uri\":\"") + uri + "\"}").c_str());
        assert(nether["intent"]["component"] == "xyz.aethersx2.android/xyz.aethersx2.android.EmulationActivity");
        assert(nether["intent"]["extras"]["bootPath"] == uri);
        const json no_core = data_of(h, "platform_mapping", "{\"platform\":\"ps2\"}");
        for (const auto &row : no_core["emulators"]) assert(row["id"] != "retroarch");
        emulibrary_destroy(h);
    }
    {
        // A new phone: every platform is offered an emulator with an Android
        // install page, and with that build installed the game starts.
        EmuLibraryHandle *h = open("37:17");
        const std::string given = getenv("EMULIBRARY_ANDROID_PACKAGES");
        const json catalog = data_of(h, "catalog");
        std::map<std::string, std::string> offered;  // platform -> package to install
        setenv("EMULIBRARY_ANDROID_PACKAGES", "", 1);
        emulibrary_destroy(h);
        h = open("37:17");
        for (const auto &platform : catalog["platforms"]) {
            const std::string id = platform["id"];
            const json mapping = data_of(h, "platform_mapping", json{{"platform", id}}.dump().c_str());
            if (id == "ps5" || id == "type-x" || id == "solarus") { assert(mapping["emulators"].empty()); continue; }
            const json row = mapping["emulator"];
            json packages;
            for (const auto &method : row["install_methods"]) {
                if (method["applicable"] != true || !packages.is_null()) continue;
                assert(method["source"].get<std::string>().rfind("https://", 0) == 0);
                if (method.contains("android_packages")) packages = method["android_packages"];
                else for (const auto &item : catalog["emulators"]) if (item["id"] == row["id"]) packages = item["android_packages"];
            }
            if (packages.is_null() || packages.empty()) std::cerr << id << ": no way to install " << row["id"] << "\n";
            assert(!packages.is_null() && !packages.empty());
            offered[id] = row["id"].get<std::string>() + "|" + packages.front().get<std::string>();
        }
        assert(offered["psx"] == "retroarch|com.retroarch");
        assert(offered["vectrex"] == "retroarch|com.retroarch.aarch64");   // no core in the store build
        assert(offered["snes"] == "retroarch|com.retroarch");             // Snes9x has no Android version
        emulibrary_destroy(h);
        std::set<std::string> builds;
        for (const auto &[id, value] : offered) builds.insert(value.substr(value.find('|') + 1));
        for (const auto &build : builds) {
            setenv("EMULIBRARY_ANDROID_PACKAGES", build.c_str(), 1);
            h = open("37:17");
            for (const auto &[id, value] : offered) {
                if (value.substr(value.find('|') + 1) != build) continue;
                const json mapping = data_of(h, "platform_mapping", json{{"platform", id}}.dump().c_str());
                assert(mapping["launcher"] == value.substr(0, value.find('|')) && mapping["launcher_ready"] == true);
                const json plan = data_of(h, "launch_plan", json{{"platform", id}, {"emulator", mapping["launcher"]},
                    {"rom_path", storage + "/RomMArcade/roms/x/Game.bin"}, {"rom_uri", "content://x/Game.bin"}}.dump().c_str());
                if (plan["available"] != true) std::cerr << id << ": " << plan.dump() << "\n";
                assert(plan["available"] == true && plan["package"] == build);
            }
            emulibrary_destroy(h);
        }

        // BIOS files go to the folder the installed build reads, in the core's
        // own subfolder, and never to the front end's private storage.
        const std::string library = storage + "/RomMArcade";
        put(library + "/bios/naomi/naomi.zip", "zip");
        put(library + "/bios/pc-9800-series/bios.rom", "rom");
        put(library + "/bios/psx/scph5501.bin", std::string(524288, 'x'));
        const auto repair = [&](const char *packages, const char *platform, const char *emulator) {
            setenv("EMULIBRARY_ANDROID_PACKAGES", packages, 1);
            EmuLibraryHandle *phone = open("37:17");
            data_of(phone, "layout.set", json{{"preset", "custom"}, {"root", library}}.dump().c_str());
            const json out = data_of(phone, "bios.repair", json{{"platform", platform}, {"emulator", emulator}, {"dry_run", false}}.dump().c_str());
            emulibrary_destroy(phone);
            return out;
        };
        const std::string media = storage + "/Android/media/com.retroarch/RetroArch/system";
        std::filesystem::remove_all(storage + "/Android/media/com.retroarch/RetroArch/system");
        assert(repair("com.retroarch", "naomi", "retroarch")["target"] == media);
        assert(std::filesystem::exists(media + "/dc/naomi.zip"));
        // retroarch.com's build uses the shared RetroArch folder on every Android.
        const std::string site = storage + "/RetroArch/system";
        repair("com.retroarch.aarch64", "pc-9800-series", "retroarch");
        assert(std::filesystem::exists(site + "/np2kai/bios.rom"));
        const json closed = repair("com.github.stenzek.duckstation", "psx", "duckstation");
        assert(closed["manual"] == true && closed["target"] == "" && closed["copied"].empty());
        assert(has(closed["setup"][0], "RomMArcade/bios/psx"));

        // A setup step names the file its own platform needs, and no other's.
        setenv("EMULIBRARY_ANDROID_PACKAGES", "com.seleuco.mame4d2024", 1);
        h = open("37:17");
        const json gamate = data_of(h, "platform_mapping", "{\"platform\":\"gamate\"}")["emulator"];
        assert(gamate["id"] == "mame4droid" && gamate["setup"].size() == 2 && has(gamate["setup"][1], "gamate.zip"));
        assert(data_of(h, "platform_mapping", "{\"platform\":\"casio-pv-1000\"}")["emulator"]["setup"].size() == 1);
        emulibrary_destroy(h);

        // Flycast plays none of the Arcade platform's MAME sets: installed
        // beside RetroArch, or without it, it is used only when chosen.
        const auto arcade = [&](const char *packages, const char *chosen) {
            setenv("EMULIBRARY_ANDROID_PACKAGES", packages, 1);
            EmuLibraryHandle *phone = open("37:17");
            data_of(phone, "android.cores", json{{"packages", {{"com.retroarch", {{"store", true}, {"cores", json::array()}}}}}}.dump().c_str());
            const json out = data_of(phone, "platform_mapping", json{{"platform", "arcade"}, {"emulator", chosen}}.dump().c_str());
            const json plan = data_of(phone, "launch_plan", json{{"platform", "arcade"}, {"emulator", chosen}, {"rom_path", "/s/pacman.zip"}}.dump().c_str());
            assert(plan["emulator"] == out["launcher"]);
            emulibrary_destroy(phone);
            return out["launcher"].get<std::string>();
        };
        assert(arcade("com.flycast.emulator,com.retroarch", "") == "retroarch");      // its core still to come
        assert(arcade("com.flycast.emulator", "") == "retroarch");
        assert(arcade("com.flycast.emulator,com.seleuco.mame4d2024", "") == "mame4droid");
        assert(arcade("com.flycast.emulator,com.retroarch", "flycast") == "flycast");

        // What the front end knows of the store build's cores.
        setenv("EMULIBRARY_ANDROID_PACKAGES", "com.retroarch,com.github.stenzek.duckstation", 1);
        h = open("37:17");
        const auto cores_are = [&](const json &cores) {
            data_of(h, "android.cores", json{{"packages", {{"com.retroarch", {{"store", true}, {"cores", cores}}}}}}.dump().c_str());
        };
        cores_are(json::array({"nestopia"}));
        assert(data_of(h, "platform_mapping", "{\"platform\":\"nes\"}")["core"] == "nestopia");
        // PS1 has no core yet, and DuckStation can start it now.
        assert(data_of(h, "platform_mapping", "{\"platform\":\"psx\"}")["launcher"] == "duckstation");
        cores_are(json::array({"pcsx_rearmed"}));
        assert(data_of(h, "platform_mapping", "{\"platform\":\"psx\"}")["launcher"] == "retroarch");
        const json snes = data_of(h, "platform_mapping", "{\"platform\":\"snes\"}");
        assert(snes["core_ready"] == false && snes["core_missing"][0] == "snes9x");
        const json vectrex = data_of(h, "platform_mapping", "{\"platform\":\"vectrex\"}");
        assert(vectrex["launcher_ready"] == false);           // the store build cannot play it
        assert(vectrex["emulator"]["other_build"] == true && snes["emulator"]["other_build"] == false);
        assert(snes["emulator"]["setup"].empty());            // its cores can be seen
        emulibrary_destroy(h);
        // retroarch.com's build hides its cores: the one to download is named.
        setenv("EMULIBRARY_ANDROID_PACKAGES", "com.retroarch,com.retroarch.aarch64", 1);
        h = open("37:17");
        cores_are(json::array({"snes9x"}));
        const json hidden = data_of(h, "platform_mapping", "{\"platform\":\"vectrex\"}")["emulator"];
        assert(hidden["installed"] == true && hidden["setup"].size() == 1 && has(hidden["setup"][0], "the vecx core"));
        assert(data_of(h, "platform_mapping", "{\"platform\":\"snes\"}")["emulator"]["setup"].empty());
        assert(has(vectrex["emulator"]["install_methods"].dump(), "retroarch.com"));
        assert(!has(vectrex["emulator"]["install_methods"].dump(), "play.google.com"));
        emulibrary_destroy(h);
        setenv("EMULIBRARY_ANDROID_PACKAGES", given.c_str(), 1);
    }
    {
        setenv("EMULIBRARY_ANDROID_FULL_ACCESS", "1", 1);
        EmuLibraryHandle *h = open("35");
        assert(has(call(h, "saves", "{\"platform\":\"gc\",\"emulator\":\"dolphin\"}"), "MemoryCardB.USA.raw"));
        emulibrary_destroy(h);
        unsetenv("EMULIBRARY_ANDROID_FULL_ACCESS");
    }
#if !defined(__ANDROID__)
    if (geteuid() != 0) {
        // SELinux on Android 10+ denies /sys/class/dmi and /proc/device-tree:
        // a folder this user may not enter stands in for that.
        const std::string denied = home + "/denied-dmi";
        std::filesystem::create_directories(denied);
        std::filesystem::permissions(denied, std::filesystem::perms::none);
        setenv("EMULIBRARY_DMI_ROOT", denied.c_str(), 1);
        setenv("EMULIBRARY_DEVICE_TREE", (denied + "/model").c_str(), 1);
        EmuLibraryHandle *h = open("34");
        assert(data_of(h, "status")["os"]["family"] == "android");
        emulibrary_destroy(h);
        unsetenv("EMULIBRARY_DMI_ROOT");
        unsetenv("EMULIBRARY_DEVICE_TREE");
        std::filesystem::permissions(denied, std::filesystem::perms::owner_all);
        std::filesystem::remove_all(denied);
    }
#endif
    unsetenv("EMULIBRARY_ANDROID_SDK");
    unsetenv("EMULIBRARY_ANDROID_PACKAGES");
    unsetenv("EXTERNAL_STORAGE");
    std::filesystem::remove_all(storage);
}
#endif

int main(int argc, char **argv) {
    // The install tests copy this program as `flatpak`, `curl` and so on.
    const int faked = fake_program(argc, argv);
    if (faked >= 0) return faked;
    const char *home_override = std::getenv("EMULIBRARY_TEST_HOME");
    const char *data_override = std::getenv("EMULIBRARY_TEST_DATA");
    const std::string home = home_override && *home_override ? home_override : EMULIBRARY_TEST_HOME;
    const std::string test_data = data_override && *data_override ? data_override : EMULIBRARY_TEST_DATA;
    std::filesystem::create_directories(home + "/EmuLibrary");
    // The core reads XDG_CONFIG_HOME/APPDATA from the environment. A CI runner
    // exports its own, so a test that only writes into the fake home passes on
    // a workstation and fails on the runner (the switch keys were never seen).
    // Pin every root to the fake home before the first call.
#if defined(_WIN32)
    _putenv_s("APPDATA", (home + "/AppData/Roaming").c_str());
    _putenv_s("LOCALAPPDATA", (home + "/AppData/Local").c_str());
    const std::string config_home = home + "/AppData/Roaming";
#else
    // Both cores resolve XDG roots on every Unix, macOS included: the Python
    // reference has no macOS branch, and os.family is "macos" (not "darwin"),
    // so the C++ darwin branch never runs either. Keep the fixture on the
    // contract the library actually implements.
    setenv("XDG_CONFIG_HOME", (home + "/.config").c_str(), 1);
    setenv("XDG_DATA_HOME", (home + "/.local/share").c_str(), 1);
    setenv("XDG_STATE_HOME", (home + "/.local/state").c_str(), 1);
    setenv("XDG_CACHE_HOME", (home + "/.cache").c_str(), 1);
    const std::string config_home = home + "/.config";
#endif
    const std::string config = std::string("{\"home\":\"") + home +
        "\",\"data_dir\":\"" + test_data +
        "\",\"config_file\":\"" + home + "/config.json\",\"state_dir\":\"" + home + "/state\"}";
#if defined(__ANDROID__)
    // On a device the desktop checks below (fake dolphin-emu scripts, Steam
    // Deck DMI) do not apply: run the Android suite alone.
    android_tests(home, config);
    android_tv_tests(config);
    std::cout << "native tests passed (android)\n";
    return 0;
#endif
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

    // Switch keys live in Ryujinx's own system directory, and title.keys is
    // optional beside a required prod.keys.  Neither the search path nor the
    // requirement may come from the shared layout BIOS root.
    {
#if defined(__APPLE__)
        const std::string keys = home + "/Library/Application Support/Ryujinx/system";
#else
        const std::string keys = config_home + "/Ryujinx/system";
#endif
        std::filesystem::create_directories(keys);
        { std::ofstream file(keys + "/prod.keys"); file << "prod"; }
        { std::ofstream file(keys + "/title.keys"); file << "title"; }
        const std::string switch_bios = call(handle, "bios", "{\"platform\":\"switch\"}");
        assert(switch_bios.find("\"title.keys\"") != std::string::npos);
        assert(switch_bios.find("\"required\":false") != std::string::npos);
        const std::filesystem::path registered = std::filesystem::path(keys).parent_path() / "bis" / "system" / "Contents" / "registered";
        std::filesystem::remove_all(registered);  // an earlier run's
        // The keys alone are not enough: Ryujinx starts nothing without firmware.
        std::string switch_map = call(handle, "platform_mapping", "{\"platform\":\"switch\"}");
        assert(switch_map.find("\"bios_missing\":[\"Switch firmware\"]") != std::string::npos);
        assert(switch_map.find("\"bios_required\":[\"prod.keys\",\"Switch firmware\"]") != std::string::npos);
        assert(switch_map.find("\"min_files\":100") != std::string::npos && switch_map.find("\"pattern\":\"*.nca\"") != std::string::npos);
        for (int number = 0; number < 100; ++number) {
            const auto folder = registered / (std::to_string(number) + ".nca");
            std::filesystem::create_directories(folder);
            std::ofstream file(folder / "00");
            file << "x";
        }
        switch_map = call(handle, "platform_mapping", "{\"platform\":\"switch\"}");
        assert(switch_map.find("\"bios_missing\":[]") != std::string::npos);
    }
    const std::string emulators = call(handle, "emulators", "{}");
    assert(emulators.find("\"emulators\"") != std::string::npos);

    const std::string layout_payload = std::string("{\"preset\":\"portable\",\"root\":\"") +
        home + "/EmuLibrary\",\"create\":true}";
    const std::string layout_set = call(handle, "layout.set", layout_payload.c_str());
    assert(layout_set.find("\"ok\":true") != std::string::npos);
    assert(layout_set.find("\"preset\":\"portable\"") != std::string::npos);

    const std::string bad_layout = call(handle, "layout.set", "{\"preset\":\"custom\"}");
    assert(bad_layout.find("LAYOUT_CUSTOM_ROOTS_REQUIRED") != std::string::npos);

    // The ABI's error contract: every failure is ok:false with a stable code,
    // and the handle stays usable afterwards.
    {
        assert(emulibrary_abi_version() >= 1);
        assert(std::strlen(emulibrary_version()) > 0);

        const std::string unknown = call(handle, "no.such.method");
        assert(unknown.find("\"ok\":false") != std::string::npos);
        assert(unknown.find("METHOD_NOT_FOUND") != std::string::npos);
        assert(std::string(emulibrary_last_error()).find("no.such.method") != std::string::npos);

        const std::string malformed = call(handle, "status", "{not json");
        assert(malformed.find("\"ok\":false") != std::string::npos);

        // An empty payload is the same as {}.
        assert(call(handle, "catalog.summary", "").find("\"ok\":true") != std::string::npos);

        char *no_handle = emulibrary_call(nullptr, "status", "{}");
        assert(no_handle != nullptr);
        assert(std::string(no_handle).find("\"ok\":false") != std::string::npos);
        emulibrary_free_string(no_handle);

        for (const char *method : {"bios", "saves", "platform_mapping"}) {
            const std::string missing = call(handle, method, "{\"platform\":\"no-such-platform\"}");
            assert(missing.find("PLATFORM_NOT_FOUND") != std::string::npos);
        }

        // Every count comes from the loaded data files, and `status` reports
        // the same numbers (catalog.summary used to hard-code four zeros).
        const std::string summary = call(handle, "catalog.summary");
        assert(summary.find("\"platforms\":") != std::string::npos);
        assert(summary.find("\"emulators\":") != std::string::npos);
        for (const char *key : {"bios_groups", "devices", "os_families", "builtin_configs"}) {
            const std::string zero = std::string("\"") + key + "\":0";
            assert(summary.find(zero) == std::string::npos);
        }
        const std::string data_prefix = "{\"ok\":true,\"data\":";
        assert(summary.rfind(data_prefix, 0) == 0);
        const std::string summary_body = summary.substr(data_prefix.size(), summary.size() - data_prefix.size() - 1);
        assert(call(handle, "status").find("\"catalog\":" + summary_body) != std::string::npos);

        const std::string configs = call(handle, "configs", "{\"emulator\":\"retroarch\"}");
        assert(configs.find("retroarch-linux-desktop-balanced") != std::string::npos);
        const std::string one = call(handle, "config", "{\"slug\":\"retroarch-linux-desktop-balanced\"}");
        assert(one.find("\"ok\":true") != std::string::npos);
        assert(call(handle, "config", "{\"slug\":\"no-such-config\"}").find("CONFIG_NOT_FOUND") != std::string::npos);

        const std::string saves = call(handle, "saves", "{\"platform\":\"snes\"}");
        assert(saves.find("\"ok\":true") != std::string::npos);

        assert(call(handle, "layout.set", "{\"preset\":\"bogus\"}").find("LAYOUT_PRESET_UNKNOWN") != std::string::npos);
        assert(call(handle, "layout.set", "{\"preset\":\"custom\",\"root\":\"relative/games\"}")
                   .find("LAYOUT_PATH_NOT_ABSOLUTE") != std::string::npos);
#if !defined(_WIN32)
        assert(call(handle, "layout.set", "{\"preset\":\"custom\",\"root\":\"/\"}")
                   .find("LAYOUT_PATH_UNSAFE") != std::string::npos);
#endif
        // None of the refusals replaced the layout set above.
        assert(call(handle, "layout").find("\"preset\":\"portable\"") != std::string::npos);

        assert(call(handle, "status").find("\"ok\":true") != std::string::npos);
    }

#if !defined(_WIN32)
    // Detection and launch planning use the same catalogue and path context.
    const std::string bin = home + "/bin";
    std::filesystem::create_directories(bin);
    {
        std::ofstream script(bin + "/dolphin-emu");
        script << "#!/bin/sh\nexit 0\n";
    }
    std::filesystem::permissions(bin + "/dolphin-emu",
                                 std::filesystem::perms::owner_exec |
                                 std::filesystem::perms::group_exec |
                                 std::filesystem::perms::others_exec,
                                 std::filesystem::perm_options::add);
    const char *old_path = std::getenv("PATH");
    const std::string path = bin + ":" + (old_path ? old_path : "");
    setenv("PATH", path.c_str(), 1);
    const std::string gc = call(handle, "emulators", "{\"platform\":\"gc\"}");
    assert(gc.find("\"installed\":true") != std::string::npos);
    const std::string game = home + "/game.iso";
    { std::ofstream file(game); file << "test"; }
    const std::string plan_payload = std::string("{\"platform\":\"gc\",\"rom_path\":\"") + game + "\"}";
    const std::string plan = call(handle, "launch_plan", plan_payload.c_str());
    assert(plan.find("\"available\":true") != std::string::npos);
    assert(plan.find("dolphin-emu") != std::string::npos);

#if defined(__linux__)
    // MAME finds a set by its folder and name, not by its file.
    {
        std::filesystem::copy_file(bin + "/dolphin-emu", bin + "/mame");
        std::filesystem::create_directories(home + "/sets");
        { std::ofstream file(home + "/sets/simpsons.zip"); file << "test"; }
        const nlohmann::json set = data_of(handle, "launch_plan", nlohmann::json{{"platform", "arcade"}, {"emulator", "mame"},
                                                             {"rom_path", home + "/sets/simpsons.zip"}}.dump().c_str());
        const std::string folders = set["argv"].at(2).get<std::string>();
        assert(set["argv"].at(1) == "-rompath" && set["argv"].at(3) == "simpsons");
        assert(folders.rfind(home + "/sets;", 0) == 0 && folders.find("/arcade") != std::string::npos);
        std::filesystem::remove(bin + "/mame");
    }
#endif

    // PS4: shadPS5 takes an eboot.bin and runs from its own portable directory,
    // not from inside the game folder (which may be a read-only RomM share).
    {
        const std::string shad = bin + "/shadps5";
        {
            std::ofstream script(shad);
            script << "#!/bin/sh\nexit 0\n";
        }
        std::filesystem::permissions(shad,
                                     std::filesystem::perms::owner_exec |
                                     std::filesystem::perms::group_exec |
                                     std::filesystem::perms::others_exec,
                                     std::filesystem::perm_options::add);
        const std::string game_dir = home + "/CUSA00001";
        std::filesystem::create_directories(game_dir + "/sce_sys");
        { std::ofstream file(game_dir + "/sce_sys/param.json"); file << "{}"; }
        { std::ofstream file(game_dir + "/eboot.bin"); file << "elf"; }
        const std::string ps4_payload = std::string("{\"platform\":\"ps4\",\"rom_path\":\"") + game_dir + "\"}";
        const std::string ps4 = call(handle, "launch_plan", ps4_payload.c_str());
        assert(ps4.find("\"available\":true") != std::string::npos);
        assert(ps4.find("\"-g\"") != std::string::npos);
        assert(ps4.find("eboot.bin") != std::string::npos);
        assert(ps4.find("/shadps5\"") != std::string::npos);
        assert(ps4.find("\"cwd\":\"" + game_dir + "\"") == std::string::npos);
    }

    // A bare PATH must not hide a manual build. A desktop app started by
    // systemd or SSH has the system PATH only, while the catalogue tells people
    // to drop these executables in ~/.local/bin; detection has to look there.
    {
        const std::string local_bin = home + "/.local/bin";
        std::filesystem::create_directories(local_bin);
        const std::string shadps4 = local_bin + "/shadps4";
        {
            std::ofstream script(shadps4);
            script << "#!/bin/sh\nexit 0\n";
        }
        std::filesystem::permissions(shadps4,
                                     std::filesystem::perms::owner_exec |
                                     std::filesystem::perms::group_exec |
                                     std::filesystem::perms::others_exec,
                                     std::filesystem::perm_options::add);
        assert(!std::string(getenv("PATH") ? getenv("PATH") : "").empty());
        const std::string ps4_emulators = call(handle, "emulators", "{\"platform\":\"ps4\"}");
        assert(ps4_emulators.find("\"id\":\"shadps4\"") != std::string::npos);
        assert(ps4_emulators.find("\"installed\":false") == std::string::npos);
        std::filesystem::remove(shadps4);  // the next run starts with shadPS5 alone
    }

#if !defined(_WIN32)
    // What a new emulator is given: args for one platform of two, a folder of
    // its own, the program's folder, and a program that is not on PATH.
    {
        const auto program = [](const std::string &path) {
            std::filesystem::create_directories(std::filesystem::path(path).parent_path());
            { std::ofstream script(path); script << "#!/bin/sh\nexit 0\n"; }
            std::filesystem::permissions(path, std::filesystem::perms::owner_exec, std::filesystem::perm_options::add);
        };
        const auto plan = [&](const std::string &platform, const std::string &emulator, const std::string &file) {
            const std::string rom = home + "/new-roms/" + file;
            std::filesystem::create_directories(home + "/new-roms");
            { std::ofstream out(rom); out << "rom"; }
            const std::string payload = "{\"platform\":\"" + platform + "\",\"emulator\":\"" + emulator + "\",\"rom_path\":\"" + rom + "\"}";
            return call(handle, "launch_plan", payload.c_str());
        };
        const auto holds = [](const std::string &text, const std::string &part) {
            if (text.find(part) != std::string::npos) return true;
            std::cerr << "missing " << part << "\nin " << text << "\n";
            return false;
        };
        const std::string local_bin = home + "/.local/bin";
        for (const char *name : {"eka2l1_qt", "OpenBOR", "supermodel", "shadps4"}) program(local_bin + "/" + name);
        assert(holds(plan("ngage", "eka2l1", "Game.zip"), "\"--device\",\"RH-29\",\"--mount\",\"" + home + "/new-roms/Game.zip\",\"--runng\"]"));
        assert(holds(plan("symbian", "eka2l1", "Game.sisx"), "\"argv\":[\"--install\",\"" + home + "/new-roms/Game.sisx\"]"));
        assert(holds(plan("openbor", "openbor", "Game.pak"), "/openbor\""));
        assert(holds(plan("model3", "supermodel", "scud.zip"), "\"cwd\":\"" + local_bin + "\""));
        assert(holds(plan("ps4", "shadps4", "Game.pkg"), "\"message\":\"shadPS4 runs"));
        assert(holds(call(handle, "emulators", "{\"platform\":\"xbox360\"}"), "\"id\":\"retroarch\""));
#if defined(__linux__)
        program(home + "/.local/share/emulibrary/portable/visual-pinball/VPinballX_BGFX");
        assert(holds(plan("visual-pinball", "visual-pinball", "Table.vpx"), "/portable/visual-pinball/VPinballX_BGFX\",\"-play\""));
        std::filesystem::remove_all(home + "/.local/share/emulibrary/portable");
#endif
        for (const char *name : {"eka2l1_qt", "OpenBOR", "supermodel", "shadps4"}) std::filesystem::remove(local_bin + "/" + name);
        std::filesystem::remove_all(home + "/new-roms");
    }
#endif

    // RetroArch cores installed by the distribution: a cabinet has no flatpak and
    // no "online updater" run, so the core directory is the system one.
    {
        const std::string retroarch = bin + "/retroarch";
        {
            std::ofstream script(retroarch);
            script << "#!/bin/sh\nexit 0\n";
        }
        std::filesystem::permissions(retroarch,
                                     std::filesystem::perms::owner_exec |
                                     std::filesystem::perms::group_exec |
                                     std::filesystem::perms::others_exec,
                                     std::filesystem::perm_options::add);
        const std::string rom = home + "/game.nes";
        { std::ofstream file(rom); file << "rom"; }
        const std::string payload = std::string("{\"platform\":\"nes\",\"rom_path\":\"") + rom + "\"}";
#if defined(__APPLE__)
        // macOS RetroArch keeps cores in Application Support (its online
        // updater installs them there), not in a distribution directory.
        const std::string cores = home + "/Library/Application Support/RetroArch/cores";
        std::filesystem::create_directories(cores);
        { std::ofstream core(cores + "/mesen_libretro.dylib"); core << "core"; }
        const std::string plan = call(handle, "launch_plan", payload.c_str());
        assert(plan.find("\"available\":true") != std::string::npos);
        assert(plan.find("RetroArch/cores/mesen_libretro.dylib") != std::string::npos);
        std::filesystem::remove_all(home + "/Library");
#else
        const std::string cores = home + "/usr-libretro";
        std::filesystem::create_directories(cores);
        { std::ofstream core(cores + "/mesen_libretro.so"); core << "core"; }
        setenv("EMULIBRARY_LIBRETRO_DIR", cores.c_str(), 1);
        const std::string plan = call(handle, "launch_plan", payload.c_str());
        assert(plan.find("\"available\":true") != std::string::npos);
        assert(plan.find("mesen_libretro.so") != std::string::npos);
#endif
    }

    // A core for a different console must not be accepted for this one: with only
    // mgba installed, a NES plan is refused rather than launched in the wrong core.
    {
        const std::string other = home + "/usr-libretro-other";
        std::filesystem::create_directories(other);
        { std::ofstream core(other + "/mgba_libretro.so"); core << "core"; }
        setenv("EMULIBRARY_LIBRETRO_DIR", other.c_str(), 1);
        const std::string nes_rom = home + "/game2.nes";
        { std::ofstream file(nes_rom); file << "rom"; }
        const std::string nes_payload = std::string("{\"platform\":\"nes\",\"rom_path\":\"") + nes_rom + "\"}";
        const std::string refused = call(handle, "launch_plan", nes_payload.c_str());
        assert(refused.find("\"available\":false") != std::string::npos);
        assert(refused.find("CORE_REQUIRED") != std::string::npos);
    }
    // Device profiles: matched from the catalogue, not assumed. A Steam Deck by
    // DMI, a Pi by device tree (it has no SMBIOS at all).
    //
    // Linux only: a device profile that names `os_family: linux` is correctly
    // skipped on macOS, so asserting `steamdeck` there would be asserting a bug.
#if defined(__linux__)
    {
        const std::string dmi = home + "/dmi-deck";
        std::filesystem::create_directories(dmi);
        { std::ofstream f(dmi + "/sys_vendor"); f << "Valve\n"; }
        { std::ofstream f(dmi + "/product_name"); f << "Jupiter\n"; }
        setenv("EMULIBRARY_DMI_ROOT", dmi.c_str(), 1);
        const std::string deck = call(handle, "status");
        assert(deck.find("\"id\":\"steamdeck\"") != std::string::npos);
        assert(deck.find("\"detected\":true") != std::string::npos);

        const std::string empty = home + "/dmi-empty";
        std::filesystem::create_directories(empty);
        const std::string model = home + "/model";
        { std::ofstream f(model); f << "Raspberry Pi 4 Model B Rev 1.2"; f.put('\0'); }
        setenv("EMULIBRARY_DMI_ROOT", empty.c_str(), 1);
        setenv("EMULIBRARY_DEVICE_TREE", model.c_str(), 1);
        const std::string pi = call(handle, "status");
        assert(pi.find("\"id\":\"raspberry-pi-4\"") != std::string::npos);
        assert(pi.find("\"detected\":true") != std::string::npos);

        unsetenv("EMULIBRARY_DMI_ROOT");
        unsetenv("EMULIBRARY_DEVICE_TREE");
    }
#endif

    // Nothing recognisable: the family default, and it says it was not detected.
    {
        const std::string empty = home + "/dmi-unknown";
        std::filesystem::create_directories(empty);
        setenv("EMULIBRARY_DMI_ROOT", empty.c_str(), 1);
        setenv("EMULIBRARY_DEVICE_TREE", (home + "/no-such-model").c_str(), 1);
        const std::string plain = call(handle, "status");
        assert(plain.find("\"detected\":false") != std::string::npos);
        unsetenv("EMULIBRARY_DMI_ROOT");
        unsetenv("EMULIBRARY_DEVICE_TREE");
    }
#endif
    // Windows installs are found at the catalogue's binaries_windows paths,
    // which name %LOCALAPPDATA% and Program Files; an installer never puts the
    // emulator on PATH. Those paths only count on a Windows host.
    {
        const std::string local = home + "/AppData/Local";
        const std::string exe_dir = local + "/shadPS5";
        std::filesystem::create_directories(exe_dir);
        { std::ofstream f(exe_dir + "/shadPS5.exe"); f << "MZ"; }
#if defined(_WIN32)
        _putenv_s("LOCALAPPDATA", local.c_str());
#else
        setenv("LOCALAPPDATA", local.c_str(), 1);
#endif
        const std::string ps4 = call(handle, "emulators", "{\"platform\":\"ps4\"}");
        const bool found = ps4.find("AppData/Local/shadPS5/shadPS5.exe") != std::string::npos;
#if defined(_WIN32)
        assert(found);
        assert(ps4.find("\"evidence\":\"installer path\"") != std::string::npos);
#else
        assert(!found);
        unsetenv("LOCALAPPDATA");
#endif
        std::filesystem::remove_all(exe_dir);
    }

#if defined(__linux__)
    // Steam Deck: a Deck config applies on a Deck running any SteamOS release,
    // and only there. Generic Linux desktop configs do not apply on a Deck.
    {
        const std::string release = home + "/os-release-steamos";
        { std::ofstream f(release); f << "ID=steamos\nID_LIKE=arch\nVERSION_ID=3.9.8\nPRETTY_NAME=\"SteamOS\"\n"; }
        const std::string dmi = home + "/dmi-galileo";
        std::filesystem::create_directories(dmi);
        { std::ofstream f(dmi + "/sys_vendor"); f << "Valve\n"; }
        { std::ofstream f(dmi + "/product_name"); f << "Galileo\n"; }
        setenv("EMULIBRARY_OS_RELEASE", release.c_str(), 1);
        setenv("EMULIBRARY_DMI_ROOT", dmi.c_str(), 1);

        auto applicable = [&](EmuLibraryHandle *h) {
            std::map<std::string, bool> out;
            const auto reply = nlohmann::json::parse(call(h, "configs", "{\"emulator\":\"dolphin\"}"));
            assert(reply.at("ok").get<bool>());
            for (const auto &item : reply.at("data").at("items")) {
                out[item.at("slug").get<std::string>()] = item.at("applicable_on_this_host").get<bool>();
            }
            return out;
        };

        EmuLibraryHandle *deck = emulibrary_create(config.c_str());
        assert(deck != nullptr);
        const auto status = nlohmann::json::parse(call(deck, "status")).at("data");
        assert(status.at("os").at("distro") == "steamos");
        assert(status.at("device").at("id") == "steamdeck");
        auto on_deck = applicable(deck);
        assert(on_deck.at("dolphin-steamdeck-balanced"));
        assert(!on_deck.at("dolphin-linux-desktop-balanced"));
        assert(!on_deck.at("dolphin-windows11-balanced"));
        emulibrary_destroy(deck);

        // Not a Deck: SteamOS alone (a desktop running it) is not enough.
        unsetenv("EMULIBRARY_DMI_ROOT");
        setenv("EMULIBRARY_DMI_ROOT", (home + "/dmi-unknown").c_str(), 1);
        EmuLibraryHandle *desktop = emulibrary_create(config.c_str());
        assert(desktop != nullptr);
        auto off_deck = applicable(desktop);
        assert(!off_deck.at("dolphin-steamdeck-balanced"));
        emulibrary_destroy(desktop);

        // Bazzite's Deck edition on a Deck gets the Deck configs too.
        const std::string bazzite = home + "/os-release-bazzite";
        { std::ofstream f(bazzite); f << "ID=bazzite\nID_LIKE=\"fedora\"\nVERSION_ID=45\nVARIANT_ID=bazzite-deck\nPRETTY_NAME=\"Bazzite\"\n"; }
        setenv("EMULIBRARY_OS_RELEASE", bazzite.c_str(), 1);
        setenv("EMULIBRARY_DMI_ROOT", dmi.c_str(), 1);
        EmuLibraryHandle *bazzite_deck = emulibrary_create(config.c_str());
        assert(bazzite_deck != nullptr);
        assert(nlohmann::json::parse(call(bazzite_deck, "status")).at("data").at("os").at("distro") == "bazzite");
        assert(applicable(bazzite_deck).at("dolphin-steamdeck-balanced"));
        emulibrary_destroy(bazzite_deck);

        // Distro ids match the Python core: aliases, then ID_LIKE.
        const std::pair<const char *, const char *> distros[] = {
            {"ID=linuxmint\nID_LIKE=\"ubuntu debian\"\nVERSION_ID=\"22\"\n", "mint"},
            {"ID=cachyos\nID_LIKE=arch\n", "arch"},
            {"ID=somethingnew\n", "somethingnew"},
        };
        for (const auto &[text, expected] : distros) {
            { std::ofstream f(bazzite); f << text; }
            EmuLibraryHandle *h = emulibrary_create(config.c_str());
            assert(nlohmann::json::parse(call(h, "status")).at("data").at("os").at("distro") == expected);
            emulibrary_destroy(h);
        }

        unsetenv("EMULIBRARY_OS_RELEASE");
        unsetenv("EMULIBRARY_DMI_ROOT");
    }
#endif

#if defined(_WIN32)
    // Windows 11 reports NT 10.0; the build number (>= 22000) tells it apart.
    {
        const auto real = nlohmann::json::parse(call(handle, "status")).at("data").at("os");
        const std::string version = real.at("version").get<std::string>();
        assert(version == "10" || version == "11");
        assert(real.at("version_full").get<std::string>().rfind("10.0.", 0) == 0);
        assert(real.at("source") == "RtlGetVersion");

        struct Case { const char *build; const char *version; };
        for (const Case &c : {Case{"19045", "10"}, Case{"21999", "10"}, Case{"22000", "11"}, Case{"22631", "11"}}) {
            _putenv_s("EMULIBRARY_WINDOWS_BUILD", c.build);
            EmuLibraryHandle *h = emulibrary_create(config.c_str());
            assert(h != nullptr);
            const auto os = nlohmann::json::parse(call(h, "status")).at("data").at("os");
            assert(os.at("version") == c.version);
            assert(os.at("version_full") == std::string("10.0.") + c.build);
            assert(os.at("label") == std::string("Windows ") + c.version);

            // Named configs pinned to a Windows version apply only on it.
            const auto reply = nlohmann::json::parse(call(h, "configs", "{\"emulator\":\"dolphin\"}"));
            std::map<std::string, bool> applicable;
            for (const auto &item : reply.at("data").at("items")) {
                applicable[item.at("slug").get<std::string>()] = item.at("applicable_on_this_host").get<bool>();
            }
            const bool eleven = std::string(c.version) == "11";
            assert(applicable.at("dolphin-windows11-balanced") == eleven);
            assert(applicable.at("dolphin-windows10-balanced") == !eleven);
            assert(!applicable.at("dolphin-steamdeck-balanced"));
            emulibrary_destroy(h);
        }
        _putenv_s("EMULIBRARY_WINDOWS_BUILD", "");
    }
#endif

    // Mac apps are bundles: Dolphin.app runs the CFBundleExecutable its
    // Info.plist names (DolphinQt). Bundles only count on a Mac.
    {
        const std::string apps = home + "/MacApplications";
        const std::string macos_dir = apps + "/Dolphin.app/Contents/MacOS";
        std::filesystem::create_directories(macos_dir);
        { std::ofstream f(macos_dir + "/DolphinQt"); f << "#!/bin/sh\nexit 0\n"; }
        std::filesystem::permissions(macos_dir + "/DolphinQt", std::filesystem::perms::owner_all,
                                     std::filesystem::perm_options::add);
        {
            std::ofstream plist(apps + "/Dolphin.app/Contents/Info.plist");
            plist << "<?xml version=\"1.0\" encoding=\"UTF-8\"?>\n<plist version=\"1.0\"><dict>\n"
                     "\t<key>CFBundleExecutable</key>\n\t<string>DolphinQt</string>\n</dict></plist>\n";
        }
#if defined(_WIN32)
        _putenv_s("EMULIBRARY_MAC_APP_DIRS", apps.c_str());
#else
        setenv("EMULIBRARY_MAC_APP_DIRS", apps.c_str(), 1);
#endif
        const std::string gc = call(handle, "emulators", "{\"platform\":\"gc\"}");
        const bool found = gc.find("Dolphin.app/Contents/MacOS/DolphinQt") != std::string::npos;
#if defined(__APPLE__)
        assert(found);
        assert(gc.find("\"evidence\":\"app bundle\"") != std::string::npos);
#else
        assert(!found);
#endif
#if defined(_WIN32)
        _putenv_s("EMULIBRARY_MAC_APP_DIRS", "");
#else
        unsetenv("EMULIBRARY_MAC_APP_DIRS");
#endif
        std::filesystem::remove_all(apps);
    }

    // RetroArch's saves folder can be anywhere, and its Dreamcast cards are
    // found there by either name the core gives them, for the Dreamcast only.
#if !defined(_WIN32) && !defined(__APPLE__)
    {
        const std::string dir = home + "/moved saves", config_dir = home + "/.config/retroarch";
        std::filesystem::create_directories(dir + "/Flycast");
        std::filesystem::create_directories(config_dir);
        for (const char *name : {"MK-51035.A1.bin", "T40301N_vmu_save_B1.bin", "other.bin"}) {
            std::ofstream(dir + "/Flycast/" + name, std::ios::binary) << "VMU";
        }
        std::ofstream(config_dir + "/retroarch.cfg") << "savefile_directory = \"" << dir << "\"\n";
        const auto dreamcast = data_of(handle, "saves", "{\"platform\":\"dreamcast\",\"emulator\":\"retroarch\"}");
        int cards = 0;
        for (const auto &item : dreamcast["saves"]) {
            assert(item["filename"] != "other.bin");
            assert(item["format"] == "vmu" && item["platform_scope"] == "specific");
            ++cards;
        }
        assert(cards == 2);
        const std::string snes = call(handle, "saves", "{\"platform\":\"snes\",\"emulator\":\"retroarch\"}");
        assert(snes.find("MK-51035") == std::string::npos);
        // A second player's folder is read instead of the configured one, not
        // beside it, and only for RetroArch.
        const std::string second = home + "/second saves";
        std::filesystem::create_directories(second);
        std::ofstream(dir + "/Game.srm") << "first";
        std::ofstream(second + "/Game.srm") << "second";
        const auto theirs = data_of(handle, "saves",
            ("{\"platform\":\"snes\",\"emulator\":\"retroarch\",\"include_locations\":true,\"saves_folder\":\"" + second + "\"}").c_str());
        assert(theirs["saves"].size() == 1 && theirs["saves"][0]["path"] == second + "/Game.srm");
        for (const auto &row : theirs["by_emulator"][0]["locations"]) assert(row["path"] == second);
        const std::string refused = call(handle, "saves",
            ("{\"platform\":\"ps2\",\"emulator\":\"pcsx2\",\"saves_folder\":\"" + second + "\"}").c_str());
        assert(refused.find("UNSUPPORTED") != std::string::npos);
        std::filesystem::remove_all(second);
        std::filesystem::remove_all(dir);
        std::filesystem::remove_all(config_dir);
    }
#endif

    // macOS rows ({mac_appsupport} and friends) are scanned on a Mac and
    // stay unresolved everywhere else.
    {
        const std::string dir = home + "/Library/Application Support/PCSX2/memcards";
        std::filesystem::create_directories(dir);
        { std::ofstream f(dir + "/Mcd001.ps2", std::ios::binary); f << std::string(64, '\0'); }
        const std::string ps2 = call(handle, "saves", "{\"platform\":\"ps2\"}");
        const bool found = ps2.find("Library/Application Support/PCSX2/memcards/Mcd001.ps2") != std::string::npos;
#if defined(__APPLE__)
        assert(found);
        const std::string status = call(handle, "status");
        assert(status.find("\"family\":\"macos\"") != std::string::npos);
#else
        assert(!found);
#endif
        std::filesystem::remove_all(home + "/Library");
    }

#if !defined(_WIN32) && !defined(__APPLE__)
    android_tests(home, config);
    android_tv_tests(config);
#endif

    emulibrary_destroy(handle);
    install_tests(argv[0], home);
    bios_tests(home);
    settings_tests(home);
    std::cout << "native tests passed\n";
    return 0;
}
