from __future__ import annotations

import io
import json
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

from emulibrary.core.cheevos import (
    Cheevos,
    connect_account,
    read_values,
    spec_for,
    verify_token,
)
from emulibrary.core.errors import EmuError
from tests.helpers import cleanup, make_context, make_env, tempdir, write

RA = {
    "org.libretro.RetroArch": {"app_id": "org.libretro.RetroArch", "version": "1.22.2",
                               "branch": "stable", "installation": "user"},
    "org.DolphinEmu.dolphin-emu": {"app_id": "org.DolphinEmu.dolphin-emu", "version": "2609b",
                                   "branch": "stable", "installation": "user"},
    "net.pcsx2.PCSX2": {"app_id": "net.pcsx2.PCSX2", "version": "2.4.0",
                        "branch": "stable", "installation": "user"},
    "org.ppsspp.PPSSPP": {"app_id": "org.ppsspp.PPSSPP", "version": "1.20",
                          "branch": "stable", "installation": "user"},
    "org.flycast.Flycast": {"app_id": "org.flycast.Flycast", "version": "2.7",
                            "branch": "stable", "installation": "user"},
    "org.duckstation.DuckStation": {"app_id": "org.duckstation.DuckStation", "version": "0.1",
                                    "branch": "stable", "installation": "user"},
}

RETROARCH_CFG = '''\
video_driver = "vulkan"
cheevos_enable = "false"
cheevos_username = ""
cheevos_token = ""
cheevos_hardcore_mode_enable = "false"
cheevos_leaderboards_enable = "true"
'''

DOLPHIN_MAIN = '''\
[General]
ConfirmStop = False
[Display]
Fullscreen = True
'''

DOLPHIN_ACH = '''\
[Achievements]
Enabled = False
HardcoreEnabled = False
Username =
ApiToken =
'''

PPSSPP_INI = '''\
[General]
FirstRun = False
[Achievements]
AchievementsEnable = False
AchievementsUserName =
AchievementsToken =
AchievementsChallengeMode = False
'''

PCSX2_INI = '''\
[UI]
SettingsVersion = 1
[Achievements]
Enabled = false
ChallengeMode = false
Notifications = true
'''

PCSX2_SECRETS = '''\
[Achievements]
Token =
[Login]
Password = keep-me
'''

FLYCAST_CFG = '''\
[achievements]
Enabled = no
HardcoreMode = no
HostUrl =
Token =
UserName =

[audio]
VmuSound = no
'''

DUCKSTATION_INI = '''\
[Cheevos]
Enabled = false
ChallengeMode = false
SoundEffects = true
'''


class _Response(io.BytesIO):
    def __init__(self, body: str, status: int = 200):
        super().__init__(body.encode())
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def login_body(token: str = "runtime-token", user: str = "James") -> str:
    return json.dumps({
        "Success": True, "User": user, "Token": token, "Score": 1200,
        "SoftcoreScore": 1300, "Messages": 2, "AccountType": "Registered",
    })


