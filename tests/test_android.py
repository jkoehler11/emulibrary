"""Android: detection by API level, version-dependent folders, package
detection and intent launch plans."""
from __future__ import annotations

import os
import unittest
from collections import namedtuple
from unittest import mock

from emulibrary.core import saves
from emulibrary.core.detect import detect_emulator, snapshot
from emulibrary.core.installs import build_plan
from emulibrary.core.launch import build_launch_plan, load_specs
from emulibrary.core.osinfo import OsTarget, android_version_for_api, detect_os, parse_os_string
from emulibrary.core.paths import PathContext
from emulibrary.core.util import read_json
from tests.helpers import cleanup, host_path, make_context, tempdir, write

AndroidVer = namedtuple("AndroidVer", "release api_level manufacturer model device is_emulator")


class FakeAndroidPlatform:
    def __init__(self, release: str, api: int):
        self._info = AndroidVer(release, api, "Google", "Pixel", "husky", False)

    def system(self):
        return "Android"

    def machine(self):
        return "aarch64"

    def android_ver(self):
        return self._info


class FakeLinuxPlatform:
    def system(self):
        return "Linux"

    def machine(self):
        return "aarch64"


def android(api: int) -> OsTarget:
    return OsTarget(family="android", distro="android", version=android_version_for_api(api), api_level=api)


class AndroidDetectionTests(unittest.TestCase):
    def test_python_313_reports_android_with_its_api_level(self):
        target = detect_os(platform_module=FakeAndroidPlatform("14", 34))
        self.assertEqual(target.canonical, "android/android/14")
        self.assertEqual(target.api_level, 34)
        self.assertEqual(target.to_dict()["api_level"], 34)

    def test_termux_python_reports_linux_but_build_prop_decides(self):
        root = tempdir("android-root-")
        try:
            write(root / "system/build.prop", "ro.build.version.release=12\nro.build.version.sdk=32\n")
            target = detect_os(root, platform_module=FakeLinuxPlatform())
            self.assertEqual((target.family, target.version, target.api_level), ("android", "12", 32))
        finally:
            cleanup(root)

    def test_api_levels_name_the_versions(self):
        self.assertEqual([android_version_for_api(a) for a in (26, 27, 29, 30, 32, 33, 36, 37, 38)],
                         ["8", "8", "10", "11", "12", "13", "16", "17", "18"])
        self.assertEqual(parse_os_string("android/14").family, "android")
        self.assertEqual(parse_os_string("android").distro, "android")

    def test_sdk_hook_takes_an_optional_release(self):
        with mock.patch.dict(os.environ, {"EMULIBRARY_ANDROID_SDK": "32:12L"}):
            target = detect_os(platform_module=FakeLinuxPlatform())
        self.assertEqual((target.version, target.api_level, target.canonical), ("12", 32, "android/android/12"))

    def test_android_17_is_a_known_os(self):
        from emulibrary.core.osinfo import host_os_known
        from pathlib import Path
        os_data = read_json(Path("data/os.json"))
        self.assertTrue(host_os_known(android(37), os_data))
        self.assertFalse(host_os_known(android(38), os_data))

    def test_os_catalogue_gives_every_version_its_api_levels(self):
        from pathlib import Path
        distro = read_json(Path("data/os.json"))["families"]["android"]["distros"][0]
        self.assertEqual(sorted(distro["api_levels"], key=int), distro["versions"])
        for version in ("10", "11", "13", "14", "15", "16", "17"):
            self.assertTrue(distro["changes"][version], version)


