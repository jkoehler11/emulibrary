from __future__ import annotations

import re
import unittest

from emulibrary.core.catalog import Catalog
from emulibrary.core.detect import detect_device
from emulibrary.core.launch import load_specs
from emulibrary.core.osinfo import OsTarget, parse_os_string
from tests.helpers import DATA_DIR, cleanup, tempdir, write


class CatalogTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.catalog = Catalog.load(DATA_DIR, strict=True)

    def test_catalog_is_valid(self):
        errors = self.catalog.errors()
        self.assertEqual(errors, [], errors)

    def test_counts(self):
        summary = self.catalog.summary()
        self.assertGreaterEqual(summary["platforms"], 150)
        self.assertGreaterEqual(summary["emulators"], 15)
        self.assertGreaterEqual(summary["bios_groups"], 50)
        self.assertEqual(summary["builtin_configs"], 33)

    def test_a_raspberry_pi_is_its_own_device(self):
        """Pi 4+ is the supported cabinet floor, and it is matched by DMI.

        A Pi otherwise looks like "some Linux desktop" and gets desktop advice;
        the device profile is what says the cores come from the distribution and
        that a Pi 3 or Zero is out of scope.
        """
        for product, expected in (
            ("Raspberry Pi 4 Model B Rev 1.4", "raspberry-pi-4"),
            ("Raspberry Pi 400 Rev 1.0", "raspberry-pi-4"),
            ("Raspberry Pi 5 Model B Rev 1.0", "raspberry-pi-5"),
        ):
            root = tempdir("dmi-")
            try:
                write(root / "sys_vendor", "Raspberry Pi Foundation\n")
                write(root / "product_name", product + "\n")
                info = detect_device(
                    self.catalog,
                    OsTarget(family="linux", distro="debian", version="12", arch="aarch64"),
                    dmi_root=root,
                )
                self.assertEqual(info.device_id, expected, product)
                self.assertTrue(info.detected, product)
            finally:
                cleanup(root)

    def test_a_raspberry_pi_is_not_offered_x86_only_flatpaks(self):
        """Flathub has no aarch64 build of PCSX2 or Cemu, so the install can only fail."""
        for arch, offered in (("aarch64", False), ("x86_64", True)):
            target = OsTarget(family="linux", distro="debian", version="13", arch=arch)
            for emulator in ("pcsx2", "cemu"):
                methods = self.catalog.emulators[emulator].install_methods
                flatpak = next(m for m in methods if m.type == "flatpak")
                self.assertEqual(flatpak.applies_to(target), offered, (emulator, arch))

    def test_a_raspberry_pi_is_matched_without_dmi(self):
        """A Pi has no SMBIOS: /sys/devices/virtual/dmi/id does not exist there.

        The model string is in the device tree, and that is the only place a Pi
        says what it is. Matching on DMI alone left every real board detected as
        "Linux desktop".
        """
        for model, expected in (
            ("Raspberry Pi 4 Model B Rev 1.2", "raspberry-pi-4"),
            ("Raspberry Pi 5 Model B Rev 1.0", "raspberry-pi-5"),
            ("Raspberry Pi Compute Module 5 Rev 1.0", "raspberry-pi-5"),
            ("Raspberry Pi 500 Rev 1.0", "raspberry-pi-5"),
        ):
            empty_dmi = tempdir("dmi-empty-")
            tree = tempdir("atag-")
            try:
                write(tree / "model", model + "\x00")
                info = detect_device(
                    self.catalog,
                    OsTarget(family="linux", distro="debian", version="13", arch="aarch64"),
                    dmi_root=empty_dmi, device_tree=tree / "model",
                )
                self.assertEqual(info.device_id, expected, model)
                self.assertTrue(info.detected, model)
            finally:
                cleanup(empty_dmi)
                cleanup(tree)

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

    def test_romm_platforms_that_were_uncovered_now_have_an_emulator(self):
        """RomM lists systems the old catalogue never taught EmuLibrary about.

        Atari 2600/5200 and Game Gear are RetroArch cores; Model 2 is MAME;
        Xbox 360 uses the libretro Xenia Edge core.  Keep the two directions in
        step: every id in a platform's emulator_ids must name that platform.
        """
        for platform_id in ("atari2600", "atari5200", "gamegear", "model2", "xbox360"):
            platform = self.catalog.platforms[platform_id]
            self.assertTrue(platform.emulator_ids, platform_id)
            for emulator_id in platform.emulator_ids:
                self.assertIn(platform_id, self.catalog.emulators[emulator_id].platforms,
                              f"{emulator_id} does not list {platform_id}")
        specs = load_specs(self.catalog)
        for platform_id in ("atari2600", "atari5200", "gamegear", "xbox360"):
            self.assertTrue(specs["retroarch"].platform_cores.get(platform_id), platform_id)

    def test_ps4_offers_shadps4_first(self):
        platform = self.catalog.platforms["ps4"]
        self.assertEqual(platform.default_emulator, "shadps4")
        self.assertEqual(platform.emulator_ids, ["shadps4", "shadps5", "bachatas4"])
        self.assertEqual(self.catalog.find_platform("playstation4").id, "ps4")
        for emulator_id in platform.emulator_ids:
            self.assertIn("ps4", self.catalog.emulators[emulator_id].platforms, emulator_id)
        specs = load_specs(self.catalog)
        for emulator_id in ("shadps4", "shadps5"):
            self.assertEqual((specs[emulator_id].args, specs[emulator_id].select), (["-g", "{rom_path}"], "eboot"))
        self.assertNotIn("rpcs4", self.catalog.emulators)

    def test_retroarch_plays_xbox_360_and_model_3_with_their_own_cores(self):
        for platform_id, core in (("xbox360", "xenia_edge"), ("model3", "supermodel")):
            self.assertIn("retroarch", self.catalog.platforms[platform_id].emulator_ids)
            for family in ("linux", "windows"):
                cores = load_specs(self.catalog, family)["retroarch"].platform_cores[platform_id]
                self.assertEqual(cores[0], core, (platform_id, family))

    def test_new_romm_platforms_can_be_played(self):
        """The slugs RomM uses, each with an emulator and the file it takes."""
        expected = {
            "browser": ("ruffle", ".swf"), "ngage": ("eka2l1", ".zip"), "symbian": ("eka2l1", ".sis"),
            "openbor": ("openbor", ".pak"), "solarus": ("solarus", ".solarus"), "visual-pinball": ("visual-pinball", ".vpx"),
            "nuon": ("retroarch", ".nuon"), "hyperscan": ("retroarch", ".cue"), "uzebox": ("retroarch", ".uze"),
            "enterprise": ("retroarch", ".tap"), "bk": ("retroarch", ".bin"), "epoch-cassette-vision": ("retroarch", ".bin777"),
            "p2000t": ("retroarch", ".cas"), "vmu": ("retroarch", ".vms"),
        }
        for platform_id, (emulator_id, extension) in expected.items():
            platform = self.catalog.platforms[platform_id]
            self.assertEqual(platform.default_emulator, emulator_id)
            self.assertIn(extension, platform.rom_extensions)
            if emulator_id == "retroarch":
                for family in ("linux", "windows", "macos", "android"):
                    self.assertTrue(load_specs(self.catalog, family)["retroarch"].platform_cores[platform_id], (platform_id, family))
        for alias, platform_id in (("flash", "browser"), ("vpinball", "visual-pinball"), ("bk-0010", "bk")):
            self.assertEqual(self.catalog.find_platform(alias).id, platform_id)

    def test_eden_downloads_match_the_names_eglantine_uses(self):
        # The release's own file names: one renamed file is an emulator nobody can install.
        names = [f"eglantine_v1.1.0_{name}" for name in (
            "linux-aarch64-pgo.AppImage", "linux-aarch64.AppImage", "linux-aarch64.AppImage.zsync",
            "linux-x86_64-pgo.AppImage", "linux-x86_64.AppImage", "linux-x86_64.AppImage.zsync", "linux-x86_64.tar.gz",
            "macos-arm64.zip", "windows-x86_64-pgo.zip", "windows-x86_64.zip")]
        found = {method.id: [name for name in names if re.search(method.asset, name)]
                 for method in self.catalog.emulators["eden"].install_methods if method.asset}
        self.assertEqual(found, {
            "portable": ["eglantine_v1.1.0_windows-x86_64-pgo.zip"],
            "appimage": ["eglantine_v1.1.0_linux-x86_64.AppImage"],
            "appimage-arm64": ["eglantine_v1.1.0_linux-aarch64.AppImage"],
            "app": ["eglantine_v1.1.0_macos-arm64.zip"],
        })

    def test_ps5_and_switch_2_are_covered(self):
        """RomM knows PS5 and Switch 2; the catalogue has to resolve both.

        PS5 is shadPS5 (the PS5 build of the same recompiler). Switch 2 is
        Eden, whose Linux builds — and the Eglantine/Lichii/Orchid forks of it
        — are the only ones that boot Switch 2 titles today.
        """
        ps5 = self.catalog.platforms["ps5"]
        self.assertEqual(ps5.default_emulator, "shadps5")
        self.assertEqual(self.catalog.find_platform("playstation5").id, "ps5")
        switch2 = self.catalog.platforms["switch-2"]
        self.assertEqual(switch2.default_emulator, "eden")
        self.assertEqual(self.catalog.find_platform("switch2").id, "switch-2")
        for platform_id in ("ps5", "switch-2"):
            platform = self.catalog.platforms[platform_id]
            self.assertTrue(platform.rom_extensions, platform_id)
            for emulator_id in platform.emulator_ids:
                self.assertIn(platform_id, self.catalog.emulators[emulator_id].platforms,
                              f"{emulator_id} does not list {platform_id}")
        specs = load_specs(self.catalog)
        self.assertEqual(specs["shadps5"].args, ["-g", "{rom_path}"])
        self.assertTrue(specs["eden"].args, "Eden needs the ROM path")

    def test_romm_folder_names_resolve_to_their_platform(self):
        """A RomM file tree passes the folder or slug; both must name one row."""
        expected = {
            "dc": "dreamcast",
            "ps": "psx",
            "ngc": "gc",
            "n3ds": "3ds",
            "megadrive": "genesis",
            "sega32x": "sega32",
            "sega-cd": "segacd",
            "mastersystem": "sms",
            "pcengine": "tg16",
            "tg-cd": "turbografx-cd",
            "neogeo": "neogeoaes",
            "ngp": "neo-geo-pocket",
            "pcfx": "pc-fx",
            "zxs": "zxs",
            "x68000": "sharp-x68000",
            "famicom": "famicom",
            "easyrpg": "rpg-maker",
            "windows": "win",
            "ps4": "ps4",
        }
        for folder, platform_id in expected.items():
            found = self.catalog.find_platform(folder)
            self.assertIsNotNone(found, folder)
            assert found is not None
            self.assertEqual(found.id, platform_id, folder)

    def test_every_platform_has_rom_extensions(self):
        for platform in self.catalog.platforms.values():
            self.assertTrue(platform.rom_extensions, platform.id)
            self.assertEqual(len(platform.rom_extensions), len(set(platform.rom_extensions)),
                             platform.id)
            for extension in platform.rom_extensions:
                self.assertTrue(extension.startswith("."), (platform.id, extension))

    def test_every_retroarch_platform_names_a_core(self):
        specs = load_specs(self.catalog)
        retroarch = specs["retroarch"]
        for platform in self.catalog.platforms.values():
            if "retroarch" in platform.emulator_ids:
                self.assertTrue(retroarch.platform_cores.get(platform.id),
                                f"{platform.id} has no RetroArch core preference")

    def test_a_bios_group_belongs_to_the_platform_that_lists_it(self):
        for platform in self.catalog.platforms.values():
            for group_id in platform.bios_group_ids:
                group = self.catalog.bios_groups[group_id]
                self.assertEqual(group.platform, platform.id, group_id)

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
