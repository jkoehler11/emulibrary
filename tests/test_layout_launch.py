from __future__ import annotations

import os
import unittest
from pathlib import Path

from emulibrary.core.detect import snapshot
from emulibrary.core.launch import build_launch_plan
from emulibrary.core.layout import normalize_payload, platform_folder
from emulibrary.core.paths import PathContext
from tests.helpers import cleanup, make_context, tempdir, write


class LayoutTests(unittest.TestCase):
    def setUp(self):
        self.home = tempdir("layout-test-")

    def tearDown(self):
        if getattr(self, "_ctx", None) is not None:
            self._ctx.close()
        cleanup(self.home)

    def _context(self):
        self._ctx = make_context(self.home)
        return self._ctx

    def test_auto_portable_and_explicit_romm(self):
        ctx = PathContext.create(home=self.home, env={"PATH": ""})
        self.assertEqual(ctx.layout.preset, "portable")
        self.assertEqual(ctx.layout.naming, "romm")
        self.assertEqual(ctx.layout.roms_root, self.home / "EmuLibrary/roms")

        romm = PathContext.create(home=self.home, env={"PATH": ""},
                                  layout_config={"preset": "romm", "root": str(self.home / "RomM")})
        self.assertEqual(romm.layout.preset, "romm")
        self.assertEqual(romm.layout.roms_root, self.home / "RomM/roms")
        self.assertEqual(romm.layout.states_root, self.home / "RomM/states")

    def test_emudeck_naming_and_custom_roots(self):
        root = self.home / "Emulation"
        (root / "roms").mkdir(parents=True)
        custom = PathContext.create(
            home=self.home, env={"PATH": ""},
            layout_config={"preset": "emudeck", "root": str(root)},
        )
        self.assertEqual(custom.layout.preset, "emudeck")
        self.assertEqual(custom.layout.naming, "emudeck")
        self.assertEqual(custom.layout.bios_root, root / "bios")

        separate = PathContext.create(
            home=self.home, env={"PATH": ""},
            layout_config={
                "preset": "custom",
                "roms_root": str(self.home / "roms-a"),
                "bios_root": str(self.home / "bios-a"),
                "saves_root": str(self.home / "saves-a"),
            },
        )
        self.assertEqual(separate.layout.roms_root, self.home / "roms-a")
        self.assertEqual(separate.layout.bios_root, self.home / "bios-a")

    def test_romm_folder_names_use_server_slugs(self):
        ctx = self._context()
        gamecube = ctx.catalog.platforms["gc"]
        self.assertEqual(platform_folder(gamecube, "romm"), "ngc")
        self.assertEqual(platform_folder(gamecube, "emudeck"), "gc")

    def test_custom_requires_a_root(self):
        with self.assertRaises(Exception):
            normalize_payload({"preset": "custom"}, self.home)
        with self.assertRaises(Exception):
            normalize_payload({"preset": "nope"}, self.home)

    def test_set_layout_persists_and_creates(self):
        ctx = self._context()
        result = ctx.set_layout({"preset": "romm", "root": str(self.home / "RomM")}, create=True)
        self.assertEqual(result["preset"], "romm")
        self.assertTrue((self.home / "RomM/roms").is_dir())
        self.assertTrue((self.home / "RomM/bios").is_dir())
        self.assertEqual(ctx.settings.layout["preset"], "romm")
        self.assertTrue(ctx.settings.config_file.exists())


