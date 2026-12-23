from __future__ import annotations

import unittest
from pathlib import Path

from emulibrary.core.configrender import apply_config, render_config
from emulibrary.core.errors import EmuError
from tests.helpers import cleanup, make_context, make_env, tempdir, write


class ConfigTests(unittest.TestCase):
    def setUp(self):
        self.home = tempdir("configs-")
        self.ctx = make_context(self.home)
        self.env = make_env(self.ctx)

    def tearDown(self):
        self.ctx.close()
        cleanup(self.home)

    def test_builtins_are_seeded(self):
        result = self.ctx.configs.list_configs(limit=100)
        self.assertEqual(result["total"], 33)
        self.assertTrue(all(config["status"] == "builtin" for config in result["items"]))

    def test_os_and_distro_filter(self):
        result = self.ctx.configs.list_configs(os_value="linux/steamos/3.6", limit=100)
        self.assertEqual(result["total"], 14)
        steamdeck = [config for config in result["items"] if "steamdeck" in config["slug"]]
        generic = [config for config in result["items"] if "linux-desktop" in config["slug"]]
        self.assertEqual(len(steamdeck), 6)
        self.assertEqual(len(generic), 6)
        arch = self.ctx.configs.list_configs(os_value="linux/arch/rolling", limit=100)
        self.assertEqual(arch["total"], 8)
        self.assertTrue(all("linux-desktop" in config["slug"] or "first-run" in config["slug"] for config in arch["items"]))

    def test_ryujinx_json_config_merges_only_its_keys(self):
        import json

        config = self.ctx.configs.get_config("ryujinx-linux-desktop-balanced")
        target = Path(self.env.path_ctx.config_home) / "Ryujinx" / "Config.json"
        write(target, json.dumps({
            "version": 73,
            "graphics_backend": "OpenGL",
            "window_startup": {"window_position_x": 123, "window_position_y": 45},
        }))
        rendered = render_config(config, self.ctx.catalog, self.env)
        self.assertEqual(len(rendered["files"]), 1, rendered["files"])
        item = rendered["files"][0]
        self.assertEqual(item["path"], str(target))
        self.assertTrue(item["changed"])
        data = json.loads(item["rendered"])
        self.assertEqual(data["graphics_backend"], "Vulkan", "the named key is applied")
        self.assertEqual(data["window_startup"]["window_position_x"], 123,
                         "a setting the config does not own is preserved")
        self.assertEqual(data["version"], 73)

    def test_steamdeck_configs_match_current_steamos(self):
        # The Deck configs set emulator options, not anything tied to a
        # SteamOS release; pinned to 3.5-3.7 they refused every Deck on 3.8+.
        import copy
        from emulibrary.core.detect import DeviceInfo
        from emulibrary.core.osinfo import parse_os_string
        for version in ("3.6", "3.9.8", "3.10"):
            with self.subTest(steamos=version):
                listed = self.ctx.configs.list_configs(os_value=f"linux/steamos/{version}", limit=100)
                steamdeck = [c for c in listed["items"] if "steamdeck" in c["slug"]]
                self.assertEqual(len(steamdeck), 6)
                env = copy.copy(self.env)
                env.os = parse_os_string(f"linux/steamos/{version}")
                env.device = DeviceInfo(
                    "steamdeck", "Steam Deck", "linux", True, "high",
                    {"product_name": "Galileo", "sys_vendor": "Valve"}, {}, [],
                )
                for config in steamdeck:
                    rendered = render_config(self.ctx.configs.get_config(config["slug"]), self.ctx.catalog, env)
                    self.assertTrue(rendered["matches_host"], config["slug"])
                    self.assertTrue(rendered["applicable_on_this_host"], config["slug"])

    def test_steamdeck_configs_apply_on_bazzite_deck_edition(self):
        # Bazzite on a Deck runs the same Flatpaks; the device (by DMI) decides,
        # so a Bazzite desktop does not get the Deck configs.
        import copy
        from emulibrary.core.detect import DeviceInfo
        from emulibrary.core.osinfo import parse_os_string
        listed = self.ctx.configs.list_configs(os_value="linux/bazzite/45", limit=100)
        steamdeck = [c for c in listed["items"] if "steamdeck" in c["slug"]]
        self.assertEqual(len(steamdeck), 6)
        deck = DeviceInfo("steamdeck", "Steam Deck", "linux", True, "high",
                          {"product_name": "Jupiter", "sys_vendor": "Valve"}, {}, [])
        desktop = DeviceInfo("linux-desktop", "Linux desktop", "linux", False, "low", {}, {}, [])
        for device, expected in ((deck, True), (desktop, False)):
            env = copy.copy(self.env)
            env.os = parse_os_string("linux/bazzite/45")
            env.device = device
            for config in steamdeck:
                with self.subTest(device=device.device_id, config=config["slug"]):
                    rendered = render_config(self.ctx.configs.get_config(config["slug"]), self.ctx.catalog, env)
                    self.assertEqual(rendered["applicable_on_this_host"], expected)
                    if expected:
                        # Flatpak-first, wherever the target has a Flatpak path.
                        emulator = self.ctx.catalog.emulators[config["emulator"]]
                        for item in rendered["files"]:
                            if "linux-flatpak" in emulator.config_targets[item["target"]].paths:
                                self.assertEqual(item["path_key"], "linux-flatpak", item["target"])

    def test_render_steamdeck_flatpak_path_and_values(self):
        import copy
        from emulibrary.core.detect import DeviceInfo
        from emulibrary.core.osinfo import parse_os_string
        env = copy.copy(self.env)
        env.os = parse_os_string("linux/steamos/3.6")
        env.device = DeviceInfo(
            "steamdeck", "Steam Deck", "linux", True, "high",
            {"product_name": "Jupiter", "sys_vendor": "Valve"}, {}, [],
        )
        env.flatpak_apps = {
            "org.DolphinEmu.dolphin-emu": {
                "app_id": "org.DolphinEmu.dolphin-emu", "version": "2409",
                "branch": "stable", "installation": "system",
            }
        }
        config = self.ctx.configs.get_config("dolphin-steamdeck-balanced")
        rendered = render_config(config, self.ctx.catalog, env)
        self.assertTrue(rendered["matches_host"])
        self.assertTrue(rendered["device_match"])
        gfx = [file for file in rendered["files"] if file["target"] == "dolphin-gfx"][0]
        self.assertIn(".var/app/org.DolphinEmu.dolphin-emu/config", gfx["path"])
        self.assertIn("InternalResolution = 4", gfx["rendered"])
        self.assertIn("ShaderCompilationMode = 2", gfx["rendered"])

    def test_render_desktop_native_path_and_values(self):
        config = self.ctx.configs.get_config("dolphin-linux-desktop-balanced")
        rendered = render_config(config, self.ctx.catalog, self.env)
        gfx = [file for file in rendered["files"] if file["target"] == "dolphin-gfx"][0]
        self.assertIn(".config/dolphin-emu/GFX.ini", gfx["path"])
        self.assertIn("InternalResolution = 6", gfx["rendered"])

    def test_windows_config_renders_foreign_path(self):
        config = self.ctx.configs.get_config("dolphin-windows11-balanced")
        rendered = render_config(config, self.ctx.catalog, self.env)
        self.assertFalse(rendered["matches_host"])
        self.assertFalse(rendered["applicable_on_this_host"])
        gfx = [file for file in rendered["files"] if file["target"] == "dolphin-gfx"][0]
        self.assertFalse(gfx["resolved"])
        # Dolphin keeps its configuration in AppData\Roaming on Windows; Documents
        # holds memory cards and save states.
        self.assertIn("%APPDATA%", gfx["path_display"])
        self.assertIn("InternalResolution = 6", gfx["rendered"])

    def test_windows_config_resolves_on_a_windows_host(self):
        # The Windows-specific targets used to fall through to the "foreign path"
        # renderer even on Windows, so %USERPROFILE% was written as text and no
        # first-run config ever landed (PCSX2 kept opening its setup wizard).
        from emulibrary.core.osinfo import OsTarget
        from emulibrary.core.paths import PathContext
        from emulibrary.core.detect import snapshot
        from tests.helpers import test_env

        win_home = tempdir("win-home-")
        env_map = test_env(win_home)
        env_map.update({
            "APPDATA": str(win_home / "AppData/Roaming"),
            "LOCALAPPDATA": str(win_home / "AppData/Local"),
            "USERPROFILE": str(win_home),
        })
        try:
            ctx = PathContext.create(home=win_home, env=env_map, family="windows")
            win_os = OsTarget(family="windows", distro="windows", version="11", arch="x86_64")
            win_env = snapshot(ctx, win_os, self.ctx.catalog, path_env="")
            config = self.ctx.configs.get_config("pcsx2-first-run")
            rendered = render_config(config, self.ctx.catalog, win_env)
            ini = [file for file in rendered["files"] if file["target"] == "pcsx2-ini"][0]
            self.assertTrue(ini["resolved"], ini)
            self.assertEqual(ini["path"], str(win_home / "Documents/PCSX2/inis/PCSX2.ini"))
            self.assertIn("SetupWizardIncomplete = false", ini["rendered"])
        finally:
            cleanup(win_home)

    def test_ini_merge_preserves_unknown_keys(self):
        target = self.home / ".config/dolphin-emu/GFX.ini"
        write(target, "[Settings]\nUnknownKey = keep-me\nInternalResolution = 1\n")
        config = self.ctx.configs.get_config("dolphin-linux-desktop-balanced")
        result = apply_config(config, self.ctx.catalog, self.env, dry_run=False)
        self.assertTrue(result["ok"])
        text = target.read_text()
        self.assertIn("UnknownKey = keep-me", text)
        self.assertIn("InternalResolution = 6", text)
        self.assertTrue(any(file["backup"] for file in result["files"]))

    def test_apply_is_idempotent_after_first_write(self):
        target = self.home / ".config/dolphin-emu/GFX.ini"
        write(target, "[Settings]\nUnknownKey = keep-me\n")
        config = self.ctx.configs.get_config("dolphin-linux-desktop-balanced")
        apply_config(config, self.ctx.catalog, self.env, dry_run=False)
        second = apply_config(config, self.ctx.catalog, self.env, dry_run=False)
        gfx = [file for file in second["files"] if file["target"] == "dolphin-gfx"][0]
        self.assertEqual(gfx["action"], "unchanged")

    def test_apply_refuses_os_mismatch_without_force(self):
        config = self.ctx.configs.get_config("dolphin-steamdeck-balanced")
        with self.assertRaises(EmuError) as raised:
            apply_config(config, self.ctx.catalog, self.env, dry_run=True)
        self.assertEqual(raised.exception.code, "CONFIG_OS_MISMATCH")

    def test_submission_lifecycle(self):
        payload = {
            "name": "Dolphin Arch Test Profile",
            "emulator": "dolphin",
            "platforms": ["gc"],
            "os": {"families": ["linux"], "distros": ["arch"], "versions": ["rolling"]},
            "device": "linux-desktop",
            "settings": {"files": [{"target": "dolphin-gfx", "settings": {"Settings": {"InternalResolution": "6"}}}]},
            "author": "tester",
            "license": "CC0-1.0",
            "description": "A test submission",
            "tags": ["test", "arch"],
        }
        config, warnings = self.ctx.configs.create_submission(payload, self.ctx.catalog)
        self.assertEqual(config["status"], "pending")
        self.assertEqual(config["slug"], "dolphin-arch-test-profile")
        with self.assertRaises(EmuError):
            self.ctx.configs.get_config(config["id"])
        approved = self.ctx.configs.set_status(config["id"], "approved", note="reviewed")
        self.assertEqual(approved["status"], "approved")
        self.assertEqual(self.ctx.configs.get_config(config["id"])["status"], "approved")
        listed = self.ctx.configs.list_configs(os_value="linux/arch/rolling", limit=100)
        self.assertIn(config["id"], {item["id"] for item in listed["items"]})

    def test_submission_validation(self):
        with self.assertRaises(EmuError) as raised:
            self.ctx.configs.create_submission({
                "name": "Bad",
                "emulator": "dolphin",
                "platforms": ["gc"],
                "os": {"families": ["linux"]},
                "settings": {"files": [{"target": "does-not-exist", "settings": {}}]},
            }, self.ctx.catalog)
        self.assertEqual(raised.exception.code, "CONFIG_INVALID")

    def test_slug_collision_suffix(self):
        payload = {
            "name": "Repeated Name",
            "emulator": "dolphin",
            "platforms": ["gc"],
            "os": {"families": ["linux"]},
            "settings": {"files": [{"target": "dolphin-gfx", "settings": {"Settings": {"InternalResolution": "4"}}}]},
        }
        first, _ = self.ctx.configs.create_submission(payload, self.ctx.catalog)
        second, _ = self.ctx.configs.create_submission(payload, self.ctx.catalog)
        self.assertEqual(first["slug"], "repeated-name")
        self.assertEqual(second["slug"], "repeated-name-2")

    def test_lookup_by_id_and_slug(self):
        by_slug = self.ctx.configs.get_config("dolphin-linux-desktop-balanced")
        by_id = self.ctx.configs.get_config(by_slug["id"])
        self.assertEqual(by_slug["id"], by_id["id"])


if __name__ == "__main__":
    unittest.main()
