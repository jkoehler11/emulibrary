from __future__ import annotations

import unittest

from emulibrary.core.catalog import Catalog
from emulibrary.core.osinfo import parse_os_string
from tests.helpers import DATA_DIR


class CatalogTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.catalog = Catalog.load(DATA_DIR, strict=True)

    def test_catalog_is_valid(self):
        errors = self.catalog.errors()
        self.assertEqual(errors, [], errors)

    def test_counts(self):
        summary = self.catalog.summary()
        self.assertGreaterEqual(summary["platforms"], 20)
        self.assertGreaterEqual(summary["emulators"], 15)
        self.assertGreaterEqual(summary["bios_groups"], 10)
        self.assertEqual(summary["builtin_configs"], 20)

    def test_lookup_aliases(self):
        self.assertEqual(self.catalog.find_platform("ngc").id, "gc")
        self.assertEqual(self.catalog.find_platform("ps1").id, "psx")
        self.assertEqual(self.catalog.find_platform("megadrive").id, "genesis")
        self.assertEqual(self.catalog.find_emulator("PCSX2").id, "pcsx2")
        self.assertEqual(self.catalog.find_emulator("Dolphin").id, "dolphin")

    def test_every_platform_has_default_emulator(self):
        for platform in self.catalog.platforms.values():
            self.assertIn(platform.default_emulator, platform.emulator_ids, platform.id)
            emulator = self.catalog.emulators[platform.default_emulator]
            self.assertIn(platform.id, emulator.platforms)

    def test_every_emulator_has_install_method(self):
        for emulator in self.catalog.emulators.values():
            self.assertTrue(emulator.install_methods, emulator.id)

    def test_config_os_specs_parse(self):
        for config in self.catalog.builtin_configs:
            target = parse_os_string(
                "/".join([
                    (config["os"].get("families") or [""])[0],
                    (config["os"].get("distros") or [""])[0],
                    (config["os"].get("versions") or [""])[0],
                ]).strip("/")
            )
            self.assertIn(target.family, {"linux", "windows", "macos"}, config["slug"])

    def test_bios_hashes_have_correct_length(self):
        for group in self.catalog.bios_groups.values():
            for file in group.files:
                for digest in file.md5:
                    self.assertEqual(len(digest), 32, (group.id, file.name))
                for digest in file.sha1:
                    self.assertEqual(len(digest), 40, (group.id, file.name))


if __name__ == "__main__":
    unittest.main()
