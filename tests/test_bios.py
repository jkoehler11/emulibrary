from __future__ import annotations

import hashlib
import json
import shutil
import unittest
import zipfile
from pathlib import Path

from emulibrary.core import bios
from tests.helpers import DATA_DIR, cleanup, make_context, make_env, tempdir, write


class BiosTests(unittest.TestCase):
    def setUp(self):
        self.home = tempdir("bios-")
        self.ctx = make_context(self.home)
        self.env = make_env(self.ctx)

    def tearDown(self):
        self.ctx.close()
        cleanup(self.home)

    def test_missing_bios(self):
        result = bios.scan_bios(self.ctx.catalog, "psx", self.env, "duckstation")
        self.assertFalse(result["ready"])
        self.assertEqual(result["summary"]["required_missing"], 1)
        group = result["groups"][0]
        self.assertEqual(group["status"], "missing")
        self.assertTrue(all(file["status"] == "missing" for file in group["files"]))

    def test_hash_mismatch_is_not_ready(self):
        write(
            self.home / ".var/app/org.duckstation.DuckStation/config/duckstation/bios/scph5501.bin",
            b"NOT-A-REAL-BIOS",
        )
        result = bios.scan_bios(self.ctx.catalog, "psx", self.env, "duckstation")
        group = result["groups"][0]
        self.assertFalse(result["ready"])
        self.assertEqual(group["status"], "invalid")
        found = [file for file in group["files"] if file["present"]]
        self.assertEqual(found[0]["name"], "scph5501.bin")
        self.assertEqual(found[0]["status"], "invalid_hash")
        self.assertIn("BIOS_HASH_MISMATCH", {issue["code"] for issue in group["issues"]})

    def test_switch_firmware_is_a_set_of_files(self):
        def firmware():
            result = bios.scan_bios(self.ctx.catalog, "switch", self.env, "ryujinx")
            group = next(group for group in result["groups"] if group["id"] == "switch-firmware")
            return group["files"][0]["status"], result["ready"]

        shared = self.ctx.path_ctx.layout.bios_root / "switch"
        write(shared / "prod.keys", b"keys")
        self.assertEqual(firmware(), ("missing", False))
        write(shared / "0.nca", b"x")
        self.assertEqual(firmware(), ("incomplete", False))
        for number in range(1, 100):
            write(shared / f"{number}.nca", b"x")
        self.assertEqual(firmware(), ("present_unverified", True))
        for path in shared.glob("*.nca"):
            path.unlink()
        for number in range(100):
            write(self.home / f".config/Ryujinx/bis/system/Contents/registered/{number}.nca/00", b"x")
        self.assertEqual(firmware(), ("present_unverified", True))

    def test_case_mismatch_is_reported(self):
        write(
            self.home / ".var/app/org.duckstation.DuckStation/config/duckstation/bios/SCPH5501.BIN",
            b"NOT-A-REAL-BIOS",
        )
        result = bios.scan_bios(self.ctx.catalog, "psx", self.env, "duckstation")
        found = [file for file in result["groups"][0]["files"] if file["present"]][0]
        self.assertTrue(found["case_mismatch"])
        self.assertIn("BIOS_CASE_MISMATCH", {issue["code"] for issue in result["groups"][0]["issues"]})

    def test_unknown_file_name_is_a_name_not_a_path(self):
        # A Windows path keeps its backslashes, so splitting on "/" left the whole
        # path as the "file name": the BIOS dialog showed it and a repair copy
        # aimed at its own source.  Both shapes must yield the file's name.
        self.assertEqual(
            bios._display_name(r"C:\Users\build\EmuLibrary\bios\ps2\SCPH-10000.bin"),
            "SCPH-10000.bin",
        )
        self.assertEqual(
            bios._display_name("/home/james/EmuLibrary/bios/ps2/scph10000.bin"),
            "scph10000.bin",
        )

    def test_valid_hash_with_synthetic_catalog(self):
        content = b"SYNTHETIC-BIOS-CONTENT"
        digest = hashlib.md5(content).hexdigest()
        data_dir = self.home / "data"
        shutil.copytree(DATA_DIR, data_dir)
        bios_data = json.loads((data_dir / "bios.json").read_text())
        for group in bios_data["groups"]:
            if group["id"] == "psx-bios":
                for file in group["files"]:
                    if file["name"] == "scph5501.bin":
                        file["md5"] = [digest]
        (data_dir / "bios.json").write_text(json.dumps(bios_data, indent=2) + "\n")
        ctx = make_context(self.home, data_dir=data_dir)
        try:
            env = make_env(ctx)
            write(
                self.home / ".var/app/org.duckstation.DuckStation/config/duckstation/bios/scph5501.bin",
                content,
            )
            result = bios.scan_bios(ctx.catalog, "psx", env, "duckstation")
            self.assertTrue(result["ready"])
            found = [file for file in result["groups"][0]["files"] if file["present"]][0]
            self.assertEqual(found["status"], "valid")
            self.assertEqual(found["found"]["hash_status"], "match")
        finally:
            ctx.close()

    def test_dreamcast_misplaced_and_packed(self):
        flatpak = self.home / ".var/app/org.flycast.Flycast/data/flycast"
        write(flatpak / "dc_boot.bin", b"0" * 2097152)
        write(flatpak / "dc_flash.bin", b"0" * 131072)
        result = bios.scan_bios(self.ctx.catalog, "dreamcast", self.env, "flycast")
        group = result["groups"][0]
        boot = [file for file in group["files"] if file["name"] == "dc_boot.bin"][0]
        self.assertTrue(boot["misplaced"])
        self.assertIn("BIOS_MISPLACED", {issue["code"] for issue in group["issues"]})

        other = tempdir("bios-zip-")
        try:
            ctx = make_context(other)
            env = make_env(ctx)
            root = other / ".var/app/org.flycast.Flycast/data/flycast"
            root.mkdir(parents=True)
            with zipfile.ZipFile(root / "dc_boot.bin.zip", "w") as archive:
                archive.writestr("dc_boot.bin", b"Z" * 2097152)
            result = bios.scan_bios(ctx.catalog, "dreamcast", env, "flycast")
            boot = [file for file in result["groups"][0]["files"] if file["name"] == "dc_boot.bin"][0]
            self.assertEqual(boot["status"], "packed")
        finally:
            ctx.close()
            cleanup(other)

    def test_ps2_unknown_filename_pattern_satisfies_group(self):
        write(self.home / "Emulation/Emulation/bios/ps2/scph99999.bin", b"PS2" * 1024)
        # The test context has no EmuDeck settings, so point the emulator at an explicit home path.
        ctx = make_context(self.home)
        try:
            env = make_env(ctx)
            # Add the EmuDeck tree to the environment's path context for this case.
            env.path_ctx.emudeck.active_root = self.home / "Emulation/Emulation"
            env.path_ctx.emudeck.bios = self.home / "Emulation/Emulation/bios"
            env.path_ctx.emudeck.saves = self.home / "Emulation/Emulation/saves"
            env.path_ctx.emudeck.roms = self.home / "Emulation/Emulation/roms"
            result = bios.scan_bios(ctx.catalog, "ps2", env, "pcsx2")
            group = result["groups"][0]
            self.assertTrue(group["satisfied"])
            self.assertTrue(group["unknown_matches"])
            self.assertTrue(result["ready"])
        finally:
            ctx.close()

    def test_ps3_firmware_directory(self):
        write(self.home / ".config/rpcs3/dev_flash/vsh/module/test.sprx", b"FW")
        # The directory itself is the requirement.
        result = bios.scan_bios(self.ctx.catalog, "ps3", self.env, "rpcs3")
        group = result["groups"][0]
        self.assertTrue(group["satisfied"])
        self.assertTrue(result["ready"])

    def test_ps3_firmware_pup_satisfies_the_group(self):
        """The file a person actually has is Sony's PS3UPDAT.PUP.

        dev_flash only exists after RPCS3 installs that file, so a report that
        asks for dev_flash alone hides the one thing the person can supply.
        """
        write(self.home / "EmuLibrary/bios/PS3UPDAT.PUP", b"PUP")
        result = bios.scan_bios(self.ctx.catalog, "ps3", self.env, "rpcs3")
        group = result["groups"][0]
        self.assertEqual(group["mode"], "any_of")
        present = [file["name"] for file in group["files"] if file["present"]]
        self.assertEqual(present, ["PS3UPDAT.PUP"])
        self.assertTrue(group["satisfied"])
        self.assertTrue(result["ready"])

    def test_ps3_firmware_accepts_the_spelled_out_name(self):
        # Some sources spell the update file PS3UPDATE.PUP; it is the same file.
        write(self.home / "EmuLibrary/bios/PS3UPDATE.PUP", b"PUP")
        result = bios.scan_bios(self.ctx.catalog, "ps3", self.env, "rpcs3")
        group = result["groups"][0]
        found = [file for file in group["files"] if file["present"]][0]
        self.assertEqual(found["name"], "PS3UPDAT.PUP")
        self.assertTrue(found["found"]["path"].endswith("PS3UPDATE.PUP"))
        self.assertTrue(group["satisfied"])

    def test_xbox_aliases_and_sizes(self):
        root = self.home / ".local/share/xemu"
        write(root / "mcpx_1.0.bin", b"0" * 512)
        write(root / "Complex_4627.bin", b"0" * 1048576)
        result = bios.scan_bios(self.ctx.catalog, "xbox", self.env, "xemu")
        group = result["groups"][0]
        self.assertTrue(group["satisfied"])
        self.assertTrue(result["ready"])


