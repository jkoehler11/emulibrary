"""macOS paths: the mac_ variables, and the catalogue's macOS rows.

{config_home} stays XDG on a Mac (mGBA and PPSSPP really use ~/.config there).
Emulators that keep their files under ~/Library or ~/Documents get rows of
their own, written with {mac_library}, {mac_appsupport} and {mac_documents},
which resolve only on a Mac.
"""
from __future__ import annotations

import os
import plistlib
import re
import unittest
from dataclasses import replace
from pathlib import Path

from emulibrary.core import saves
from emulibrary.core.bios import scan_bios
from emulibrary.core.configrender import resolve_target
from emulibrary.core.detect import detect_emulator, snapshot
from emulibrary.core.launch import load_specs
from emulibrary.core.osinfo import parse_os_string
from emulibrary.core.paths import PathContext
from tests.helpers import cleanup, host_path, make_context, tempdir, write


class MacPathTests(unittest.TestCase):
    def setUp(self):
        self.home = tempdir("macos-test-")
        self.ctx = make_context(self.home)
        self.mac = PathContext.create(home=self.home, env={"PATH": ""}, family="macos")
        self.env = snapshot(self.mac, parse_os_string("macos/26"), self.ctx.catalog, path_env=host_path())

    def tearDown(self):
        self.ctx.close()
        cleanup(self.home)

    def test_mac_variables_resolve_only_on_a_mac(self):
        support = self.home / "Library" / "Application Support"
        self.assertEqual(self.mac.expand("{mac_appsupport}/Dolphin")[0], support / "Dolphin")
        self.assertEqual(self.mac.expand("{mac_library}/Preferences/melonDS")[0],
                         self.home / "Library" / "Preferences" / "melonDS")
        self.assertEqual(self.mac.expand("{mac_documents}/RetroArch")[0], self.home / "Documents" / "RetroArch")
        # XDG roots are unchanged on a Mac.
        self.assertEqual(self.mac.expand("{config_home}/mgba")[0], self.home / ".config" / "mgba")

        linux = PathContext.create(home=self.home, env={"PATH": ""}, family="posix")
        path, unresolved = linux.expand("{mac_appsupport}/Dolphin")
        self.assertIsNone(path)
        self.assertEqual(unresolved, ["mac_appsupport"])

    def test_foreign_preview_matches_what_a_mac_resolves(self):
        text, missing = self.ctx.path_ctx.foreign_path("{config_home}/mgba/config.ini", "macos")
        self.assertEqual((text, missing), ("~/.config/mgba/config.ini", []))
        text, missing = self.ctx.path_ctx.foreign_path("{mac_documents}/RetroArch/saves", "macos")
        self.assertEqual((text, missing), ("~/Documents/RetroArch/saves", []))

    def test_saves_are_found_where_mac_emulators_keep_them(self):
        card = write(self.home / "Library/Application Support/PCSX2/memcards/Mcd001.ps2", b"\0" * 64)
        srm = write(self.home / "Documents/RetroArch/saves/Game (USA).srm", b"\0" * 64)
        gc = write(self.home / "Library/Application Support/Dolphin/GC/MemoryCardA.USA.raw", b"\0" * 64)
        dsv = write(self.home / "Library/Application Support/DeSmuME/0.9.13/Battery/Game (USA).dsv", b"\0" * 64)
        found = {
            ("nds", "desmume"): dsv,
            ("ps2", "pcsx2"): card,
            ("snes", "retroarch"): srm,
            ("gc", "dolphin"): gc,
        }
        for (platform, emulator), path in found.items():
            with self.subTest(emulator=emulator):
                result = saves.scan_saves(self.ctx.catalog, platform, emulator, self.env)
                self.assertIn(str(path), {item["path"] for item in result["saves"]})

    def test_config_targets_resolve_to_the_mac_path(self):
        # resolve_target is what config apply and the RetroAchievements login
        # write through; on a Mac it reads the target's "macos" path.
        expected = {
            ("pcsx2", "pcsx2-ini"): "Library/Application Support/PCSX2/inis/PCSX2.ini",
            ("duckstation", "duckstation-settings"): "Library/Application Support/DuckStation/settings.ini",
            ("ppsspp", "ppsspp-ini"): ".config/ppsspp/PSP/SYSTEM/ppsspp.ini",
            ("retroarch", "retroarch-cfg"): "Library/Application Support/RetroArch/config/retroarch.cfg",
            ("dolphin", "dolphin-gfx"): "Library/Application Support/Dolphin/Config/GFX.ini",
            ("azahar", "azahar-qt-config"): "Library/Application Support/Azahar/config/qt-config.ini",
            ("flycast", "flycast-cfg"): "Library/Application Support/Flycast/emu.cfg",
        }
        for (emulator_id, target_id), relative in expected.items():
            with self.subTest(target=target_id):
                emulator = self.ctx.catalog.emulators[emulator_id]
                target = emulator.config_targets[target_id]
                item = resolve_target(target, emulator, self.env)
                self.assertEqual(item["path_key"], "macos")
                self.assertTrue(item["resolved"], item)
                self.assertEqual(item["path"], str(self.home / relative))

    def test_melonds_has_no_ini_target(self):
        # melonDS 1.x reads melonDS.toml everywhere; there is no TOML writer yet.
        self.assertNotIn("melonds-ini", self.ctx.catalog.emulators["melonds"].config_targets)

    def test_retroarch_finds_cores_in_application_support(self):
        spec = load_specs(self.ctx.catalog, "macos")["retroarch"]
        self.assertEqual(spec.core_dirs, ["{mac_appsupport}/RetroArch/cores"])
        self.assertTrue(spec.core_required)
        # The same cores as on Linux, less those the buildbot has no Mac build of.
        linux = load_specs(self.ctx.catalog, "linux")["retroarch"].platform_cores
        absent = {"kronos", "xenia_edge", "vita3k", "citra"}
        expected = {platform: [core for core in cores if core not in absent] for platform, cores in linux.items()}
        self.assertEqual(spec.platform_cores, {platform: cores for platform, cores in expected.items() if cores})

    def test_linux_folders_are_not_a_mac_emulators(self):
        # The XDG roots resolve on a Mac. A BIOS copied to ~/.config/PCSX2/bios
        # there is one PCSX2 never sees.
        support = self.home / "Library" / "Application Support"
        scanned = {item["path"] for item in scan_bios(self.ctx.catalog, "ps2", self.env, "pcsx2")["search_dirs"]}
        self.assertIn(str(support / "PCSX2" / "bios"), scanned)
        self.assertNotIn(str(self.home / ".config" / "PCSX2" / "bios"), scanned)
        # mGBA and PPSSPP really use ~/.config, and have no other rows.
        save = write(self.home / ".config/ppsspp/PSP/SAVEDATA/ULUS10041SAVE/PARAM.SFO", b"\0" * 64)
        result = saves.scan_saves(self.ctx.catalog, "psp", "ppsspp", self.env)
        self.assertIn(str(save.parent), {item["path"] for item in result["saves"]})

    def test_snes9x_keeps_saves_in_application_support(self):
        srm = write(self.home / "Library/Application Support/Snes9x/SRAMs/Game (USA).srm", b"\0" * 64)
        result = saves.scan_saves(self.ctx.catalog, "snes", "snes9x", self.env)
        self.assertIn(str(srm), {item["path"] for item in result["saves"]})