class LaunchTests(unittest.TestCase):
    def setUp(self):
        self.home = tempdir("launch-test-")

    def tearDown(self):
        if getattr(self, "_ctx", None) is not None:
            self._ctx.close()
        cleanup(self.home)

    def _context(self):
        self._ctx = make_context(self.home)
        return self._ctx

    def _env(self, ctx, names=("dolphin-emu", "retroarch", "xemu")):
        bindir = self.home / "bin"
        bindir.mkdir(exist_ok=True)
        for name in names:
            path = bindir / name
            path.write_text("#!/bin/sh\n", encoding="utf-8")
            path.chmod(0o755)
        return snapshot(ctx.path_ctx, ctx.os, ctx.catalog, path_env=str(bindir)), bindir

    def test_native_dolphin(self):
        ctx = self._context()
        env, bindir = self._env(ctx)
        rom = self.home / "game.gcm"
        write(rom, b"rom")
        plan = build_launch_plan(ctx.catalog, env, "gc", "dolphin", rom)
        self.assertTrue(plan["available"], plan)
        self.assertEqual(plan["command"], [str(bindir / "dolphin-emu"), "-b",
                                           "-C", "Dolphin.Interface.SkipNKitWarning=True",
                                           "-C", "Dolphin.Interface.ConfirmStop=False",
                                           "-C", "Dolphin.Analytics.Enabled=False",
                                           "-C", "Dolphin.Analytics.PermissionAsked=True",
                                           "-e", str(rom)])

    def test_a_flatpak_is_let_into_the_game_folder(self):
        ctx = self._context()
        env, _ = self._env(ctx, names=())
        env.flatpak_apps["org.DolphinEmu.dolphin-emu"] = {
            "app_id": "org.DolphinEmu.dolphin-emu", "version": "2609", "branch": "stable", "installation": "user"}
        away = self.home / "SD: card" / "game.gcm"
        inside = ctx.path_ctx.layout.roms_root / "gc" / "game.gcm"
        linked = ctx.path_ctx.layout.roms_root / "gc" / "linked.gcm"
        for rom in (away, inside):
            rom.parent.mkdir(parents=True, exist_ok=True)
            write(rom, b"rom")
        linked.symlink_to(away)

        def granted(rom):
            plan = build_launch_plan(ctx.catalog, env, "gc", "dolphin", rom)
            self.assertTrue(plan["available"], plan)
            at = plan["command"].index("org.DolphinEmu.dolphin-emu")
            return plan["command"][:at]

        shown = str(away.parent).replace(":", "\\:")
        roms = f"--filesystem={ctx.path_ctx.layout.roms_root}"
        self.assertEqual(granted(away), ["flatpak", "run", f"--filesystem={shown}"])
        self.assertEqual(granted(inside), ["flatpak", "run", roms])
        self.assertEqual(granted(linked), ["flatpak", "run", roms, f"--filesystem={shown}"])

    def test_mame_is_told_where_the_set_is(self):
        ctx = self._context()
        env, bindir = self._env(ctx, names=("mame",))
        rom = self.home / "roms" / "simpsons.zip"
        write(rom, b"rom")
        plan = build_launch_plan(ctx.catalog, env, "arcade", "mame", rom)
        folders = f"{rom.parent};{ctx.path_ctx.layout.bios_root / 'arcade'}"
        self.assertEqual(plan["command"], [str(bindir / "mame"), "-skip_gameinfo", "-rompath", folders, "simpsons"])

    def test_missing_emulator(self):
        ctx = self._context()
        env, _ = self._env(ctx, names=())
        rom = self.home / "game.gcm"
        write(rom, b"rom")
        plan = build_launch_plan(ctx.catalog, env, "gc", "dolphin", rom)
        self.assertFalse(plan["available"])
        self.assertEqual(plan["reason"], "EMULATOR_NOT_INSTALLED")

    def test_retroarch_core(self):
        ctx = self._context()
        env, bindir = self._env(ctx)
        cores = self.home / ".config/retroarch/cores"
        cores.mkdir(parents=True)
        (cores / "81_libretro.so").write_bytes(b"wrong")
        core = cores / "mesen_libretro.so"
        core.write_bytes(b"core")
        rom = self.home / "game.nes"
        write(rom, b"rom")
        plan = build_launch_plan(ctx.catalog, env, "nes", "retroarch", rom)
        self.assertTrue(plan["available"], plan)
        self.assertEqual(plan["core"], str(core))
        self.assertEqual(plan["command"][1:3], ["-L", str(core)])
        self.assertEqual(plan["command"][-1], str(rom))

    def test_retroarch_cores_from_a_distro_directory(self):
        """Raspberry Pi OS, Debian and Arch install cores system-wide.

        A cabinet has no flatpak and no RetroArch "online updater" run: `apt
        install retroarch libretro-mesen` puts the core in /usr/lib/libretro,
        and the plan has to find it there or the Pi reports "no core".
        """
        cores = self.home / "usr-libretro"
        cores.mkdir(parents=True)
        core = cores / "mesen_libretro.so"
        core.write_bytes(b"core")
        old = os.environ.get("EMULIBRARY_LIBRETRO_DIR")
        os.environ["EMULIBRARY_LIBRETRO_DIR"] = str(cores)
        self.addCleanup(lambda: os.environ.__setitem__("EMULIBRARY_LIBRETRO_DIR", old)
                        if old is not None else os.environ.pop("EMULIBRARY_LIBRETRO_DIR", None))
        ctx = self._context()
        env, bindir = self._env(ctx)
        rom = self.home / "game.nes"
        write(rom, b"rom")
        plan = build_launch_plan(ctx.catalog, env, "nes", "retroarch", rom)
        self.assertTrue(plan["available"], plan)
        self.assertEqual(plan["core"], str(core))
        self.assertEqual(plan["command"], [str(bindir / "retroarch"), "-L", str(core), str(rom)])

    def test_an_unrelated_core_is_refused(self):
        """Only a Game Boy core is installed; a NES game must not load into it.

        The old fallback took "the first core found", so a cabinet with snes9x and
        mgba installed launched NES and Genesis roms inside mgba — the emulator
        started and the game was wrong.
        """
        ctx = self._context()
        env, _ = self._env(ctx)
        cores = self.home / ".config/retroarch/cores"
        cores.mkdir(parents=True)
        (cores / "mgba_libretro.so").write_bytes(b"core")
        rom = self.home / "game.nes"
        write(rom, b"rom")
        plan = build_launch_plan(ctx.catalog, env, "nes", "retroarch", rom)
        self.assertFalse(plan["available"])
        self.assertEqual(plan["reason"], "CORE_REQUIRED")
        self.assertIn("mesen", plan["message"])

    def test_a_platform_without_a_core_list_still_falls_back(self):
        """The refusal is only for platforms that name their cores.

        A platform the catalogue does not enumerate keeps the old "any core
        present" rule, which is why the rule is a fallback and not a default.
        """
        from emulibrary.core.launch import LaunchSpec, _resolve_core

        ctx = self._context()
        env, _ = self._env(ctx)
        cores = self.home / ".config/retroarch/cores"
        cores.mkdir(parents=True)
        (cores / "anything_libretro.so").write_bytes(b"core")
        spec = LaunchSpec(args=["{rom_path}"], core_required=True, core_args=["-L", "{core_path}"],
                          core_dirs=["{config_home}/retroarch/cores"], platform_cores={})
        core, error, available = _resolve_core(env, spec, "customplat", None, None)
        self.assertIsNone(error)
        self.assertEqual(core.name, "anything_libretro.so")
        self.assertEqual(available, ["anything"])

    def test_xemu_selects_iso_from_folder(self):
        ctx = self._context()
        env, bindir = self._env(ctx)
        folder = self.home / "game"
        folder.mkdir()
        iso = folder / "default.iso"
        iso.write_bytes(b"iso")
        plan = build_launch_plan(ctx.catalog, env, "xbox", "xemu", folder)
        self.assertTrue(plan["available"], plan)
        self.assertEqual(plan["command"], [str(bindir / "xemu"), "-dvd_path", str(iso)])

    def test_shadps5_launches_eboot_from_a_portable_directory(self):
        """shadPS5 is a recompiler, not a disc emulator.

        It wants an installed game folder (eboot.bin), and it writes user/
        beside its working directory — so the plan must not start it inside the
        game folder, which is often a read-only RomM share.
        """
        ctx = self._context()
        env, bindir = self._env(ctx, names=("shadps5",))
        game = self.home / "CUSA00001"
        (game / "sce_sys").mkdir(parents=True)
        write(game / "sce_sys/param.json", b"{}")
        eboot = game / "eboot.bin"
        write(eboot, b"elf")
        plan = build_launch_plan(ctx.catalog, env, "ps4", "shadps5", game)
        self.assertTrue(plan["available"], plan)
        self.assertEqual(plan["command"], [str(bindir / "shadps5"), "-g", str(eboot)])
        self.assertEqual(plan["cwd"], str(self.home / ".local/share/shadps5"))

    def test_ps5_launches_eboot_with_shadps5(self):
        """PS5 uses the same recompiler and the same portable user/ folder."""
        ctx = self._context()
        env, bindir = self._env(ctx, names=("shadps5",))
        game = self.home / "PPSA00001"
        (game / "sce_sys").mkdir(parents=True)
        write(game / "sce_sys/param.json", b"{}")
        eboot = game / "eboot.bin"
        write(eboot, b"elf")
        plan = build_launch_plan(ctx.catalog, env, "ps5", "shadps5", game)
        self.assertTrue(plan["available"], plan)
        self.assertEqual(plan["command"], [str(bindir / "shadps5"), "-g", str(eboot)])
        self.assertEqual(plan["cwd"], str(self.home / ".local/share/shadps5"))

    def test_switch_2_launches_its_rom_with_eden(self):
        ctx = self._context()
        env, bindir = self._env(ctx, names=("eden",))
        rom = self.home / "game.nsp"
        write(rom, b"nsp")
        plan = build_launch_plan(ctx.catalog, env, "switch-2", "eden", rom)
        self.assertTrue(plan["available"], plan)
        self.assertEqual(plan["command"], [str(bindir / "eden"), str(rom)])

    def test_shadps5_windows_contract_matches_linux(self):
        # shadPS5 parses `-g,--game` the same way on every OS (CLI11 in
        # src/command_line.cpp), so Windows inherits the Linux row.
        from emulibrary.core.launch import load_specs
        ctx = self._context()
        linux = load_specs(ctx.catalog, "linux")["shadps5"]
        windows = load_specs(ctx.catalog, "windows")["shadps5"]
        self.assertEqual(windows.args, ["-g", "{rom_path}"])
        self.assertEqual(windows.select, "eboot")
        self.assertEqual(windows.cwd, "{data_home}/shadps5")
        self.assertEqual((windows.args, windows.select, windows.cwd), (linux.args, linux.select, linux.cwd))

    def test_shadps5_refuses_a_pkg(self):
        """A PKG is not a game shadPS5 can open; say so instead of failing later."""
        ctx = self._context()
        env, _ = self._env(ctx, names=("shadps5",))
        pkg = self.home / "CUSA00003-app.pkg"
        write(pkg, b"pkg")
        plan = build_launch_plan(ctx.catalog, env, "ps4", "shadps5", pkg)
        self.assertFalse(plan["available"])
        self.assertEqual(plan["reason"], "ROM_SELECTION_FAILED")
        self.assertIn("PKG", plan["message"])

    def test_rpcs4_opens_its_library_without_a_rom_argument(self):
        """RPCS4's Qt6 GUI takes no game path; adding one would be ignored."""
        ctx = self._context()
        env, bindir = self._env(ctx, names=("rpcs4",))
        game = self.home / "CUSA00002"
        game.mkdir()
        write(game / "eboot.bin", b"elf")
        plan = build_launch_plan(ctx.catalog, env, "ps4", "rpcs4", game)
        self.assertTrue(plan["available"], plan)
        self.assertEqual(plan["command"], [str(bindir / "rpcs4")])
        self.assertEqual(plan["cwd"], str(self.home / ".local/share/RPCS4"))

    def test_foreign_os_has_no_command(self):
        ctx = make_context(self.home)
        env, _ = self._env(ctx)
        from emulibrary.core.osinfo import parse_os_string

        plan = build_launch_plan(
            ctx.catalog, env, "gc", "dolphin", self.home / "game.gcm",
            target=parse_os_string("windows/11"),
        )
        self.assertFalse(plan["available"])
        self.assertEqual(plan["reason"], "FOREIGN_OS")


if __name__ == "__main__":
    unittest.main()