class MissingNamesTests(unittest.TestCase):
    """A "not ready" platform has to say which files are missing."""

    def setUp(self):
        from tests.helpers import cleanup, make_context, make_env, tempdir, write
        self.write = write
        self.cleanup = cleanup
        self.home = tempdir("bios-missing-")
        self.ctx = make_context(self.home)
        self.env = make_env(self.ctx)

    def tearDown(self):
        self.ctx.close()
        self.cleanup(self.home)

    def test_an_empty_saturn_names_both_region_files(self):
        result = bios.scan_bios(self.ctx.catalog, "saturn", self.env, "retroarch")
        self.assertFalse(result["ready"])
        self.assertEqual(sorted(result["missing"]), ["mpr-17933.bin", "sega_101.bin"])

    def test_playstation_reports_its_bios_as_required(self):
        # SwanStation does not boot a disc without a region BIOS; the catalogue
        # said "recommended", so the page read ready while PSX games exited.
        result = bios.scan_bios(self.ctx.catalog, "psx", self.env, "retroarch")
        self.assertFalse(result["ready"])
        self.assertIn("scph5501.bin", result["missing"])

    def test_a_satisfied_platform_reports_nothing_missing(self):
        # Xbox matches its images by size, so a correctly sized file satisfies the
        # group - and a satisfied group must not contribute any missing names.
        root = self.home / ".local/share/xemu"
        self.write(root / "mcpx_1.0.bin", b"0" * 512)
        self.write(root / "Complex_4627.bin", b"0" * 1048576)
        result = bios.scan_bios(self.ctx.catalog, "xbox", self.env, "xemu")
        self.assertTrue(result["ready"])
        self.assertEqual(result["missing"], [])