class MacInstallMethodTests(unittest.TestCase):
    def setUp(self):
        self.home = tempdir("macos-methods-")
        self.ctx = make_context(self.home)

    def tearDown(self):
        self.ctx.close()
        cleanup(self.home)

    def _methods(self, arch):
        target = replace(parse_os_string("macos/26"), arch=arch)
        return {e.id: [m for m in e.install_methods if m.applies_to(target) and m.type != "manual"]
                for e in self.ctx.catalog.emulators.values()}

    def test_every_mac_release_can_be_checked(self):
        for emulator in self.ctx.catalog.emulators.values():
            for method in emulator.install_methods:
                if method.type != "mac_app":
                    continue
                with self.subTest(emulator=emulator.id, method=method.id):
                    self.assertTrue(emulator.apps_macos)
                    self.assertEqual(method.os_spec["families"], ["macos"])
                    self.assertTrue((method.repo and method.asset) or re.fullmatch("[0-9a-f]{64}", method.sha256 or ""))

    def test_each_cpu_gets_a_build_it_can_run(self):
        intel, arm = self._methods("x86_64"), self._methods("arm64")
        both = {"retroarch", "dolphin", "pcsx2", "duckstation", "ppsspp", "mgba", "melonds", "azahar", "rpcs3", "cemu",
                "flycast", "mame", "snes9x", "xemu", "ares", "desmume", "shadps4", "vita3k", "ruffle",
                "solarus", "visual-pinball"}
        self.assertEqual({k for k, v in intel.items() if v}, both)
        self.assertEqual({k for k, v in arm.items() if v}, both | {"eden", "eka2l1", "supermodel"})
        self.assertEqual([m.id for m in intel["rpcs3"]], ["app-x86_64"])
        self.assertEqual([m.id for m in arm["rpcs3"]], ["app-arm64"])
        self.assertEqual([m.id for m in intel["vita3k"]], ["app-x86_64"])
        self.assertEqual([m.id for m in arm["vita3k"]], ["app-arm64"])

    def test_a_release_archive_without_an_app_is_found_where_it_was_unpacked(self):
        # Supermodel and shadPS4 publish a bare program for the Mac, not a bundle.
        for emulator_id, program in (("supermodel", "supermodel"), ("shadps4", "shadps4")):
            emulator = self.ctx.catalog.emulators[emulator_id]
            folder = self.home / ".local/share/emulibrary/portable" / emulator_id
            write(folder / program, b"")
            env = snapshot(self.ctx.path_ctx, parse_os_string("macos/15", arch="arm64"), self.ctx.catalog, path_env="")
            found = detect_emulator(self.ctx.catalog, emulator, env)
            self.assertEqual([item["path"] for item in found.installs], [str(folder / program)], emulator_id)
            self.assertEqual(found.installs[0]["scope"], "user")


