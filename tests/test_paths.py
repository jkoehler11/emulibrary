from __future__ import annotations

import unittest
from pathlib import Path

from emulibrary.core.paths import PathContext, detect_emudeck
from emulibrary.core.util import safe_join
from tests.helpers import cleanup, emudeck_layout, tempdir, write


class PathTests(unittest.TestCase):
    def setUp(self):
        self.home = tempdir("paths-")

    def tearDown(self):
        cleanup(self.home)

    def test_emudeck_nested_layout(self):
        active = emudeck_layout(self.home)
        layout = detect_emudeck(self.home, {})
        self.assertTrue(layout.detected)
        self.assertEqual(layout.active_root, active.resolve())
        self.assertEqual(layout.roms, active / "roms")
        self.assertEqual(layout.bios, active / "bios")
        self.assertEqual(layout.saves, active / "saves")
        self.assertTrue(any("nested" in warning for warning in layout.warnings))

    def test_expand_flatpak_and_emudeck(self):
        active = emudeck_layout(self.home)
        (self.home / ".var/app/org.example.App/config").mkdir(parents=True)
        ctx = PathContext.create(home=self.home, env={"PATH": ""})
        path, missing = ctx.expand("{flatpak_config}/retroarch/system", app_id="org.example.App")
        self.assertEqual(path, self.home / ".var/app/org.example.App/config/retroarch/system")
        self.assertEqual(missing, [])
        path, missing = ctx.expand("{emudeck_bios}/psx", app_id=None)
        self.assertEqual(path, active / "bios/psx")
        self.assertEqual(missing, [])
        path, missing = ctx.expand("{unknown_root}/x")
        self.assertIsNone(path)
        self.assertEqual(missing, ["unknown_root"])

    def test_foreign_paths(self):
        ctx = PathContext.create(home=self.home, env={"PATH": ""})
        windows, missing = ctx.foreign_path("{win_documents}/Dolphin Emulator/Config/GFX.ini", "windows")
        self.assertIn("%USERPROFILE%", windows)
        self.assertIn("Dolphin Emulator", windows)
        self.assertNotIn("/", windows)
        macos, missing = ctx.foreign_path("{mac_appsupport}/Dolphin/GFX.ini", "macos")
        self.assertIn("~/Library/Application Support", macos)

    def test_safe_join(self):
        root = self.home / "root"
        write(root / "a.srm", b"x")
        self.assertEqual(safe_join(root, "a.srm"), root / "a.srm")
        with self.assertRaises(ValueError):
            safe_join(root, "../escape")
        with self.assertRaises(ValueError):
            safe_join(root, "/etc/passwd")

    def test_windows_family_maps_xdg_roots_to_the_windows_folders(self):
        # On Windows a `.config` fallback points at a folder no emulator writes;
        # RetroArch keeps its saves under %APPDATA%, so the template has to
        # resolve there and the flatpak variants must not resolve at all.
        env = {
            "PATH": "",
            "USERPROFILE": str(self.home),
            "APPDATA": str(self.home / "AppData" / "Roaming"),
            "LOCALAPPDATA": str(self.home / "AppData" / "Local"),
        }
        ctx = PathContext.create(home=self.home, env=env, family="windows")
        self.assertEqual(ctx.config_home, self.home / "AppData" / "Roaming")
        self.assertEqual(ctx.data_home, self.home / "AppData" / "Local")
        path, missing = ctx.expand("{config_home}/retroarch/saves")
        self.assertEqual(path, (self.home / "AppData" / "Roaming" / "retroarch" / "saves").resolve())
        self.assertEqual(missing, [])
        flatpak, missing = ctx.expand("{flatpak_config}/retroarch/saves",
                                      app_id="org.libretro.RetroArch")
        self.assertIsNone(flatpak)
        self.assertEqual(missing, ["flatpak_config"])
        documents, missing = ctx.expand("{win_documents}/Dolphin Emulator/GC")
        self.assertEqual(documents, (self.home / "Documents" / "Dolphin Emulator" / "GC").resolve())

    def test_posix_family_keeps_dot_config(self):
        ctx = PathContext.create(home=self.home, env={"PATH": ""}, family="posix")
        self.assertEqual(ctx.config_home, self.home / ".config")

    def test_rom_dirs_and_describe(self):
        roms = self.home / "roms"
        roms.mkdir()
        ctx = PathContext.create(home=self.home, env={"PATH": ""}, rom_dirs=[roms])
        self.assertEqual(ctx.describe()["rom_dirs"], [str(roms.resolve())])


if __name__ == "__main__":
    unittest.main()