class SpecTests(unittest.TestCase):
    def setUp(self):
        self.home = tempdir("cheevos-spec-")
        self.ctx = make_context(self.home)

    def tearDown(self):
        self.ctx.close()
        cleanup(self.home)

    def test_every_verified_emulator_carries_a_block(self):
        ids = {emu.id for emu in self.ctx.catalog.emulators.values() if spec_for(emu)}
        self.assertEqual(ids, {"retroarch", "dolphin", "pcsx2", "ppsspp",
                               "duckstation", "flycast"})

    def test_an_emulator_without_a_block_is_unsupported(self):
        self.assertIsNone(spec_for(self.ctx.catalog.emulators["mame"]))

    def test_sections_match_each_emulator(self):
        self.assertIsNone(spec_for(self.ctx.catalog.emulators["retroarch"]).section)
        dolphin = spec_for(self.ctx.catalog.emulators["dolphin"])
        self.assertEqual(dolphin.section, "Achievements")
        self.assertEqual(dolphin.target.id, "dolphin-achievements",
                         "Dolphin reads RetroAchievements.ini, not Dolphin.ini")

    def test_flycast_points_at_its_achievements_section(self):
        flycast = spec_for(self.ctx.catalog.emulators["flycast"])
        self.assertEqual(flycast.section, "achievements")
        self.assertEqual(flycast.fields, {"username": "UserName", "token": "Token",
                                          "enabled": "Enabled", "hardcore": "HardcoreMode"})
        self.assertEqual((flycast.enabled, flycast.disabled), ("yes", "no"))

    def test_duckstation_names_its_section_and_cipher(self):
        duckstation = spec_for(self.ctx.catalog.emulators["duckstation"])
        self.assertEqual(duckstation.section, "Cheevos")
        self.assertEqual(duckstation.target.id, "duckstation-settings")
        self.assertEqual(duckstation.token_cipher, "duckstation")

    def test_retroarch_names_the_cores_that_report_achievements(self):
        retroarch = spec_for(self.ctx.catalog.emulators["retroarch"])
        self.assertIn("flycast", retroarch.cores["dreamcast"])
        self.assertIn("mednafen_saturn", retroarch.cores["saturn"])
        self.assertNotIn("nestopia", retroarch.cores["nes"])
        self.assertNotIn("bsnes", retroarch.cores["snes"])
        self.assertNotIn("mame", retroarch.cores["arcade"])
        self.assertNotIn("pcsx_rearmed", retroarch.cores["psx"])

    def test_retroarch_covers_the_platforms_retroachievements_supports(self):
        """The core map is the whole supported list, not a handful of consoles."""
        retroarch = spec_for(self.ctx.catalog.emulators["retroarch"])
        for platform, core in (
            ("atari2600", "stella"), ("gamegear", "genesis_plus_gx"),
            ("3do", "opera"), ("jaguar", "virtualjaguar"), ("lynx", "handy"),
            ("intellivision", "freeintv"), ("fairchild-channel-f", "freechaf"),
            ("odyssey-2", "o2em"), ("videopac-g7400", "o2em"),
            ("arcadia-2001", "amiarcadia"), ("colecovision", "bluemsx"),
            ("acpc", "cap32"), ("amstrad-gx4000", "cap32"),
            ("pc-8800-series", "quasi88"), ("pc-fx", "mednafen_pcfx"),
            ("neo-geo-cd", "neocd"), ("neo-geo-pocket", "mednafen_ngp"),
            ("mega-duck-slash-cougar-boy", "sameduck"),
            ("pokemon-mini", "pokemini"), ("virtualboy", "mednafen_vb"),
            ("wonderswan", "mednafen_wswan"), ("vectrex", "vecx"),
            ("wasm-4", "wasm4"), ("supervision", "potator"),
            ("arduboy", "arduous"), ("atari7800", "prosystem"),
            ("sega32", "picodrive"), ("sg1000", "genesis_plus_gx"),
        ):
            self.assertIn(platform, retroarch.cores, platform)
            self.assertIn(core, retroarch.cores[platform], platform)

    def test_a_platform_retroachievements_does_not_cover_stays_unsupported(self):
        """Computers and MAME-only boards are not guessed into the map."""
        retroarch = spec_for(self.ctx.catalog.emulators["retroarch"])
        for platform in ("atari5200", "c64", "amiga", "zxs", "dos", "3ds",
                         "ps2", "atari800", "pc-9800-series", "philips-cd-i",
                         "segacd32", "64dd"):
            self.assertNotIn(platform, retroarch.cores, platform)

    def test_the_map_follows_the_console_into_each_core(self):
        """Support is per core: one console, several cores, and one writer."""
        cores = spec_for(self.ctx.catalog.emulators["retroarch"]).cores
        self.assertEqual(cores["nintendo-dsi"], ["melondsds"],
                         "DeSmuME and melonDS cannot report DSi memory")
        self.assertEqual(cores["fds"], ["mesen"],
                         "FCEUmm, QuickNES and Nestopia do not expose FDS RAM")
        self.assertNotIn("gearsystem", cores["sg1000"], "SG-1000 memory is not exposed")
        self.assertNotIn("smsplus", cores["sms"])
        self.assertNotIn("mednafen_pce", cores["tg16"], "Beetle PCE does not expose PCE RAM")
        self.assertNotIn("kronos", cores["saturn"])
        self.assertEqual(cores["neogeoaes"], ["fbneo"], "Flycast does not run Neo Geo")
        self.assertEqual(cores["n64"], ["mupen64plus_next", "parallel_n64"])

    def test_a_supported_platform_launches_an_achievement_core_first(self):
        """The core this app would pick is one RetroAchievements accepts."""
        from emulibrary.core.launch import load_specs
        cores = spec_for(self.ctx.catalog.emulators["retroarch"]).cores
        platform_cores = load_specs(self.ctx.catalog)["retroarch"].platform_cores
        for platform, supported in cores.items():
            preferred = platform_cores.get(platform) or []
            if not preferred:
                continue
            self.assertIn(preferred[0], supported,
                          f"{platform} would launch {preferred[0]}, which cannot report achievements")

    def test_an_emulator_retroachievements_does_not_support_says_why(self):
        raw = self.ctx.catalog.emulators["mame"].raw["retroachievements"]
        self.assertIs(raw["supported"], False)
        self.assertIn("MAME", raw["reason"])

    def test_secret_stores_are_named_in_the_catalogue(self):
        pcsx2 = spec_for(self.ctx.catalog.emulators["pcsx2"])
        self.assertEqual(pcsx2.token_store,
                         {"file": "secrets.ini", "section": "Achievements", "key": "Token"})
        ppsspp = spec_for(self.ctx.catalog.emulators["ppsspp"])
        self.assertEqual(ppsspp.token_store, {"file": "ppsspp_retroachievements.dat",
                                              "section": "", "key": ""})