def make_bundle(apps: Path, name: str, executable: str, *, plist: str | None = "xml") -> Path:
    """A minimal .app: Contents/Info.plist naming Contents/MacOS/<executable>."""
    bundle = apps / name
    exe = write(bundle / "Contents" / "MacOS" / executable, "#!/bin/sh\nexit 0\n")
    exe.chmod(0o755)
    if plist:
        fmt = plistlib.FMT_XML if plist == "xml" else plistlib.FMT_BINARY
        write(bundle / "Contents" / "Info.plist",
              plistlib.dumps({"CFBundleExecutable": executable, "CFBundleName": name[:-4]}, fmt=fmt))
    return bundle


class MacAppBundleTests(unittest.TestCase):
    """Mac apps are bundles in /Applications; detection finds the executable inside."""

    def setUp(self):
        self.home = tempdir("macos-apps-")
        self.ctx = make_context(self.home)
        self.apps = self.home / "Applications"
        self.system_apps = tempdir("macos-system-apps-")  # stands in for /Applications
        app_dirs = os.pathsep.join([str(self.apps), str(self.system_apps)])
        self.mac = PathContext.create(home=self.home, env={"PATH": "", "EMULIBRARY_MAC_APP_DIRS": app_dirs},
                                      family="macos")
        self.env = snapshot(self.mac, parse_os_string("macos/26"), self.ctx.catalog, path_env=host_path())

    def tearDown(self):
        self.ctx.close()
        cleanup(self.home)
        cleanup(self.system_apps)

    def _status(self, emulator_id: str, env=None):
        return detect_emulator(self.ctx.catalog, self.ctx.catalog.emulators[emulator_id], env or self.env)

    def test_the_executable_named_by_info_plist_is_the_install(self):
        # Dolphin.app runs Contents/MacOS/DolphinQt, not "Dolphin".
        bundle = make_bundle(self.system_apps, "Dolphin.app", "DolphinQt")
        status = self._status("dolphin")
        self.assertTrue(status.installed, status.to_dict())
        install = status.installs[0]
        self.assertEqual(install["path"], str(bundle / "Contents" / "MacOS" / "DolphinQt"))
        self.assertEqual(install["bundle"], str(bundle))
        self.assertEqual(install["evidence"], "app bundle")
        self.assertEqual(install["scope"], "system")

    def test_versioned_bundle_names_and_binary_plists(self):
        # PCSX2's tagged releases ship as PCSX2-v<version>.app; Xcode writes binary plists.
        bundle = make_bundle(self.apps, "PCSX2-v2.9.239.app", "PCSX2", plist="binary")
        status = self._status("pcsx2")
        self.assertTrue(status.installed, status.to_dict())
        self.assertEqual(status.installs[0]["path"], str(bundle / "Contents" / "MacOS" / "PCSX2"))
        self.assertEqual(status.installs[0]["scope"], "user")

    def test_bundle_without_plist_falls_back_to_its_name(self):
        bundle = make_bundle(self.apps, "RetroArch.app", "RetroArch", plist=None)
        status = self._status("retroarch")
        self.assertEqual(status.installs[0]["path"], str(bundle / "Contents" / "MacOS" / "RetroArch"))

    def test_a_bundle_with_nothing_to_run_is_not_an_install(self):
        write(self.apps / "DuckStation.app" / "Contents" / "Info.plist",
              plistlib.dumps({"CFBundleExecutable": "DuckStation"}))
        self.assertFalse(self._status("duckstation").installed)

    def test_bundles_count_only_on_a_mac(self):
        make_bundle(self.apps, "Dolphin.app", "DolphinQt")
        linux = PathContext.create(home=self.home, env=dict(self.mac.env), family="posix")
        env = snapshot(linux, parse_os_string("linux/arch"), self.ctx.catalog, path_env=host_path())
        self.assertFalse(self._status("dolphin", env).installed)

    def test_catalogue_bundles_belong_to_mac_builds(self):
        with_apps = {e.id for e in self.ctx.catalog.emulators.values() if e.apps_macos}
        self.assertLessEqual({"retroarch", "dolphin", "pcsx2", "duckstation", "ppsspp"}, with_apps)
        for emulator_id in with_apps:
            for pattern in self.ctx.catalog.emulators[emulator_id].apps_macos:
                self.assertTrue(pattern.endswith(".app"), (emulator_id, pattern))
                self.assertNotIn("/", pattern)


if __name__ == "__main__":
    unittest.main()
