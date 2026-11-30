from __future__ import annotations

import hashlib
import json
import os
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from emulibrary.core.catalog import InstallMethodSpec
from emulibrary.core.detect import detect_emulator, snapshot
from emulibrary.core.installs import build_plan, resolve_plan
from tests.helpers import (
    cleanup, make_context, make_env, make_flatpak, tempdir, wait_job, write,
)


class AppImageHandler(BaseHTTPRequestHandler):
    payload = b"APPIMAGE-CONTENT"

    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(len(self.payload)))
        self.end_headers()
        self.wfile.write(self.payload)

    def log_message(self, *args):
        pass


class InstallTests(unittest.TestCase):
    def setUp(self):
        self.home = tempdir("installs-")
        self.ctx = make_context(self.home)
        self.bin = self.home / "bin"
        self.bin.mkdir()
        self.state = self.home / "flatpak.json"

    def tearDown(self):
        self.ctx.close()
        cleanup(self.home)

    def _env(self, with_flatpak=True):
        path = str(self.bin) + os.pathsep + os.environ.get("PATH", "")
        if with_flatpak:
            make_flatpak(self.bin, self.state)
        return snapshot(self.ctx.path_ctx, self.ctx.os, self.ctx.catalog, path_env=path)

    def test_missing_flatpak_plan(self):
        env = self._env(with_flatpak=False)
        emulator = self.ctx.catalog.emulators["dolphin"]
        plan = resolve_plan(self.ctx.catalog, emulator, env)
        self.assertFalse(plan.applicable)
        self.assertEqual(plan.reason, "FLATPAK_NOT_AVAILABLE")

    def test_flatpak_install_job_succeeds_and_is_detected(self):
        env = self._env()
        emulator = self.ctx.catalog.emulators["dolphin"]
        before = detect_emulator(self.ctx.catalog, emulator, env)
        self.assertFalse(before.installed)
        plan = resolve_plan(self.ctx.catalog, emulator, env)
        self.assertTrue(plan.applicable)
        job = self.ctx.jobs.create(emulator, plan, env)
        final = wait_job(self.ctx.jobs, job["id"])
        self.assertEqual(final["state"], "succeeded", final)
        self.assertTrue(final["result"]["installed"])
        self.assertEqual(final["result"]["version"], "2409")
        self.assertIn("INSTALL_SUCCEEDED", {message["code"] for message in final["messages"]})

        env2 = self._env()
        after = detect_emulator(self.ctx.catalog, emulator, env2)
        self.assertTrue(after.installed)
        self.assertEqual(after.preferred_variant, "flatpak:org.DolphinEmu.dolphin-emu")

    def test_already_installed_is_idempotent(self):
        write(self.state, json.dumps(["org.DolphinEmu.dolphin-emu"]))
        env = self._env()
        emulator = self.ctx.catalog.emulators["dolphin"]
        plan = resolve_plan(self.ctx.catalog, emulator, env)
        self.assertTrue(plan.already_installed)
        job = self.ctx.jobs.create(emulator, plan, env)
        self.assertEqual(job["state"], "succeeded")
        self.assertTrue(job["result"]["already_installed"])
        self.assertEqual(job["messages"][-1]["code"], "ALREADY_INSTALLED")

    def test_jobs_persist_across_manager_reopen(self):
        env = self._env(with_flatpak=False)
        emulator = self.ctx.catalog.emulators["dolphin"]
        plan = resolve_plan(self.ctx.catalog, emulator, env)
        job = self.ctx.jobs.create(emulator, plan, env, dry_run=True)
        from emulibrary.core.installs import JobManager
        reopened = JobManager(self.ctx.settings.db_path, self.ctx.settings.state_dir)
        try:
            loaded = reopened.get(job["id"])
            self.assertEqual(loaded.state, "planned")
        finally:
            reopened.close()

    def test_appimage_install_and_checksum(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), AppImageHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            url = f"http://127.0.0.1:{server.server_port}/test.AppImage"
            good = hashlib.sha256(AppImageHandler.payload).hexdigest()
            method = InstallMethodSpec(
                id="appimage", type="appimage", os_spec={"families": ["linux"]},
                url=url, sha256=good, binary_name="test.AppImage",
            )
            env = self._env(with_flatpak=False)
            emulator = self.ctx.catalog.emulators["duckstation"]
            plan = build_plan(self.ctx.catalog, emulator, method, env)
            self.assertTrue(plan.applicable)
            job = self.ctx.jobs.create(emulator, plan, env)
            final = wait_job(self.ctx.jobs, job["id"])
            self.assertEqual(final["state"], "succeeded", final)
            installed = Path(final["result"]["path"])
            self.assertTrue(installed.is_file())
            self.assertTrue(os.access(installed, os.X_OK))
            self.assertEqual(installed.read_bytes(), AppImageHandler.payload)

            bad_method = InstallMethodSpec(
                id="appimage-bad", type="appimage", os_spec={"families": ["linux"]},
                url=url, sha256="0" * 64, binary_name="bad.AppImage",
            )
            bad_plan = build_plan(self.ctx.catalog, emulator, bad_method, env)
            bad_job = self.ctx.jobs.create(emulator, bad_plan, env)
            bad_final = wait_job(self.ctx.jobs, bad_job["id"])
            self.assertEqual(bad_final["state"], "failed")
            self.assertEqual(bad_final["error"]["code"], "CHECKSUM_MISMATCH")
        finally:
            server.shutdown()
            server.server_close()

    def test_appimage_without_checksum_is_refused(self):
        method = InstallMethodSpec(
            id="appimage", type="appimage", os_spec={"families": ["linux"]},
            url="https://example.invalid/app.AppImage", sha256=None,
        )
        env = self._env(with_flatpak=False)
        emulator = self.ctx.catalog.emulators["duckstation"]
        plan = build_plan(self.ctx.catalog, emulator, method, env)
        self.assertFalse(plan.applicable)
        self.assertEqual(plan.reason, "UNVERIFIED_DOWNLOAD_REFUSED")

    def test_system_plan_needs_sudo(self):
        env = self._env(with_flatpak=False)
        emulator = self.ctx.catalog.emulators["dolphin"]
        method = InstallMethodSpec(
            id="system", type="system", os_spec={"families": ["linux"]},
            manager="pacman", package="dolphin-emu", requires_root=True,
        )
        with mock.patch("emulibrary.core.installs._package_available", return_value=True), \
             mock.patch("emulibrary.core.installs._root_prefix", return_value=([], "root required")):
            plan = build_plan(self.ctx.catalog, emulator, method, env, allow_sudo=False)
        self.assertFalse(plan.applicable)
        self.assertEqual(plan.reason, "NEEDS_SUDO")


if __name__ == "__main__":
    unittest.main()