class ParseTests(unittest.TestCase):
    def test_cfg_values_are_unquoted(self):
        values = read_values(RETROARCH_CFG, "cfg", None,
                             ["cheevos_enable", "cheevos_username", "cheevos_token"])
        self.assertEqual(values["cheevos_username"], "")
        self.assertEqual(values["cheevos_enable"], "false")

    def test_ini_values_are_read_from_their_own_section(self):
        text = DOLPHIN_ACH.replace("Username =\n", "Username = james\n")
        values = read_values(text, "ini", "Achievements", ["Username", "Fullscreen", "Enabled"])
        self.assertEqual(values["Username"], "james")
        self.assertNotIn("Fullscreen", values, "a key outside the section must not be read")

    def test_missing_file_or_key_is_empty(self):
        self.assertEqual(read_values("", "ini", "Achievements", ["Username"]), {})


class ConnectTests(unittest.TestCase):
    def test_a_password_is_exchanged_for_a_login_token(self):
        with mock.patch("emulibrary.core.cheevos.urllib.request.urlopen",
                        return_value=_Response(login_body())) as open_url:
            account = connect_account("James", "hunter2")
        request = open_url.call_args.args[0]
        self.assertEqual(request.get_method(), "POST")
        self.assertIn("r=login2", request.data.decode())
        self.assertIn("p=hunter2", request.data.decode())
        self.assertEqual(account["token"], "runtime-token")
        self.assertEqual(account["username"], "James")
        self.assertEqual(account["profile"]["points"], 1200)

    def test_an_existing_token_is_validated_through_the_token_parameter(self):
        with mock.patch("emulibrary.core.cheevos.urllib.request.urlopen",
                        return_value=_Response(login_body("fresh-token"))) as open_url:
            account = verify_token("James", "old-token")
        self.assertIn("t=old-token", open_url.call_args.args[0].data.decode())
        self.assertEqual(account["token"], "fresh-token")

    def test_a_rejected_password_keeps_the_server_message(self):
        body = json.dumps({"Success": False,
                           "Error": "Invalid user/password combination. Please try again."})
        error = urllib.error.HTTPError("https://x", 401, "Unauthorized", {}, io.BytesIO(body.encode()))
        with mock.patch("emulibrary.core.cheevos.urllib.request.urlopen", side_effect=error):
            with self.assertRaises(EmuError) as caught:
                connect_account("James", "wrong")
        self.assertEqual(caught.exception.code, "CHEEVOS_LOGIN_REJECTED")
        self.assertEqual(caught.exception.http_status, 401)
        self.assertIn("Invalid user/password", caught.exception.message)

    def test_an_unreachable_server_is_a_502(self):
        error = urllib.error.URLError("no network")
        with mock.patch("emulibrary.core.cheevos.urllib.request.urlopen", side_effect=error):
            with self.assertRaises(EmuError) as caught:
                connect_account("James", "hunter2")
        self.assertEqual(caught.exception.code, "CHEEVOS_UNREACHABLE")
        self.assertEqual(caught.exception.http_status, 502)

    def test_a_success_without_a_token_is_not_a_login(self):
        with mock.patch("emulibrary.core.cheevos.urllib.request.urlopen",
                        return_value=_Response(json.dumps({"Success": True, "User": "James"}))):
            with self.assertRaises(EmuError) as caught:
                connect_account("James", "hunter2")
        self.assertEqual(caught.exception.code, "CHEEVOS_BAD_RESPONSE")