class AndroidHostTests(unittest.TestCase):
    """A fake device: EXTERNAL_STORAGE points at a folder standing in for /storage/emulated/0."""

    def setUp(self):
        self.home = tempdir("android-")
        self.ctx = make_context(self.home)
        self.storage = self.home / "storage"
        self.storage.mkdir()

    def tearDown(self):
        self.ctx.close()
        cleanup(self.home)

    def env(self, api: int, packages: str = "", **extra: str):
        values = {"PATH": "", "EXTERNAL_STORAGE": str(self.storage), "EMULIBRARY_ANDROID_PACKAGES": packages, **extra}
        path_ctx = PathContext.create(home=self.home, env=values, family="android")
        return snapshot(path_ctx, android(api), self.ctx.catalog, path_env=host_path())

    def found(self, env, platform: str, emulator: str) -> dict[str, dict]:
        result = saves.scan_saves(self.ctx.catalog, platform, emulator, env, include_locations=True)
        self.result = result
        return {os.path.relpath(item["path"], self.storage): item for item in result["saves"]}

    def test_android_storage_resolves_only_on_android(self):
        self.assertEqual(self.env(33).path_ctx.expand("{android_storage}/RetroArch")[0], self.storage / "RetroArch")
        linux = PathContext.create(home=self.home, env={"PATH": ""}, family="posix")
        self.assertEqual(linux.expand("{android_storage}/RetroArch")[1], ["android_storage"])

    def test_retroarch_moves_to_its_media_folder_on_android_11(self):
        write(self.storage / "RetroArch/saves/Game (USA).srm", b"\0" * 8)
        write(self.storage / "Android/media/com.retroarch/RetroArch/saves/Other (USA).srm", b"\0" * 8)
        on_10 = self.found(self.env(29), "snes", "retroarch")
        self.assertIn("RetroArch/saves/Game (USA).srm", on_10)
        self.assertNotIn("Android/media/com.retroarch/RetroArch/saves/Other (USA).srm", on_10)
        on_13 = self.found(self.env(33), "snes", "retroarch")
        self.assertIn("RetroArch/saves/Game (USA).srm", on_13)            # with All files access
        self.assertIn("Android/media/com.retroarch/RetroArch/saves/Other (USA).srm", on_13)

    def test_another_apps_android_data_is_private_from_android_11(self):
        write(self.storage / "dolphin-emu/GC/MemoryCardA.USA.raw", b"\0" * 8)
        write(self.storage / "Android/data/org.dolphinemu.dolphinemu/files/GC/MemoryCardB.USA.raw", b"\0" * 8)
        on_10 = self.found(self.env(29), "gc", "dolphin")
        self.assertIn("dolphin-emu/GC/MemoryCardA.USA.raw", on_10)
        self.assertIn("Android/data/org.dolphinemu.dolphinemu/files/GC/MemoryCardB.USA.raw", on_10)

        on_14 = self.found(self.env(34), "gc", "dolphin")
        self.assertEqual(on_14, {})  # legacy folder unused on 11+, Android/data private
        statuses = {loc["id"]: loc for loc in self.result["locations"]}
        self.assertNotIn("dolphin-gc-memcards-android-legacy", statuses)
        self.assertTrue(statuses["dolphin-gc-memcards-android"]["reason"].startswith("ANDROID_APP_PRIVATE"))

        rooted = self.found(self.env(34, EMULIBRARY_ANDROID_FULL_ACCESS="1"), "gc", "dolphin")
        self.assertIn("Android/data/org.dolphinemu.dolphinemu/files/GC/MemoryCardB.USA.raw", rooted)

    def test_ppsspp_private_data_and_a_picked_folder(self):
        # Checked on Android 17: "Skip" keeps the memory stick in Android/data,
        # a picked folder gets <folder>/PSP.
        write(self.storage / "Android/data/org.ppsspp.ppsspp/files/PSP/SAVEDATA/ULUS10041/PARAM.SFO", b"x")
        write(self.storage / "PPSSPP/PSP/SAVEDATA/ULES00151/PARAM.SFO", b"x")
        rooted = self.found(self.env(37, EMULIBRARY_ANDROID_FULL_ACCESS="1"), "psp", "ppsspp")
        self.assertIn("Android/data/org.ppsspp.ppsspp/files/PSP/SAVEDATA/ULUS10041", rooted)
        env = self.env(37)
        result = saves.scan_saves(self.ctx.catalog, "psp", "ppsspp", env,
                                  extra_dirs=[str(self.storage / "PPSSPP/PSP/SAVEDATA")])
        self.assertTrue(any(item["path"].endswith("PPSSPP/PSP/SAVEDATA/ULES00151") for item in result["saves"]),
                        [item["path"] for item in result["saves"]])

    def test_duckstation_keeps_its_user_folder_in_android_data(self):
        write(self.storage / "Android/data/com.github.stenzek.duckstation/files/memcards/shared_card_1.mcd", b"\0" * 8)
        on_10 = self.found(self.env(29), "psx", "duckstation")
        self.assertIn("Android/data/com.github.stenzek.duckstation/files/memcards/shared_card_1.mcd", on_10)
        self.assertEqual(self.found(self.env(37), "psx", "duckstation"), {})

    def test_android_rows_are_inert_off_android(self):
        write(self.storage / "RetroArch/saves/Game (USA).srm", b"\0" * 8)
        linux_ctx = PathContext.create(home=self.home, env={"PATH": "", "EXTERNAL_STORAGE": str(self.storage)},
                                       family="posix")
        env = snapshot(linux_ctx, parse_os_string("linux/arch"), self.ctx.catalog, path_env=host_path())
        result = saves.scan_saves(self.ctx.catalog, "snes", "retroarch", env)
        self.assertFalse(any(str(self.storage) in item["path"] for item in result["saves"]))

    def test_packages_decide_what_is_installed(self):
        env = self.env(34, "com.retroarch.aarch64,org.ppsspp.ppsspp")
        retroarch = detect_emulator(self.ctx.catalog, self.ctx.catalog.emulators["retroarch"], env)
        self.assertTrue(retroarch.installed)
        self.assertEqual(retroarch.installs[0]["variant"], "android:com.retroarch.aarch64")
        self.assertEqual(retroarch.installs[0]["evidence"], "caller")
        self.assertFalse(detect_emulator(self.ctx.catalog, self.ctx.catalog.emulators["dolphin"], env).installed)
        self.assertEqual(env.to_dict()["android"]["packages"], ["com.retroarch.aarch64", "org.ppsspp.ppsspp"])

    def test_flycast_is_used_for_arcade_only_when_chosen(self):
        rom = "/s/roms/arcade/pacman.zip"
        for packages, wanted, expected in (("com.flycast.emulator,com.retroarch", None, "retroarch"),
                                           ("com.flycast.emulator", None, "retroarch"),
                                           ("com.flycast.emulator,com.seleuco.mame4d2024", None, "mame4droid"),
                                           ("com.flycast.emulator,com.retroarch", "flycast", "flycast")):
            with self.subTest(packages=packages, wanted=wanted):
                plan = build_launch_plan(self.ctx.catalog, self.env(36, packages), "arcade", wanted, rom)
                self.assertEqual(plan["emulator"], expected)

    def test_retroarch_plan_is_an_intent_with_a_core(self):
        env = self.env(33, "com.retroarch.aarch64")
        plan = build_launch_plan(self.ctx.catalog, env, "nes", "retroarch", "/storage/emulated/0/ROMs/nes/Game.nes")
        self.assertTrue(plan["available"], plan)
        intent = plan["intent"]
        self.assertEqual(intent["component"],
                         "com.retroarch.aarch64/com.retroarch.browser.retroactivity.RetroActivityFuture")
        self.assertEqual(intent["extras"]["LIBRETRO"],
                         "/data/data/com.retroarch.aarch64/cores/fceumm_libretro_android.so")
        self.assertEqual(intent["extras"]["CONFIGFILE"],
                         f"{self.storage}/Android/data/com.retroarch.aarch64/files/retroarch.cfg")
        # RetroArch that is open quits when it gets another game, and does not come back.
        self.assertEqual(intent["flags"], ["ACTIVITY_CLEAR_TASK"])
        self.assertEqual(plan["command"][:4], ["am", "start", "-n", intent["component"]])
        self.assertIn("-e", plan["command"])
        self.assertFalse(plan["core"]["verified"])
        self.assertTrue(any("All files access" in note for note in plan["notes"]))
        self.assertTrue(any("foreground" in note for note in plan["notes"]))

    def test_every_platform_has_an_emulator_that_can_be_installed_and_started(self):
        """The one a new phone is offered, from its own install page."""
        specs = load_specs(self.ctx.catalog, "android")
        offered = specs["retroarch"].android["core"]["package_cores"]["com.retroarch"]
        self.assertEqual(len(offered), 50)
        for platform in self.ctx.catalog.platforms.values():
            launchable = [i for i in platform.emulator_ids if i in specs]
            if platform.id in {"ps5", "type-x", "solarus"}:      # nothing runs these on Android
                self.assertEqual(launchable, [], platform.id)
                continue
            started = []
            for emulator_id in launchable:
                emulator = self.ctx.catalog.emulators[emulator_id]
                for method in emulator.raw["install_methods"]:
                    if "android" not in method["os"].get("families", []):
                        continue
                    self.assertTrue(method["source"].startswith("https://"), emulator_id)
                    packages = method.get("android_packages") or emulator.android_packages
                    self.assertTrue(set(packages) <= set(emulator.android_packages), emulator_id)
                    plan = build_launch_plan(self.ctx.catalog, self.env(37, packages[0]), platform.id, emulator_id,
                                             "/storage/emulated/0/RomMArcade/roms/x/Game.bin", rom_uri="content://x/Game.bin")
                    if not plan["available"]:
                        self.assertEqual(plan["reason"], "CORE_NOT_IN_BUILD", (platform.id, emulator_id, plan))
                        continue
                    if packages[0] == "com.retroarch":
                        self.assertIn(plan["core"]["name"], offered, platform.id)
                    started.append(emulator_id)
            self.assertTrue(started, f"{platform.id} has no Android emulator that can be installed and started")

    def test_an_installed_core_is_preferred_and_a_missing_one_named(self):
        def plan(platform, packages, cores):
            env = self.env(37, packages, EMULIBRARY_ANDROID_CORES=cores)
            return build_launch_plan(self.ctx.catalog, env, platform, "retroarch", "/storage/emulated/0/G.nes")
        self.assertEqual(plan("nes", "com.retroarch", "com.retroarch=nestopia")["core"],
                         {"name": "nestopia", "verified": True, "missing": False})
        self.assertEqual(plan("nes", "com.retroarch", "com.retroarch=")["core"],
                         {"name": "fceumm", "verified": False, "missing": True})
        # Vectrex has no core in the store build: only the website's plays it.
        self.assertEqual(plan("vectrex", "com.retroarch", "com.retroarch=snes9x")["reason"], "CORE_NOT_IN_BUILD")
        self.assertEqual(plan("vectrex", "com.retroarch,com.retroarch.aarch64", "com.retroarch=")["package"],
                         "com.retroarch.aarch64")
        # F-Droid's com.retroarch is not the store build and takes any core.
        self.assertEqual(plan("vectrex", "com.retroarch", "com.retroarch=*")["core"]["name"], "vecx")

    def test_mame_is_told_the_machine_and_what_the_file_is(self):
        env = self.env(37, "com.seleuco.mame4d2024")
        def intent(platform, name):
            return build_launch_plan(self.ctx.catalog, env, platform, "mame4droid", f"/s/roms/{platform}/{name}",
                                     rom_uri="content://x/g")["intent"]
        coco = intent("trs-80-color-computer", "It's {media}.cas")
        self.assertEqual(coco["data"], "coco")
        self.assertTrue(coco["extras"]["cli_params"].endswith("'cloadm:exec\\n' -cass '/s/roms/trs-80-color-computer/It's {media}.cas'"),
                        coco["extras"]["cli_params"])
        self.assertIn(" -cart '", intent("trs-80-color-computer", "Game.ccc")["extras"]["cli_params"])
        arcade = intent("arcade", "pacman.zip")
        self.assertEqual(arcade["data"], "content://x/g")
        self.assertNotIn("pacman", arcade["extras"]["cli_params"])

    def test_an_emulator_of_installed_titles_needs_the_title_id(self):
        env = self.env(37, "org.vita3k.emulator,com.bachatas4.android")
        vita = build_launch_plan(self.ctx.catalog, env, "psvita", "vita3k", "/s/Game [PCSE00120].vpk")["intent"]
        self.assertEqual(vita["extras_array"], {"AppStartParameters": ["-r", "PCSE00120"]})
        bare = build_launch_plan(self.ctx.catalog, env, "psvita", "vita3k", "/s/Game.vpk")
        self.assertEqual(bare["intent"]["extras_array"], {})
        self.assertTrue(any("title ID" in note for note in bare["notes"]))
        ps4 = build_launch_plan(self.ctx.catalog, env, "ps4", "bachatas4", "/s/Game.pkg")["intent"]
        self.assertTrue(ps4["open_app"])
        self.assertEqual(ps4["extras"], {})

    def test_saf_emulators_need_a_content_uri(self):
        env = self.env(34, "org.ppsspp.ppsspp,com.github.stenzek.duckstation")
        refused = build_launch_plan(self.ctx.catalog, env, "psp", "ppsspp", "/sdcard/ROMs/psp/Game.iso")
        self.assertEqual(refused["reason"], "ROM_URI_REQUIRED")
        uri = "content://com.android.externalstorage.documents/document/primary%3AROMs%2Fpsp%2FGame.iso"
        plan = build_launch_plan(self.ctx.catalog, env, "psp", "ppsspp", "/sdcard/ROMs/psp/Game.iso", rom_uri=uri)
        self.assertEqual((plan["intent"]["action"], plan["intent"]["data"]), ("android.intent.action.VIEW", uri))
        duck = build_launch_plan(self.ctx.catalog, env, "psx", "duckstation", "/sdcard/x.chd", rom_uri=uri)
        self.assertEqual(duck["intent"]["extras"], {"bootPath": uri})
        self.assertEqual(duck["intent"]["extras_bool"], {"resumeState": False})
        self.assertIn("--activity-clear-task", duck["command"])
        self.assertEqual(duck["command"][-3:], ["--ez", "resumeState", "false"])

    def test_no_desktop_launch_leaks_onto_android(self):
        android_specs = load_specs(self.ctx.catalog, "android")
        self.assertNotIn("pcsx2", android_specs)          # no Android row, no Android launch
        self.assertIsNone(load_specs(self.ctx.catalog, "linux")["retroarch"].android)
        env = self.env(34, "")
        plan = build_launch_plan(self.ctx.catalog, env, "ps2", "pcsx2", "/sdcard/x.iso")
        self.assertEqual(plan["reason"], "LAUNCH_NOT_SUPPORTED")

    def test_install_on_android_points_to_the_store(self):
        env = self.env(34, "")
        emulator = self.ctx.catalog.emulators["dolphin"]
        method = next(m for m in emulator.install_methods if m.id == "android")
        plan = build_plan(self.ctx.catalog, emulator, method, env)
        self.assertEqual(plan.reason, "MANUAL_INSTALL_REQUIRED")
        self.assertIn("play.google.com", plan.remediation)
        desktop = [m for m in emulator.install_methods if m.applies_to(env.os)]
        self.assertEqual([m.id for m in desktop], ["android"])


