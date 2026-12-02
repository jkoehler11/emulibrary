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

    def test_the_four_verified_emulators_carry_a_block(self):
        ids = {emu.id for emu in self.ctx.catalog.emulators.values() if spec_for(emu)}
        self.assertEqual(ids, {"retroarch", "dolphin", "pcsx2", "ppsspp"})

    def test_an_emulator_without_a_block_is_unsupported(self):
        self.assertIsNone(spec_for(self.ctx.catalog.emulators["mame"]))

    def test_sections_match_each_emulator(self):
        self.assertIsNone(spec_for(self.ctx.catalog.emulators["retroarch"]).section)
        dolphin = spec_for(self.ctx.catalog.emulators["dolphin"])
        self.assertEqual(dolphin.section, "Achievements")
        self.assertEqual(dolphin.target.id, "dolphin-achievements",
                         "Dolphin reads RetroAchievements.ini, not Dolphin.ini")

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

    def tearDown(self):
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

    def tearDown(self):
        self.ctx.close()
        cleanup(self.home)

    def test_dolphin_resolves_the_file_it_actually_writes(self):
        row = next(r for r in self.cheevos.accounts()["accounts"] if r["emulator"] == "dolphin")
        self.assertTrue(row["path"].endswith("dolphin-emu/RetroAchievements.ini"), row["path"])
        self.assertTrue(row["exists"], "the fixture writes exactly the file the catalogue names")

    def test_accounts_list_installed_supported_emulators(self):
        data = self.cheevos.accounts()
        names = [row["emulator"] for row in data["accounts"]]
        self.assertEqual(names, ["dolphin", "pcsx2", "ppsspp", "retroarch"])
        self.assertEqual(data["signed_in"], 0)

    def test_accounts_read_tokens_from_each_secret_store(self):
        self.cheevos.login_all("james", "runtime-token")
        rows = {row["emulator"]: row for row in self.cheevos.accounts()["accounts"]}
        self.assertEqual(self.cheevos.accounts()["signed_in"], 4)
        for row in rows.values():
            self.assertTrue(row["signed_in"], row)
            self.assertEqual(row["username"], "james")
            self.assertTrue(row["token_set"])
            self.assertNotIn("runtime-token", json.dumps(row))

    def test_login_all_writes_every_installed_emulator(self):
        result = self.cheevos.login_all("james", "runtime-token")
        self.assertEqual(result["written"], 4)
        self.assertEqual(result["errors"], 0)
        self.assertEqual(self.cheevos.accounts()["signed_in"], 4)


if __name__ == "__main__":
    unittest.main()