class WriteTests(unittest.TestCase):
    def setUp(self):
        self.home = tempdir("cheevos-write-")
        self.ctx = make_context(self.home)
        self.env = make_env(self.ctx)
        self.env.flatpak_apps = dict(RA)
        self.cheevos = Cheevos(self.ctx.catalog, self.env)
        base = self.home / ".var/app"
        self.retroarch = write(base / "org.libretro.RetroArch/config/retroarch/retroarch.cfg",
                               RETROARCH_CFG)
        self.dolphin_main = write(base / "org.DolphinEmu.dolphin-emu/config/dolphin-emu/Dolphin.ini",
                                  DOLPHIN_MAIN)
        self.dolphin = write(base / "org.DolphinEmu.dolphin-emu/config/dolphin-emu/RetroAchievements.ini",
                             DOLPHIN_ACH)
        self.pcsx2 = write(base / "net.pcsx2.PCSX2/config/PCSX2/inis/PCSX2.ini", PCSX2_INI)
        self.pcsx2_secrets = write(base / "net.pcsx2.PCSX2/config/PCSX2/inis/secrets.ini",
                                   PCSX2_SECRETS)
        self.ppsspp = write(base / "org.ppsspp.PPSSPP/config/ppsspp/PSP/SYSTEM/ppsspp.ini",
                            PPSSPP_INI)
        self.ppsspp_secret = write(base / "org.ppsspp.PPSSPP/config/ppsspp/PSP/SYSTEM/ppsspp_retroachievements.dat",
                                   b"")
        self.flycast = write(base / "org.flycast.Flycast/config/flycast/emu.cfg", FLYCAST_CFG)
        self.duckstation = write(base / "org.duckstation.DuckStation/config/duckstation/settings.ini",
                                 DUCKSTATION_INI)
        self.machine = mock.patch("emulibrary.core.tokenbox.machine_key",
                                  return_value="machine-id\n")
        self.machine.start()

    def tearDown(self):
        self.machine.stop()
        self.ctx.close()
        cleanup(self.home)

    def test_retroarch_gets_quoted_cfg_values(self):
        result = self.cheevos.login("retroarch", "james", "runtime-token")
        self.assertEqual(result["action"], "written")
        text = self.retroarch.read_text()
        self.assertIn('cheevos_enable = "true"', text)
        self.assertIn('cheevos_username = "james"', text)
        self.assertIn('cheevos_token = "runtime-token"', text)
        self.assertIn('cheevos_leaderboards_enable = "true"', text, "unrelated keys must survive")
        self.assertEqual(text.count("cheevos_enable"), 1, "the key is replaced, not appended")

    def test_dolphin_writes_retroachievements_ini_and_leaves_dolphin_ini_alone(self):
        result = self.cheevos.login("dolphin", "james", "runtime-token")
        self.assertEqual(result["path"], str(self.dolphin))
        text = self.dolphin.read_text()
        self.assertIn("[Achievements]\nEnabled = True\n", text)
        self.assertIn("Username = james", text)
        self.assertIn("ApiToken = runtime-token", text)
        self.assertEqual(self.dolphin_main.read_text(), DOLPHIN_MAIN,
                         "account keys do not belong in Dolphin.ini")

    def test_pcsx2_keeps_the_token_in_secrets_ini(self):
        self.cheevos.login("pcsx2", "james", "runtime-token")
        text = self.pcsx2.read_text()
        self.assertIn("Enabled = true", text)
        self.assertIn("Username = james", text)
        self.assertIn("Notifications = true", text)
        self.assertIn("Token = runtime-token", text, "older PCSX2 reads it from the ini")
        secrets = self.pcsx2_secrets.read_text()
        self.assertIn("[Achievements]\nToken = runtime-token\n", secrets)
        self.assertIn("[Login]\nPassword = keep-me", secrets, "other secrets must survive")
        self.assertEqual(self.pcsx2_secrets.stat().st_mode & 0o777, 0o600)

    def test_ppsspp_keeps_the_token_in_its_secret_file(self):
        self.cheevos.login("ppsspp", "james", "runtime-token")
        text = self.ppsspp.read_text()
        self.assertIn("AchievementsEnable = True", text)
        self.assertIn("AchievementsUserName = james", text)
        self.assertIn("AchievementsToken = runtime-token", text)
        self.assertEqual(self.ppsspp_secret.read_text(), "runtime-token",
                         "PPSSPP reads the raw token from ppsspp_retroachievements.dat")
        self.assertEqual(self.ppsspp_secret.stat().st_mode & 0o777, 0o600)

    def test_flycast_writes_its_achievements_section(self):
        result = self.cheevos.login("flycast", "james", "runtime-token")
        self.assertEqual(result["action"], "written")
        self.assertEqual(result["path"], str(self.flycast))
        text = self.flycast.read_text()
        self.assertIn("Enabled = yes", text)
        self.assertIn("UserName = james", text)
        self.assertIn("Token = runtime-token", text)
        self.assertIn("HostUrl =\n", text, "the host setting is not the account")
        self.assertIn("VmuSound = no", text, "other sections must survive")

    def test_duckstation_writes_an_encrypted_token(self):
        result = self.cheevos.login("duckstation", "james", "tyugw6YLdh8A7H2h")
        self.assertEqual(result["action"], "written")
        text = self.duckstation.read_text()
        self.assertIn("Enabled = true", text)
        self.assertIn("Username = james", text)
        self.assertNotIn("tyugw6YLdh8A7H2h", text, "the token is never stored as text")
        token = [line.split("=", 1)[1].strip() for line in text.splitlines()
                 if line.startswith("Token = ")]
        self.assertEqual(token, ["znXdW8o7P3rveWeFRVtXRw=="])
        self.assertIn("SoundEffects = true", text, "unrelated keys must survive")
        self.assertEqual(result["settings"]["Token"], "***")

    def test_duckstation_refuses_when_the_machine_has_no_identifier(self):
        with mock.patch("emulibrary.core.tokenbox.machine_key", return_value=""):
            with self.assertRaises(EmuError) as caught:
                self.cheevos.login("duckstation", "james", "tyugw6YLdh8A7H2h")
        self.assertEqual(caught.exception.code, "CHEEVOS_TOKEN_CIPHER")
        self.assertIn("Enabled = false", self.duckstation.read_text(),
                      "a refused sign-in must not half-write the file")

    def test_a_backup_is_written_before_the_change(self):
        result = self.cheevos.login("retroarch", "james", "runtime-token")
        self.assertTrue(result["backup"])
        backup = Path(result["backup"]["path"] if isinstance(result["backup"], dict) else result["backup"])
        self.assertTrue(backup.is_file())
        self.assertIn('cheevos_username = ""', backup.read_text())

    def test_signing_in_twice_changes_nothing_the_second_time(self):
        self.cheevos.login("retroarch", "james", "runtime-token")
        again = self.cheevos.login("retroarch", "james", "runtime-token")
        self.assertEqual(again["action"], "unchanged")

    def test_dry_run_does_not_touch_the_files(self):
        before = [self.retroarch.read_text(), self.dolphin.read_text(),
                  self.pcsx2.read_text(), self.pcsx2_secrets.read_text(),
                  self.ppsspp.read_text(), self.ppsspp_secret.read_text()]
        result = self.cheevos.login("pcsx2", "james", "runtime-token", dry_run=True)
        self.assertEqual(result["action"], "would_write")
        after = [self.retroarch.read_text(), self.dolphin.read_text(),
                 self.pcsx2.read_text(), self.pcsx2_secrets.read_text(),
                 self.ppsspp.read_text(), self.ppsspp_secret.read_text()]
        self.assertEqual(before, after)

    def test_logout_clears_the_account_and_disables(self):
        self.cheevos.login("dolphin", "james", "runtime-token")
        self.cheevos.logout("dolphin")
        text = self.dolphin.read_text()
        self.assertIn("Enabled = False", text)
        self.assertIn("Username = \n", text)
        self.assertIn("ApiToken = \n", text)

    def test_logout_clears_both_pcsx2_stores(self):
        self.cheevos.login("pcsx2", "james", "runtime-token")
        self.cheevos.logout("pcsx2")
        self.assertIn("Token = \n", self.pcsx2_secrets.read_text())
        self.assertIn("Token = \n", self.pcsx2.read_text())

    def test_logout_deletes_the_ppsspp_secret_file(self):
        self.cheevos.login("ppsspp", "james", "runtime-token")
        self.assertTrue(self.ppsspp_secret.is_file())
        self.cheevos.logout("ppsspp")
        self.assertFalse(self.ppsspp_secret.exists())
        self.assertIn("AchievementsEnable = False", self.ppsspp.read_text())

    def test_verification_exchanges_the_token_before_writing(self):
        with mock.patch("emulibrary.core.cheevos.urllib.request.urlopen",
                        return_value=_Response(login_body("refreshed-token"))) as open_url:
            self.cheevos.login("retroarch", "james", "old-token", verify=True)
        self.assertIn("t=old-token", open_url.call_args.args[0].data.decode())
        self.assertIn('cheevos_token = "refreshed-token"', self.retroarch.read_text())

    def test_hardcore_is_written_when_asked(self):
        self.cheevos.login("retroarch", "james", "runtime-token", hardcore=True)
        self.assertIn('cheevos_hardcore_mode_enable = "true"', self.retroarch.read_text())

    def test_a_missing_config_file_is_created(self):
        self.retroarch.unlink()
        result = self.cheevos.login("retroarch", "james", "runtime-token")
        self.assertEqual(result["action"], "written")
        self.assertIn('cheevos_token = "runtime-token"', self.retroarch.read_text())

    def test_a_field_with_a_newline_is_refused(self):
        with self.assertRaises(EmuError) as caught:
            self.cheevos.login("retroarch", "james\ncheevos_enable", "runtime-token")
        self.assertEqual(caught.exception.code, "CHEEVOS_FIELD_INVALID")

    def test_an_emulator_without_a_block_is_refused(self):
        with self.assertRaises(EmuError) as caught:
            self.cheevos.login("mame", "james", "runtime-token")
        self.assertEqual(caught.exception.code, "CHEEVOS_UNSUPPORTED")

    def test_read_only_refuses_to_write(self):
        cheevos = Cheevos(self.ctx.catalog, self.env, read_only=True)
        with self.assertRaises(EmuError) as caught:
            cheevos.login("retroarch", "james", "runtime-token")
        self.assertEqual(caught.exception.code, "READ_ONLY")


