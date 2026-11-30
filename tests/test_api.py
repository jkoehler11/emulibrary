from __future__ import annotations

import base64
import os
import unittest
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient

from emulibrary.api.app import create_app
from emulibrary.core.settings import Settings
from tests.helpers import DATA_DIR, cleanup, tempdir, test_env, write


class ApiTests(unittest.TestCase):
    def setUp(self):
        self.home = tempdir("api-")
        write(
            self.home / ".var/app/org.duckstation.DuckStation/config/duckstation/memcards/Game.mcd",
            b"OLD",
        )
        self.settings = Settings(
            home=self.home,
            data_dir=DATA_DIR,
            state_dir=self.home / "state",
            config_file=self.home / "config.json",
            env=test_env(self.home),
        )

    def tearDown(self):
        cleanup(self.home)

    def _client(self, **overrides):
        settings = Settings(
            home=self.settings.home,
            data_dir=self.settings.data_dir,
            state_dir=self.settings.state_dir,
            config_file=self.settings.config_file,
            env=self.settings.env,
            **overrides,
        )
        return TestClient(create_app(settings))

    def test_core_endpoints(self):
        with self._client() as client:
            self.assertEqual(client.get("/v1/health").status_code, 200)
            system = client.get("/v1/system")
            self.assertEqual(system.status_code, 200)
            self.assertIn("canonical", system.json()["data"]["os"])
            platforms = client.get("/v1/platforms?include_emulators=true")
            self.assertEqual(platforms.status_code, 200)
            self.assertGreater(platforms.json()["data"]["count"], 15)
            emulators = client.get("/v1/emulators?platform=ps2")
            self.assertEqual(emulators.status_code, 200)
            self.assertEqual(emulators.json()["data"]["emulators"][0]["id"], "pcsx2")
            bios = client.get("/v1/bios?platform=psx")
            self.assertEqual(bios.status_code, 200)
            self.assertIn("groups", bios.json()["data"])
            saves = client.get("/v1/saves?platform=psx")
            self.assertEqual(saves.status_code, 200)
            self.assertEqual(saves.json()["data"]["count"], 1)
            configs = client.get("/v1/configs?emulator=dolphin")
            self.assertEqual(configs.status_code, 200)
            self.assertEqual(configs.json()["data"]["total"], 4)

    def test_layout_endpoints(self):
        with self._client() as client:
            current = client.get("/v1/layout")
            self.assertEqual(current.status_code, 200)
            self.assertIn("presets", current.json()["data"])
            root = self.home / "RomM"
            updated = client.put("/v1/layout", json={
                "preset": "romm", "root": str(root), "create": True,
            })
            self.assertEqual(updated.status_code, 200, updated.text)
            data = updated.json()["data"]
            self.assertEqual(data["preset"], "romm")
            self.assertEqual(data["roms_root"], str(root / "roms"))
            self.assertTrue((root / "bios").is_dir())
            invalid = client.put("/v1/layout", json={"preset": "custom"})
            self.assertEqual(invalid.status_code, 400)
            self.assertEqual(invalid.json()["status"]["code"], "LAYOUT_CUSTOM_ROOTS_REQUIRED")

    def test_launch_plan_endpoint(self):
        bindir = self.home / "bin"
        bindir.mkdir()
        emulator = bindir / "dolphin-emu"
        write(emulator, b"#!/bin/sh\nexit 0\n")
        emulator.chmod(0o755)
        rom = self.home / "game.gcm"
        write(rom, b"game")
        with mock.patch.dict(os.environ, {"PATH": str(bindir) + os.pathsep + os.environ.get("PATH", "")}):
            with self._client() as client:
                response = client.get("/v1/launch-plan", params={
                    "platform": "gc", "emulator": "dolphin", "rom_path": str(rom),
                })
                self.assertEqual(response.status_code, 200, response.text)
                data = response.json()["data"]
                self.assertTrue(data["available"], data)
                self.assertEqual(data["command"][0], str(emulator))
                self.assertEqual(data["rom_path"], str(rom))
                self.assertEqual(data["argv"][0], "-e")

    def test_unknown_platform_envelope(self):
        with self._client() as client:
            response = client.get("/v1/saves?platform=does-not-exist")
            self.assertEqual(response.status_code, 404)
            body = response.json()
            self.assertFalse(body["ok"])
            self.assertEqual(body["status"]["code"], "PLATFORM_NOT_FOUND")

    def test_auth_required(self):
        with self._client(api_token="secret") as client:
            self.assertEqual(client.get("/v1/system").status_code, 401)
            self.assertEqual(client.get("/v1/system", headers={"Authorization": "Bearer secret"}).status_code, 200)
            self.assertEqual(client.get("/v1/health").status_code, 200)

    def test_admin_token(self):
        with self._client(admin_token="admin") as client:
            self.assertEqual(client.get("/v1/config-submissions").status_code, 403)
            self.assertEqual(
                client.get("/v1/config-submissions", headers={"Authorization": "Bearer admin"}).status_code,
                200,
            )

    def test_admin_token_can_authenticate_api(self):
        with self._client(api_token="api-secret", admin_token="admin-secret") as client:
            self.assertEqual(client.get("/v1/system").status_code, 401)
            self.assertEqual(client.get("/v1/system", headers={"Authorization": "Bearer api-secret"}).status_code, 200)
            self.assertEqual(client.get("/v1/system", headers={"Authorization": "Bearer admin-secret"}).status_code, 200)
            self.assertEqual(
                client.get("/v1/config-submissions", headers={"Authorization": "Bearer api-secret"}).status_code,
                403,
            )
            self.assertEqual(
                client.get("/v1/config-submissions", headers={"Authorization": "Bearer admin-secret"}).status_code,
                200,
            )

    def test_read_only_blocks_mutations(self):
        with self._client(read_only=True) as client:
            response = client.post("/v1/saves", json={
                "platform": "psx",
                "emulator": "duckstation",
                "filename": "New.mcd",
                "content_base64": base64.b64encode(b"NEW").decode(),
            })
            self.assertEqual(response.status_code, 403)
            self.assertEqual(response.json()["status"]["code"], "READ_ONLY")

    def test_save_import_json(self):
        with self._client() as client:
            response = client.post("/v1/saves", json={
                "platform": "psx",
                "emulator": "duckstation",
                "filename": "Game.mcd",
                "content_base64": base64.b64encode(b"NEW-CARD").decode(),
                "conflict": "backup",
            })
            self.assertEqual(response.status_code, 201, response.text)
            body = response.json()
            self.assertTrue(body["ok"])
            self.assertEqual(body["data"]["kind"], "memory_card")
            self.assertTrue(body["data"]["backup"]["path"].endswith("Game.mcd"))

    def test_save_import_upload(self):
        with self._client() as client:
            response = client.post(
                "/v1/saves/upload",
                data={"platform": "psx", "emulator": "duckstation", "conflict": "backup"},
                files={"file": ("Uploaded.mcd", b"UPLOAD", "application/octet-stream")},
            )
            self.assertEqual(response.status_code, 201, response.text)
            target = self.home / ".var/app/org.duckstation.DuckStation/config/duckstation/memcards/Uploaded.mcd"
            self.assertEqual(target.read_bytes(), b"UPLOAD")

    def test_save_content_download(self):
        with self._client() as client:
            saves = client.get("/v1/saves?platform=psx").json()["data"]["saves"]
            save_id = saves[0]["id"]
            content = client.get(f"/v1/saves/{save_id}/content")
            self.assertEqual(content.status_code, 200)
            self.assertEqual(content.content, b"OLD")

    def test_config_render_and_apply(self):
        with self._client() as client:
            rendered = client.get("/v1/configs/dolphin-linux-desktop-balanced")
            self.assertEqual(rendered.status_code, 200)
            self.assertTrue(rendered.json()["data"]["applicable_on_this_host"])
            applied = client.post("/v1/configs/dolphin-linux-desktop-balanced/apply",
                                  json={"dry_run": False})
            self.assertEqual(applied.status_code, 200, applied.text)
            self.assertTrue(applied.json()["data"]["ok"])
            target = self.home / ".config/dolphin-emu/Config/GFX.ini"
            self.assertTrue(target.is_file())

    def test_windows_config_render(self):
        with self._client() as client:
            response = client.get("/v1/configs/dolphin-windows11-balanced")
            self.assertEqual(response.status_code, 200)
            data = response.json()["data"]
            self.assertFalse(data["applicable_on_this_host"])
            gfx = [file for file in data["render"]["files"] if file["target"] == "dolphin-gfx"][0]
            self.assertIn("%USERPROFILE%", gfx["path_display"])

    def test_submission_and_approval(self):
        payload = {
            "name": "API Submitted Profile",
            "emulator": "dolphin",
            "platforms": ["gc"],
            "os": {"families": ["linux"], "distros": ["arch"]},
            "device": "linux-desktop",
            "settings": {"files": [{"target": "dolphin-gfx", "settings": {"Settings": {"InternalResolution": "4"}}}]},
            "author": "api-test",
            "license": "CC0-1.0",
        }
        with self._client() as client:
            created = client.post("/v1/config-submissions", json=payload)
            self.assertEqual(created.status_code, 201, created.text)
            config = created.json()["data"]["config"]
            self.assertEqual(config["status"], "pending")
            listed = client.get("/v1/config-submissions")
            self.assertEqual(listed.status_code, 200)
            self.assertIn(config["id"], {item["id"] for item in listed.json()["data"]["submissions"]})
            approved = client.post(f"/v1/config-submissions/{config['id']}/approve", json={"note": "ok"})
            self.assertEqual(approved.status_code, 200)
            self.assertEqual(approved.json()["data"]["status"], "approved")
            public = client.get(f"/v1/configs/{config['slug']}")
            self.assertEqual(public.status_code, 200)

    def test_install_dry_run(self):
        with self._client() as client:
            response = client.post("/v1/installs", json={"emulator": "dolphin", "dry_run": True})
            self.assertEqual(response.status_code, 200, response.text)
            job = response.json()["data"]["job"]
            self.assertEqual(job["state"], "planned")
            self.assertIn("plan", job["result"])

    def test_foreign_os_emulator_methods(self):
        with self._client() as client:
            response = client.get("/v1/emulators?platform=ps2&os=windows/11")
            self.assertEqual(response.status_code, 200)
            emulator = response.json()["data"]["emulators"][0]
            self.assertIsNone(emulator["installed"])
            self.assertEqual(emulator["install_state"], "unknown")
            methods = {method["id"]: method for method in emulator["install_methods"]}
            self.assertEqual(methods["manual"]["reason"], "OS_NOT_SUPPORTED_YET")
            self.assertTrue(methods["manual"]["applicable"])

    def test_local_scan_rejects_other_distro(self):
        with self._client() as client:
            response = client.get("/v1/saves?platform=psx&os=linux/arch/rolling")
            self.assertEqual(response.status_code, 501)
            self.assertEqual(response.json()["status"]["code"], "OS_MISMATCH")

    def test_install_options_for_foreign_os(self):
        with self._client() as client:
            response = client.get("/v1/emulators/pcsx2/install-options?os=windows/11")
            self.assertEqual(response.status_code, 200)
            options = response.json()["data"]["options"]
            manual = [item for item in options if item["id"] == "manual"][0]
            self.assertFalse(manual["available"])
            self.assertEqual(manual["reason"], "OS_NOT_SUPPORTED_YET")

    def test_bios_emulator_mismatch(self):
        with self._client() as client:
            response = client.get("/v1/bios?platform=psx&emulator=dolphin")
            self.assertEqual(response.status_code, 400)
            self.assertEqual(response.json()["status"]["code"], "EMULATOR_PLATFORM_MISMATCH")


if __name__ == "__main__":
    unittest.main()