class FirmwareInTheEmulatorConfigFolderTests(unittest.TestCase):
    """A portable RetroArch keeps firmware in its own system_directory."""

    def setUp(self):
        from tests.helpers import cleanup, make_context, make_env, tempdir, write
        self.write = write
        self.cleanup = cleanup
        self.home = tempdir("bios-extra-")
        self.ctx = make_context(self.home)
        self.env = make_env(self.ctx)

    def tearDown(self):
        self.ctx.close()
        self.cleanup(self.home)

    def test_a_bios_only_in_the_configured_folder_counts_as_present(self):
        root = self.home / "RetroArch-Win64" / "system"
        self.write(root / "sega_101.bin", b"0" * 524288)
        # Beetle Saturn refuses to start without a region BIOS, so the group is
        # required for RetroArch; the catalogue said "recommended" and the app
        # reported a green Saturn page while the core refused to load.
        bare = bios.scan_bios(self.ctx.catalog, "saturn", self.env, "retroarch")
        self.assertFalse(bare["ready"])
        group = bare["groups"][0]
        self.assertEqual(group["level"], "required")
        found = bios.scan_bios(self.ctx.catalog, "saturn", self.env, "retroarch",
                               extra_dirs=[str(root)])
        names = [f["name"] for group in found["groups"] for f in group["files"] if f["present"]]
        self.assertIn("sega_101.bin", names)


class BiosIndexCacheTests(unittest.TestCase):
    """Repeated scans of one BIOS tree must not re-walk it every time."""

    def setUp(self):
        bios.clear_index_cache()
        self.home = tempdir("bios-cache-")

    def tearDown(self):
        bios.clear_index_cache()
        cleanup(self.home)

    def test_reuses_the_index_until_the_tree_changes(self):
        root = self.home / "bios"
        write(root / "scph5501.bin", b"x")
        builds: list[Path] = []
        original = bios._build_index_dir

        def counting(path, *args, **kwargs):
            builds.append(path)
            return original(path, *args, **kwargs)

        bios._build_index_dir = counting
        try:
            first = bios._index_dir(root, "layout")
            self.assertEqual(len(builds), 1)
            self.assertIn("scph5501.bin", first.files)
            second = bios._index_dir(root, "emudeck", "retroarch")
            self.assertEqual(len(builds), 1)
            self.assertEqual(second.source, "emudeck")
            self.assertEqual(second.emulator_id, "retroarch")
            self.assertIn("scph5501.bin", second.files)
            write(root / "added.bin", b"y")
            third = bios._index_dir(root, "layout")
            self.assertEqual(len(builds), 2)
            self.assertIn("added.bin", third.files)
        finally:
            bios._build_index_dir = original

    def test_rewritten_archive_is_reindexed(self):
        root = self.home / "bios"
        root.mkdir(parents=True)
        archive = root / "pack.zip"
        with zipfile.ZipFile(archive, "w") as handle:
            handle.writestr("a.bin", b"a")
        first = bios._index_dir(root, "layout")
        self.assertIn("a.bin", first.zip_members)
        with zipfile.ZipFile(archive, "w") as handle:
            handle.writestr("b.bin", b"longer")
        second = bios._index_dir(root, "layout")
        self.assertIn("b.bin", second.zip_members)
        self.assertNotIn("a.bin", second.zip_members)


if __name__ == "__main__":
    unittest.main()