class AccountsTests(unittest.TestCase):
    def setUp(self):
        self.home = tempdir("cheevos-accounts-")
        self.ctx = make_context(self.home)
        self.env = make_env(self.ctx)
        self.env.flatpak_apps = dict(RA)
        self.cheevos = Cheevos(self.ctx.catalog, self.env)
        base = self.home / ".var/app"
        write(base / "org.libretro.RetroArch/config/retroarch/retroarch.cfg", RETROARCH_CFG)
        write(base / "org.DolphinEmu.dolphin-emu/config/dolphin-emu/RetroAchievements.ini", DOLPHIN_ACH)
        write(base / "net.pcsx2.PCSX2/config/PCSX2/inis/PCSX2.ini", PCSX2_INI)
        write(base / "net.pcsx2.PCSX2/config/PCSX2/inis/secrets.ini", PCSX2_SECRETS)
        write(base / "org.ppsspp.PPSSPP/config/ppsspp/PSP/SYSTEM/ppsspp.ini", PPSSPP_INI)
        write(base / "org.ppsspp.PPSSPP/config/ppsspp/PSP/SYSTEM/ppsspp_retroachievements.dat", b"")
        write(base / "org.flycast.Flycast/config/flycast/emu.cfg", FLYCAST_CFG)
        write(base / "org.duckstation.DuckStation/config/duckstation/settings.ini", DUCKSTATION_INI)
        self.machine = mock.patch("emulibrary.core.tokenbox.machine_key",
                                  return_value="machine-id\n")
        self.machine.start()

    def tearDown(self):
        self.machine.stop()
        self.ctx.close()
        cleanup(self.home)

    def test_dolphin_resolves_the_file_it_actually_writes(self):
        row = next(r for r in self.cheevos.accounts()["accounts"] if r["emulator"] == "dolphin")
        self.assertTrue(row["path"].endswith("dolphin-emu/RetroAchievements.ini"), row["path"])
        self.assertTrue(row["exists"], "the fixture writes exactly the file the catalogue names")

    def test_accounts_list_installed_supported_emulators(self):
        data = self.cheevos.accounts()
        names = [row["emulator"] for row in data["accounts"]]
        self.assertEqual(names, ["dolphin", "duckstation", "flycast", "pcsx2", "ppsspp", "retroarch"])
        self.assertEqual(data["signed_in"], 0)

    def test_a_row_names_the_platforms_and_cores_it_covers(self):
        rows = {row["emulator"]: row for row in self.cheevos.accounts()["accounts"]}
        self.assertTrue(rows["flycast"]["platforms"]["dreamcast"]["supported"])
        self.assertTrue(rows["flycast"]["platforms"]["arcade"]["supported"])
        self.assertEqual(rows["retroarch"]["platforms"]["dreamcast"]["cores"], ["flycast"])
        self.assertTrue(rows["retroarch"]["platforms"]["saturn"]["supported"])
        self.assertTrue(rows["duckstation"]["writable"])
        self.assertTrue(rows["flycast"]["writable"])

    def test_a_row_is_not_writable_when_the_cipher_cannot_run(self):
        with mock.patch("emulibrary.core.tokenbox.machine_key", return_value=""):
            rows = {row["emulator"]: row for row in self.cheevos.accounts()["accounts"]}
        self.assertFalse(rows["duckstation"]["writable"])
        self.assertIn("Sign in inside DuckStation", rows["duckstation"]["write_reason"])
        self.assertTrue(rows["flycast"]["writable"], "the other emulators are unaffected")

    def test_accounts_read_tokens_from_each_secret_store(self):
        self.cheevos.login_all("james", "runtime-token")
        rows = {row["emulator"]: row for row in self.cheevos.accounts()["accounts"]}
        self.assertEqual(self.cheevos.accounts()["signed_in"], 6)
        for row in rows.values():
            self.assertTrue(row["signed_in"], row)
            self.assertEqual(row["username"], "james")
            self.assertTrue(row["token_set"])
            self.assertNotIn("runtime-token", json.dumps(row))

    def test_login_all_writes_every_installed_emulator(self):
        result = self.cheevos.login_all("james", "runtime-token")
        self.assertEqual(result["written"], 6)
        self.assertEqual(result["errors"], 0)
        self.assertEqual(self.cheevos.accounts()["signed_in"], 6)


