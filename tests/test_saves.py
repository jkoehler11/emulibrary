from __future__ import annotations

import struct
import unittest
from pathlib import Path

from emulibrary.core import saves
from emulibrary.core.errors import EmuError
from tests.helpers import cleanup, emudeck_layout, make_context, make_env, tempdir, write


class SaveTests(unittest.TestCase):
    def setUp(self):
        self.home = tempdir("saves-")
        self.active = emudeck_layout(self.home)
        self.roms = self.active / "roms"
        self._fixture()
        self.ctx = make_context(self.home, rom_dirs=[self.roms])
        self.env = make_env(self.ctx)

    def tearDown(self):
        self.ctx.close()
        cleanup(self.home)

    def _fixture(self):
        home = self.home
        ra = home / ".var/app/org.libretro.RetroArch/config/retroarch"
        write(ra / "saves/snes/Game (USA).srm", b"RA-A")
        write(ra / "saves/snes/Game (USA) (En,Fr).srm", b"RA-B")
        write(ra / "states/snes/Game (USA).state", b"STATE")
        write(self.active / "saves/retroarch/saves/psx/Emu Game.srm", b"EMU")

        duck = home / ".var/app/org.duckstation.DuckStation/config/duckstation"
        write(duck / "memcards/Game.mcd", b"OLD-CARD")
        write(duck / "bios/scph5501.bin", b"NOT-A-REAL-BIOS")

        dolphin = home / ".var/app/org.DolphinEmu.dolphin-emu/data/dolphin-emu"
        write(dolphin / "GC/MemoryCardA.USA.raw", b"GC-CARD")
        write(dolphin / "StateSaves/Game.sav", b"GC-STATE")

        write(self.roms / "snes/Game (USA).sfc", b"ROM-A")
        write(self.roms / "snes/Game (USA) (En,Fr).sfc", b"ROM-B")
        write(self.roms / "gba/Game.gba", b"ROM-GBA")
        write(self.roms / "gba/Game.sav", b"GBA-SAVE")

        write(home / ".var/app/org.ppsspp.PPSSPP/config/ppsspp/PSP/SAVEDATA/ULUS10041/DATA.BIN", b"PSP-SAVE")
        write(home / ".var/app/org.ppsspp.PPSSPP/config/ppsspp/PSP/SAVEDATA/ULUS10041/ICON0.PNG", b"ICON")

        write(
            home / ".var/app/org.azahar_emu.Azahar/data/azahar-emu/sdmc/Nintendo 3DS/abc/title/0004000000155100/data/00000001.sav",
            b"3DS-SAVE",
        )

        # Ryujinx: save directories are save-data ids, and imkvdb.arc is the
        # only place that says which title each one belongs to.
        ryu = home / ".config/Ryujinx"
        title_id = 0x0100152000022000
        entry = bytearray(0x8C)
        entry[0:4] = b"IMEN"
        struct.pack_into("<Q", entry, 0x0C, title_id)
        struct.pack_into("<Q", entry, 0x4C, 10)
        write(ryu / "bis/system/save/8000000000000000/0/imkvdb.arc", b"IMKV" + bytes(entry))
        write(ryu / "bis/user/save/000000000000000A/0/main", b"SWITCH-SAVE")
        write(self.roms / "switch/Game.nsp", b"SWITCH-ROM")

    def test_retroarch_saves_exact_rom_keys(self):
        result = saves.list_saves_for_platform(self.ctx.catalog, "snes", self.env, emulator_id="retroarch")
        keys = {item["rom_key"] for item in result["saves"]}
        self.assertEqual(keys, {"Game (USA)", "Game (USA) (En,Fr)", "Emu Game"})
        self.assertEqual(result["count"], 3)
        self.assertFalse(any(item["kind"] == "state" for item in result["saves"]))

    def test_rom_key_matching_is_exact(self):
        result = saves.list_saves_for_platform(self.ctx.catalog, "snes", self.env, emulator_id="retroarch")
        exact = [item for item in result["saves"] if item["rom_key"] == "Game (USA)"]
        self.assertEqual(len(exact), 1)
        self.assertEqual(exact[0]["filename"], "Game (USA).srm")

    def test_states_are_separate(self):
        result = saves.list_saves_for_platform(
            self.ctx.catalog, "snes", self.env, emulator_id="retroarch", kinds={"state"},
        )
        self.assertEqual(result["count"], 1)
        self.assertTrue(result["saves"][0]["filename"].endswith(".state"))

    def test_memory_card_scope(self):
        result = saves.list_saves_for_platform(self.ctx.catalog, "psx", self.env, emulator_id="duckstation")
        self.assertEqual(result["count"], 1)
        card = result["saves"][0]
        self.assertEqual(card["kind"], "memory_card")
        self.assertEqual(card["scope"], "card")
        self.assertEqual(card["rom_key"], "Game")

    def test_get_save_by_id(self):
        result = saves.list_saves_for_platform(self.ctx.catalog, "gc", self.env, emulator_id="dolphin")
        self.assertGreater(result["count"], 0)
        item = result["saves"][0]
        fetched = saves.get_save(self.ctx.catalog, item["id"], self.env)
        self.assertEqual(fetched["path"], item["path"])
        self.assertTrue(Path(fetched["path"]).exists())

    def test_checksum_and_duplicate_detection(self):
        write(self.home / ".var/app/org.libretro.RetroArch/config/retroarch/saves/snes/Copy.srm", b"RA-B")
        result = saves.list_saves_for_platform(
            self.ctx.catalog, "snes", self.env, emulator_id="retroarch", checksum=True,
        )
        by_name = {item["filename"]: item for item in result["saves"]}
        self.assertTrue(by_name["Copy.srm"]["sha256"])
        copy = by_name["Copy.srm"]
        original = by_name["Game (USA) (En,Fr).srm"]
        # Filesystem iteration order differs by platform/python; either side
        # may be the canonical duplicate, but exactly one must point at the other.
        self.assertTrue(
            copy.get("duplicate_of") == original["id"]
            or original.get("duplicate_of") == copy["id"]
        )

    def test_rom_adjacent_and_orphan(self):
        result = saves.list_saves_for_platform(self.ctx.catalog, "gba", self.env, emulator_id="mgba")
        self.assertEqual(result["count"], 1)
        item = result["saves"][0]
        self.assertEqual(item["rom_key"], "Game")
        self.assertFalse(item["orphan"])
        write(self.roms / "gba/Missing.sav", b"ORPHAN")
        result = saves.list_saves_for_platform(self.ctx.catalog, "gba", self.env, emulator_id="mgba")
        orphan = [item for item in result["saves"] if item["rom_key"] == "Missing"][0]
        self.assertTrue(orphan["orphan"])

    def test_psp_directory_save(self):
        result = saves.list_saves_for_platform(self.ctx.catalog, "psp", self.env, emulator_id="ppsspp")
        self.assertEqual(result["count"], 1)
        item = result["saves"][0]
        self.assertTrue(item["is_dir"])
        self.assertEqual(item["rom_key"], "ULUS10041")
        self.assertEqual(item["file_count"], 2)

    def test_3ds_title_save(self):
        result = saves.list_saves_for_platform(self.ctx.catalog, "3ds", self.env, emulator_id="azahar")
        self.assertEqual(result["count"], 1)
        item = result["saves"][0]
        self.assertEqual(item["game_id"], "0004000000155100")
        self.assertEqual(item["title_id"], "0004000000155100")

    def test_flycast_vmu_is_found_however_new_flycast_names_it(self):
        """Flycast writes `<product>_vmu_save_A1.bin`, not `<product>.vmu`."""
        write(self.home / ".var/app/org.flycast.Flycast/data/flycast/T40301N_00_vmu_save_A1.bin", b"VMU")
        write(self.home / ".var/app/org.flycast.Flycast/data/flycast/dc_nvmem.bin", b"NVMEM")
        result = saves.list_saves_for_platform(self.ctx.catalog, "dreamcast", self.env,
                                               emulator_id="flycast")
        self.assertEqual(result["count"], 1, [item["filename"] for item in result["saves"]])
        item = result["saves"][0]
        self.assertEqual(item["filename"], "T40301N_00_vmu_save_A1.bin")
        self.assertEqual(item["kind"], "memory_card")
        self.assertEqual(item["format"], "vmu")
        # A VMU is named after the game's product code, not the ROM's name, so no
        # name match exists and the save is offered for an explicit binding.
        self.assertTrue(item["rom_key"].startswith("T40301N"), item["rom_key"])

    def test_retroarch_vmus_belong_to_the_dreamcast(self):
        """RetroArch keeps every system in one folder, so the row says whose a card is."""
        folder = self.home / ".var/app/org.libretro.RetroArch/config/retroarch/saves"
        names = {"MK-51035.A1.bin", "MK-51035.D2.bin", "T40301N_vmu_save_A1.bin"}
        for name in names:
            write(folder / "Flycast" / name, b"VMU")
        write(folder / "Flycast/other.bin", b"NOT A CARD")
        scan = lambda platform: saves.list_saves_for_platform(
            self.ctx.catalog, platform, self.env, emulator_id="retroarch")["saves"]
        cards = scan("dreamcast")
        self.assertEqual({item["filename"] for item in cards if item["filename"].endswith(".bin")}, names)
        for item in cards:
            if item["filename"] in names:
                self.assertEqual((item["kind"], item["format"], item["platform_scope"]),
                                 ("memory_card", "vmu", "specific"))
        self.assertFalse([item for item in scan("snes") if item["filename"].endswith(".bin")])

    def test_import_memory_card_auto_with_backup(self):
        target = self.home / ".var/app/org.duckstation.DuckStation/config/duckstation/memcards/Game.mcd"
        result = saves.import_save(
            self.ctx.catalog, "psx", "duckstation", self.env, b"NEW-CARD", filename="Game.mcd",
        )
        self.assertEqual(result["kind"], "memory_card")
        self.assertEqual(target.read_bytes(), b"NEW-CARD")
        self.assertIsNotNone(result["backup"])
        self.assertTrue(Path(result["backup"]["manifest"]).is_file())

    def test_import_conflict_fail(self):
        with self.assertRaises(EmuError) as raised:
            saves.import_save(
                self.ctx.catalog, "psx", "duckstation", self.env, b"NEW", filename="Game.mcd",
                conflict="fail",
            )
        self.assertEqual(raised.exception.code, "SAVE_EXISTS")

    def test_import_dry_run_does_not_write(self):
        target = self.home / ".var/app/org.duckstation.DuckStation/config/duckstation/memcards/New.mcd"
        result = saves.import_save(
            self.ctx.catalog, "psx", "duckstation", self.env, b"NEW", filename="New.mcd",
            dry_run=True,
        )
        self.assertTrue(result["dry_run"])
        self.assertFalse(target.exists())

    def test_import_rom_adjacent(self):
        result = saves.import_save(
            self.ctx.catalog, "gba", "mgba", self.env, b"NEW-GBA", rom_key="Game",
            rom_dir=str(self.roms / "gba"),
        )
        self.assertEqual(result["target"]["path"], str(self.roms / "gba/Game.sav"))
        self.assertEqual((self.roms / "gba/Game.sav").read_bytes(), b"NEW-GBA")

    def test_import_rom_dir_must_be_configured(self):
        outside = self.home / "outside"
        outside.mkdir()
        with self.assertRaises(EmuError) as raised:
            saves.import_save(
                self.ctx.catalog, "gba", "mgba", self.env, b"X", rom_key="Game",
                rom_dir=str(outside),
            )
        self.assertEqual(raised.exception.code, "ROM_DIR_NOT_ALLOWED")

    def test_directory_import_is_rejected(self):
        with self.assertRaises(EmuError) as raised:
            saves.import_save(
                self.ctx.catalog, "psp", "ppsspp", self.env, b"X", filename="ULUS10041/DATA.BIN",
            )
        self.assertIn(raised.exception.code, {"SAVE_TARGET_MISSING", "SAVE_DIRECTORY_MISSING"})


    def test_switch_save_uses_imkvdb_title_id(self):
        result = saves.list_saves_for_platform(
            self.ctx.catalog, "switch", self.env, emulator_id="ryujinx",
        )
        self.assertEqual(result["count"], 1)
        item = result["saves"][0]
        self.assertTrue(item["is_dir"])
        self.assertEqual(item["title_id"], "0100152000022000")
        self.assertEqual(item["rom_key"], "0100152000022000")
        self.assertEqual(item["filename"], "0100152000022000")
        self.assertEqual(Path(item["path"]).name, "0")


    def test_a_configured_save_folder_is_scanned(self):
        # RetroArch's `savefile_directory` can point anywhere; the app reads it
        # and hands the folder in, because no catalogue row can describe a
        # portable install's own `:\saves`.
        extra = self.home / "RetroArch-Win64" / "saves" / "mGBA"
        write(extra / "Fire Emblem (USA).srm", b"SRM")
        result = saves.scan_saves(
            self.ctx.catalog, "gba", "retroarch", self.env,
            kinds={"save"}, extra_dirs=[str(self.home / "RetroArch-Win64" / "saves")],
        )
        names = {Path(item["path"]).name for item in result["saves"]}
        self.assertIn("Fire Emblem (USA).srm", names)


    def test_pcsx2_memory_cards_come_from_its_configured_folder(self):
        # EmuDeck points PCSX2's Folders/MemoryCards at `saves/pcsx2/saves`,
        # not the `memcards/` the catalogue's EmuDeck row expects.  Only the
        # emulator's own config says which folder it will open.
        cards = self.active / "saves" / "pcsx2" / "saves"
        write(cards / "Mcd001.ps2", b"CARD")
        write(
            self.home / ".config/PCSX2/inis/PCSX2.ini",
            "[Folders]\nMemoryCards = %s\n" % cards,
        )
        result = saves.list_saves_for_platform(
            self.ctx.catalog, "ps2", self.env, emulator_id="pcsx2", include_locations=True,
        )
        self.assertEqual(result["count"], 1)
        card = result["saves"][0]
        self.assertEqual(card["kind"], "memory_card")
        self.assertEqual(card["filename"], "Mcd001.ps2")
        self.assertEqual(Path(card["path"]), cards / "Mcd001.ps2")
        configured = [loc for loc in result["by_emulator"][0]["locations"]
                      if loc.get("id") == "pcsx2-memcards-configured"]
        self.assertEqual(len(configured), 1)
        self.assertTrue(configured[0]["configured"])
        self.assertEqual(Path(configured[0]["path"]), cards)
        fetched = saves.get_save(self.ctx.catalog, card["id"], self.env)
        self.assertEqual(Path(fetched["path"]), cards / "Mcd001.ps2")

    def test_pcsx2_relative_memory_card_folder_is_under_its_data_root(self):
        cards = self.home / ".config/PCSX2/cards"
        write(cards / "Mcd002.mcd", b"CARD2")
        write(
            self.home / ".config/PCSX2/inis/PCSX2.ini",
            "[Folders]\nMemoryCards = cards\n",
        )
        result = saves.list_saves_for_platform(
            self.ctx.catalog, "ps2", self.env, emulator_id="pcsx2",
        )
        self.assertEqual([item["filename"] for item in result["saves"]], ["Mcd002.mcd"])

    def test_pcsx2_without_a_configured_folder_keeps_the_catalogue_locations(self):
        result = saves.list_saves_for_platform(
            self.ctx.catalog, "ps2", self.env, emulator_id="pcsx2", include_locations=True,
        )
        self.assertEqual(result["count"], 0)
        ids = {loc["id"] for loc in result["by_emulator"][0]["locations"]}
        self.assertIn("pcsx2-memcards-native", ids)
        self.assertNotIn("pcsx2-memcards-configured", ids)

if __name__ == "__main__":
    unittest.main()
