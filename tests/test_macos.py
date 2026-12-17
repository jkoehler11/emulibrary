"""macOS paths: the mac_ variables, and the catalogue's macOS rows.

{config_home} stays XDG on a Mac (mGBA and PPSSPP really use ~/.config there).
Emulators that keep their files under ~/Library or ~/Documents get rows of
their own, written with {mac_library}, {mac_appsupport} and {mac_documents},
which resolve only on a Mac.
"""
from __future__ import annotations

import unittest

from emulibrary.core import saves
from emulibrary.core.configrender import resolve_target
from emulibrary.core.detect import snapshot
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
        found = {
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
            ("retroarch", "retroarch-cfg"): "Library/Application Support/RetroArch/retroarch.cfg",
            ("dolphin", "dolphin-gfx"): "Library/Application Support/Dolphin/Config/GFX.ini",
            ("melonds", "melonds-ini"): "Library/Preferences/melonDS/melonDS.ini",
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

    def test_retroarch_finds_cores_in_application_support(self):
        spec = load_specs(self.ctx.catalog, "macos")["retroarch"]
        self.assertEqual(spec.core_dirs, ["{mac_appsupport}/RetroArch/cores"])
        self.assertTrue(spec.core_required)
        self.assertEqual(spec.platform_cores, load_specs(self.ctx.catalog, "linux")["retroarch"].platform_cores)


if __name__ == "__main__":
    unittest.main()
