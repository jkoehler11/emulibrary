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
        self.assertEqual(result["total"], 26)
        self.assertTrue(all(config["status"] == "builtin" for config in result["items"]))

    def test_os_and_distro_filter(self):
        result = self.ctx.configs.list_configs(os_value="linux/steamos/3.6", limit=100)
        self.assertEqual(result["total"], 12)
        steamdeck = [config for config in result["items"] if "steamdeck" in config["slug"]]
        generic = [config for config in result["items"] if "linux-desktop" in config["slug"]]
        self.assertEqual(len(steamdeck), 6)
        self.assertEqual(len(generic), 6)
        arch = self.ctx.configs.list_configs(os_value="linux/arch/rolling", limit=100)
        self.assertEqual(arch["total"], 6)
        self.assertTrue(all("linux-desktop" in config["slug"] for config in arch["items"]))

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