class GoogleTvTests(unittest.TestCase):
    """A TV or TV box: often a 32-bit Android, and never a web browser."""

    def setUp(self):
        self.home = tempdir("android-tv-")
        self.ctx = make_context(self.home)

    def tearDown(self):
        self.ctx.close()
        cleanup(self.home)

    def env(self, abis: str, tv: str, device: str):
        facts = {"EMULIBRARY_ANDROID_SDK": "34:14", "EMULIBRARY_ANDROID_ABIS": abis,
                 "EMULIBRARY_ANDROID_TV": tv, "EMULIBRARY_ANDROID_DEVICE": device}
        with mock.patch.dict(os.environ, facts):
            target = detect_os(platform_module=FakeLinuxPlatform())
        path_ctx = PathContext.create(home=self.home, env={"PATH": "", "EMULIBRARY_ANDROID_PACKAGES": ""}, family="android")
        return snapshot(path_ctx, target, self.ctx.catalog, path_env=host_path())

    def methods(self, env, emulator: str) -> dict[str, dict]:
        status = detect_emulator(self.ctx.catalog, self.ctx.catalog.emulators[emulator], env)
        self.state = status.install_state
        return {method["id"]: method for method in status.methods}

    def test_a_32_bit_box_gets_only_what_runs_on_it(self):
        env = self.env("armeabi-v7a,armeabi", "tv", "kirkwood")
        self.assertEqual((env.device.device_id, env.device.confidence), ("google-tv-streamer", "high"))
        self.assertTrue(env.os.to_dict()["tv"])
        self.assertFalse(any(method["applicable"] for method in self.methods(env, "dolphin").values()))
        self.assertEqual(self.state, "unsupported_cpu")
        website = self.methods(env, "retroarch")["android-website"]
        self.assertEqual(website["apk"]["package"], "com.retroarch.ra32")
        self.assertFalse(website["needs_browser"])
        plan = build_launch_plan(self.ctx.catalog, env, "gc", None, "/sdcard/a.iso")
        self.assertEqual(plan["reason"], "NO_EMULATOR")
        self.assertIn("armeabi-v7a", plan["message"])

    def test_a_tv_offers_no_page_it_cannot_open(self):
        env = self.env("arm64-v8a,armeabi-v7a", "1", "songshan")
        self.assertEqual(env.device.device_id, "google-tv")
        armsx2 = [key for key, method in self.methods(env, "armsx2").items() if method["applicable"]]
        self.assertEqual(armsx2, ["android-github"])
        self.assertTrue(self.methods(env, "eden")["android"]["needs_browser"])

    def test_a_phone_is_as_it_was(self):
        env = self.env("arm64-v8a,armeabi-v7a", "0", "akita")
        self.assertEqual(env.device.device_id, "android-device")
        self.assertIn("android", self.methods(env, "armsx2"))
        self.assertFalse(self.methods(env, "eden")["android"]["needs_browser"])

    def test_every_apk_row_is_complete(self):
        def problems():
            return {issue["code"] for issue in self.ctx.catalog.errors()} & {"APK_ABIS", "APK_PACKAGE", "APK_SOURCE", "ANDROID_ABIS"}
        self.assertEqual(problems(), set())
        rows = next(m for m in self.ctx.catalog.emulators["ppsspp"].install_methods if m.apk).apk
        whole = dict(rows[0])
        try:
            rows[0].update(sha256="", package="com.example", abis=["mips"])
            self.assertEqual(problems(), {"APK_ABIS", "APK_PACKAGE", "APK_SOURCE"})
        finally:
            rows[0].update(whole)


if __name__ == "__main__":
    unittest.main()
