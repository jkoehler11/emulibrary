from __future__ import annotations

import io
import json
import unittest
from pathlib import Path
from unittest import mock

from emulibrary.core.cheevos import (
    Cheevos,
    read_values,
    spec_for,
    verify_account,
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

DOLPHIN_INI = '''\
[General]
ConfirmStop = False
[Achievements]
Enabled = False
HardcoreEnabled = False
Username =
ApiToken =
[Display]
Fullscreen = True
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
        self.assertEqual(spec_for(self.ctx.catalog.emulators["dolphin"]).section, "Achievements")


class ParseTests(unittest.TestCase):
    def test_cfg_values_are_unquoted(self):
        values = read_values(RETROARCH_CFG, "cfg", None,
                             ["cheevos_enable", "cheevos_username", "cheevos_token"])
        self.assertEqual(values["cheevos_username"], "")
        self.assertEqual(values["cheevos_enable"], "false")

    def test_ini_values_are_read_from_their_own_section(self):
        text = DOLPHIN_INI.replace("Username =\n", "Username = james\n")
        values = read_values(text, "ini", "Achievements", ["Username", "Fullscreen", "Enabled"])
        self.assertEqual(values["Username"], "james")
        self.assertNotIn("Fullscreen", values, "a key outside the section must not be read")

    def test_missing_file_or_key_is_empty(self):
        self.assertEqual(read_values("", "ini", "Achievements", ["Username"]), {})


class WriteTests(unittest.TestCase):
    def setUp(self):
        self.home = tempdir("cheevos-write-")
        self.ctx = make_context(self.home)
        self.env = make_env(self.ctx)
        self.env.flatpak_apps = dict(RA)
        self.cheevos = Cheevos(self.ctx.catalog, self.env)
        self.retroarch = write(self.home / ".var/app/org.libretro.RetroArch/config/retroarch/retroarch.cfg",
                               RETROARCH_CFG)
        self.dolphin = write(self.home / ".var/app/org.DolphinEmu.dolphin-emu/config/dolphin-emu/Dolphin.ini",
                             DOLPHIN_INI)
        self.pcsx2 = write(self.home / ".var/app/net.pcsx2.PCSX2/config/PCSX2/inis/PCSX2.ini", PCSX2_INI)
        self.ppsspp = write(self.home / ".var/app/org.ppsspp.PPSSPP/config/ppsspp/PSP/SYSTEM/ppsspp.ini",
                            PPSSPP_INI)

    def tearDown(self):
        self.ctx.close()
        cleanup(self.home)

    def test_retroarch_gets_quoted_cfg_values(self):
        result = self.cheevos.login("retroarch", "james", "abcd1234")
        self.assertEqual(result["action"], "written")
        text = self.retroarch.read_text()
        self.assertIn('cheevos_enable = "true"', text)
        self.assertIn('cheevos_username = "james"', text)
        self.assertIn('cheevos_token = "abcd1234"', text)
        self.assertIn('cheevos_leaderboards_enable = "true"', text, "unrelated keys must survive")
        self.assertEqual(text.count("cheevos_enable"), 1, "the key is replaced, not appended")

    def test_dolphin_gets_an_ini_section_and_keeps_the_rest(self):
        self.cheevos.login("dolphin", "james", "abcd1234")
        text = self.dolphin.read_text()
        self.assertIn("[Achievements]\nEnabled = True\n", text)
        self.assertIn("Username = james", text)
        self.assertIn("ApiToken = abcd1234", text)
        self.assertIn("[Display]\nFullscreen = True", text)
        self.assertIn("ConfirmStop = False", text)

    def test_pcsx2_bools_stay_lowercase(self):
        self.cheevos.login("pcsx2", "james", "abcd1234")
        text = self.pcsx2.read_text()
        self.assertIn("Enabled = true", text)
        self.assertIn("Username = james", text)
        self.assertIn("Token = abcd1234", text)
        self.assertIn("Notifications = true", text)

    def test_ppsspp_uses_its_prefixed_keys(self):
        self.cheevos.login("ppsspp", "james", "abcd1234")
        text = self.ppsspp.read_text()
        self.assertIn("AchievementsEnable = True", text)
        self.assertIn("AchievementsUserName = james", text)
        self.assertIn("AchievementsToken = abcd1234", text)
        self.assertIn("FirstRun = False", text)

    def test_a_backup_is_written_before_the_change(self):
        result = self.cheevos.login("retroarch", "james", "abcd1234")
        self.assertTrue(result["backup"])
        backup = Path(result["backup"]["path"] if isinstance(result["backup"], dict) else result["backup"])
        self.assertTrue(backup.is_file())
        self.assertIn('cheevos_username = ""', backup.read_text())

    def test_signing_in_twice_changes_nothing_the_second_time(self):
        self.cheevos.login("retroarch", "james", "abcd1234")
        again = self.cheevos.login("retroarch", "james", "abcd1234")
        self.assertEqual(again["action"], "unchanged")

    def test_dry_run_does_not_touch_the_file(self):
        before = self.retroarch.read_text()
        result = self.cheevos.login("retroarch", "james", "abcd1234", dry_run=True)
        self.assertEqual(result["action"], "would_write")
        self.assertEqual(self.retroarch.read_text(), before)

    def test_logout_clears_the_account_and_disables(self):
        self.cheevos.login("dolphin", "james", "abcd1234")
        self.cheevos.logout("dolphin")
        text = self.dolphin.read_text()
        self.assertIn("Enabled = False", text)
        self.assertIn("Username =", text)
        self.assertIn("ApiToken =", text)

    def test_hardcore_is_written_when_asked(self):
        self.cheevos.login("retroarch", "james", "abcd1234", hardcore=True)
        self.assertIn('cheevos_hardcore_mode_enable = "true"', self.retroarch.read_text())

    def test_a_missing_config_file_is_created(self):
        self.retroarch.unlink()
        result = self.cheevos.login("retroarch", "james", "abcd1234")
        self.assertEqual(result["action"], "written")
        self.assertIn('cheevos_token = "abcd1234"', self.retroarch.read_text())

    def test_a_field_with_a_newline_is_refused(self):
        with self.assertRaises(EmuError) as caught:
            self.cheevos.login("retroarch", "james\ncheevos_enable", "abcd1234")
        self.assertEqual(caught.exception.code, "CHEEVOS_FIELD_INVALID")

    def test_an_emulator_without_a_block_is_refused(self):
        with self.assertRaises(EmuError) as caught:
            self.cheevos.login("mame", "james", "abcd1234")
        self.assertEqual(caught.exception.code, "CHEEVOS_UNSUPPORTED")

    def test_read_only_refuses_to_write(self):
        cheevos = Cheevos(self.ctx.catalog, self.env, read_only=True)
        with self.assertRaises(EmuError) as caught:
            cheevos.login("retroarch", "james", "abcd1234")
        self.assertEqual(caught.exception.code, "READ_ONLY")


class AccountsTests(unittest.TestCase):
    def setUp(self):
        self.home = tempdir("cheevos-accounts-")
        self.ctx = make_context(self.home)
        self.env = make_env(self.ctx)
        self.env.flatpak_apps = dict(RA)
        self.cheevos = Cheevos(self.ctx.catalog, self.env)
        write(self.home / ".var/app/org.libretro.RetroArch/config/retroarch/retroarch.cfg", RETROARCH_CFG)
        write(self.home / ".var/app/org.DolphinEmu.dolphin-emu/config/dolphin-emu/Dolphin.ini", DOLPHIN_INI)

    def tearDown(self):
        self.ctx.close()
        cleanup(self.home)

    def test_dolphin_resolves_the_file_it_actually_writes(self):
        """Dolphin on Linux keeps Dolphin.ini beside its config, not under Config/.

        The Windows path has a Config/ segment; copying that into the Linux
        paths made every Dolphin login resolve to a file that does not exist.
        """
        row = next(r for r in self.cheevos.accounts()["accounts"] if r["emulator"] == "dolphin")
        self.assertTrue(row["path"].endswith("dolphin-emu/Dolphin.ini"), row["path"])
        self.assertNotIn("/Config/", row["path"])
        self.assertTrue(row["exists"], "the fixture writes exactly the file the catalogue names")

    def test_accounts_list_installed_supported_emulators(self):
        data = self.cheevos.accounts()
        names = [row["emulator"] for row in data["accounts"]]
        self.assertEqual(names, ["dolphin", "pcsx2", "ppsspp", "retroarch"])
        self.assertEqual(data["signed_in"], 0)

    def test_accounts_report_the_account_after_login(self):
        self.cheevos.login("retroarch", "james", "abcd1234")
        row = next(r for r in self.cheevos.accounts()["accounts"] if r["emulator"] == "retroarch")
        self.assertTrue(row["signed_in"])
        self.assertEqual(row["username"], "james")
        self.assertTrue(row["token_set"])
        self.assertNotIn("abcd1234", json.dumps(row))

    def test_login_all_writes_every_installed_emulator(self):
        result = self.cheevos.login_all("james", "abcd1234")
        self.assertEqual(result["written"], 4)
        self.assertEqual(result["errors"], 0)
        self.assertEqual(self.cheevos.accounts()["signed_in"], 4)


class VerifyTests(unittest.TestCase):
    class _Response(io.BytesIO):
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    def test_a_good_key_returns_the_profile(self):
        body = json.dumps({"User": "James", "TotalPoints": 1200, "MemberSince": "2019-01-01"}).encode()
        with mock.patch("emulibrary.core.cheevos.urllib.request.urlopen",
                        return_value=self._Response(body)):
            profile = verify_account("James", "abcd1234")
        self.assertEqual(profile["username"], "James")
        self.assertEqual(profile["points"], 1200)

    def test_a_rejected_key_is_a_401(self):
        import urllib.error
        error = urllib.error.HTTPError("https://x", 401, "Unauthorized", {}, None)
        with mock.patch("emulibrary.core.cheevos.urllib.request.urlopen", side_effect=error):
            with self.assertRaises(EmuError) as caught:
                verify_account("James", "bad")
        self.assertEqual(caught.exception.code, "CHEEVOS_LOGIN_REJECTED")
        self.assertEqual(caught.exception.http_status, 401)

    def test_an_empty_answer_is_a_rejection_not_a_success(self):
        with mock.patch("emulibrary.core.cheevos.urllib.request.urlopen",
                        return_value=self._Response(b"{}")):
            with self.assertRaises(EmuError):
                verify_account("James", "abcd1234")


if __name__ == "__main__":
    unittest.main()
