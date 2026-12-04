#include "emulibrary/emulibrary.h"

#include <cassert>
#include <cstdlib>
#include <cstring>
#include <filesystem>
#include <fstream>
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
    const std::string home = EMULIBRARY_TEST_HOME;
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
        "\",\"data_dir\":\"" + EMULIBRARY_TEST_DATA +
        "\",\"config_file\":\"" + home + "/config.json\",\"state_dir\":\"" + home + "/state\"}";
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
        std::filesystem::create_directories(config_home + "/Ryujinx/system");
        { std::ofstream file(config_home + "/Ryujinx/system/prod.keys"); file << "prod"; }
        { std::ofstream file(config_home + "/Ryujinx/system/title.keys"); file << "title"; }
        const std::string switch_bios = call(handle, "bios", "{\"platform\":\"switch\"}");
        assert(switch_bios.find("\"title.keys\"") != std::string::npos);
        assert(switch_bios.find("\"required\":false") != std::string::npos);
        const std::string switch_map = call(handle, "platform_mapping", "{\"platform\":\"switch\"}");
        assert(switch_map.find("\"bios_missing\":[]") != std::string::npos);
        assert(switch_map.find("\"bios_required\":[\"prod.keys\"]") != std::string::npos);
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
        const std::string rpcs4 = local_bin + "/rpcs4";
        {
            std::ofstream script(rpcs4);
            script << "#!/bin/sh\nexit 0\n";
        }
        std::filesystem::permissions(rpcs4,
                                     std::filesystem::perms::owner_exec |
                                     std::filesystem::perms::group_exec |
                                     std::filesystem::perms::others_exec,
                                     std::filesystem::perm_options::add);
        assert(!std::string(getenv("PATH") ? getenv("PATH") : "").empty());
        const std::string ps4_emulators = call(handle, "emulators", "{\"platform\":\"ps4\"}");
        assert(ps4_emulators.find("\"id\":\"rpcs4\"") != std::string::npos);
        assert(ps4_emulators.find("\"installed\":false") == std::string::npos);
    }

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
        const std::string cores = home + "/usr-libretro";
        std::filesystem::create_directories(cores);
        { std::ofstream core(cores + "/mesen_libretro.so"); core << "core"; }
        setenv("EMULIBRARY_LIBRETRO_DIR", cores.c_str(), 1);
        const std::string rom = home + "/game.nes";
        { std::ofstream file(rom); file << "rom"; }
        const std::string payload = std::string("{\"platform\":\"nes\",\"rom_path\":\"") + rom + "\"}";
        const std::string plan = call(handle, "launch_plan", payload.c_str());
        assert(plan.find("\"available\":true") != std::string::npos);
        assert(plan.find("mesen_libretro.so") != std::string::npos);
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
    emulibrary_destroy(handle);
    std::cout << "native tests passed\n";
    return 0;
}