class SupportTests(unittest.TestCase):
    """Which emulator and core can report achievements for a platform."""

    def setUp(self):
        self.home = tempdir("cheevos-support-")
        self.ctx = make_context(self.home)
        self.env = make_env(self.ctx)
        self.cheevos = Cheevos(self.ctx.catalog, self.env)

    def tearDown(self):
        self.ctx.close()
        cleanup(self.home)

    def test_a_retroarch_core_that_reports_memory_is_supported(self):
        result = self.cheevos.platform_support("retroarch", "dreamcast", "flycast")
        self.assertTrue(result["supported"])
        self.assertEqual(result["cores"], ["flycast"])

    def test_a_core_retroachievements_does_not_support_is_refused(self):
        result = self.cheevos.platform_support("retroarch", "snes", "bsnes")
        self.assertFalse(result["supported"])
        self.assertIn("bsnes", result["reason"])
        self.assertIn("snes9x", result["cores"], "the caller can name what would work")

    def test_every_mame_core_is_refused(self):
        for core in ("mame", "mame2003_plus"):
            result = self.cheevos.platform_support("retroarch", "arcade", core)
            self.assertFalse(result["supported"], core)

    def test_an_unknown_core_is_not_assumed_to_work(self):
        result = self.cheevos.platform_support("retroarch", "snes", "some_new_core")
        self.assertFalse(result["supported"])

    def test_a_standalone_emulator_supports_the_platforms_it_plays(self):
        self.assertTrue(self.cheevos.platform_support("flycast", "dreamcast")["supported"])
        self.assertTrue(self.cheevos.platform_support("flycast", "arcade")["supported"])
        self.assertFalse(self.cheevos.platform_support("flycast", "psx")["supported"])

    def test_an_emulator_without_support_says_why(self):
        result = self.cheevos.platform_support("mame", "arcade")
        self.assertFalse(result["supported"])
        self.assertIn("MAME", result["reason"])

    def test_an_unknown_emulator_is_an_error(self):
        with self.assertRaises(EmuError) as caught:
            self.cheevos.platform_support("nope", "arcade")
        self.assertEqual(caught.exception.code, "EMULATOR_NOT_FOUND")


if __name__ == "__main__":
    unittest.main()
