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
from emulibrary.core.detect import _scan_appimages, detect_emulator, snapshot
from emulibrary.core.installs import build_plan, resolve_plan
from emulibrary.core.osinfo import OsTarget
from tests.helpers import (
    cleanup, host_path, make_context, make_env, make_flatpak, make_winget, tempdir, wait_job, write,
)


class AppImageHandler(BaseHTTPRequestHandler):
    payload = b"APPIMAGE-CONTENT"

    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(len(self.payload)))
        self.end_headers()
        self.wfile.write(self.payload)

    def log_message(self, format, *args):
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
        path = host_path(self.bin)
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

            older = installed.with_name("test-1.AppImage")
            older.write_bytes(b"old")
            job = self.ctx.jobs.create(emulator, build_plan(self.ctx.catalog, emulator, method, env), env)
            self.assertEqual(wait_job(self.ctx.jobs, job["id"])["state"], "succeeded")
            self.assertFalse(older.exists())
            # It is found under its emulator, whichever way the file is named.
            named = installed.rename(installed.with_name("DuckStation-x64.AppImage"))
            found = _scan_appimages(emulator, env.path_ctx)
            self.assertEqual([item["path"] for item in found], [str(named)])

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

    def test_a_preferred_appimage_comes_from_the_newest_release(self):
        from unittest import mock
        release = {"tag_name": "v9", "assets": [
            {"name": "rpcs3-v9_linux64.AppImage", "browser_download_url": "https://example.invalid/x.AppImage",
             "digest": "sha256:" + "ab" * 32},
        ]}
        emulator = self.ctx.catalog.emulators["rpcs3"]
        with mock.patch("emulibrary.core.installs.latest_github_release", return_value=(release, "")):
            plan = resolve_plan(self.ctx.catalog, emulator, self._env(with_flatpak=True))
        self.assertTrue(plan.applicable, plan.reason)
        self.assertEqual(plan.method_type, "appimage")
        self.assertEqual(plan.provider_data["url"], "https://example.invalid/x.AppImage")
        self.assertTrue(plan.provider_data["destination"].endswith("appimages/rpcs3/rpcs3-v9_linux64.AppImage"))

    def test_xenia_installs_its_linux_appimage(self):
        from unittest import mock
        release = {"tag_name": "c8a920e", "assets": [
            {"name": "xenia_canary_windows.7z", "browser_download_url": "https://example.invalid/x.7z",
             "digest": "sha256:" + "cd" * 32},
            {"name": "xenia_canary_linux.AppImage", "browser_download_url": "https://example.invalid/x.AppImage",
             "digest": "sha256:" + "ab" * 32},
        ]}
        emulator = self.ctx.catalog.emulators["xenia"]
        with mock.patch("emulibrary.core.installs.latest_github_release", return_value=(release, "")):
            plan = resolve_plan(self.ctx.catalog, emulator, self._env(with_flatpak=True))
        self.assertTrue(plan.applicable, plan.reason)
        self.assertEqual(plan.method_type, "appimage")
        self.assertEqual(plan.provider_data["url"], "https://example.invalid/x.AppImage")
        self.assertTrue(plan.provider_data["destination"].endswith("appimages/xenia/xenia_canary_linux.AppImage"))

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

    def test_steamos_refuses_a_system_install(self):
        # SteamOS has pacman, but its root filesystem is read-only and replaced
        # on every update; the plan must say that, even when sudo is allowed.
        from emulibrary.core.osinfo import parse_os_string
        env = self._env(with_flatpak=False)
        env.os = parse_os_string("linux/steamos/3.9")
        emulator = self.ctx.catalog.emulators["dolphin"]
        method = InstallMethodSpec(
            id="system", type="system", os_spec={"families": ["linux"]},
            manager="pacman", package="dolphin-emu", requires_root=True,
        )
        with mock.patch("emulibrary.core.installs._package_available", return_value=True), \
             mock.patch("emulibrary.core.installs._root_prefix", return_value=(["sudo"], None)):
            plan = build_plan(self.ctx.catalog, emulator, method, env, allow_sudo=True)
        self.assertFalse(plan.applicable)
        self.assertEqual(plan.reason, "SYSTEM_READ_ONLY")
        self.assertIn("Flatpak", plan.remediation)
        self.assertEqual(plan.steps, [])

    def test_bazzite_refuses_a_system_install(self):
        # Bazzite has dnf, but it is an atomic system: dnf cannot install into
        # its read-only root, so the plan points at Flatpak.
        from emulibrary.core.osinfo import parse_os_string
        env = self._env(with_flatpak=False)
        env.os = parse_os_string("linux/bazzite/45")
        method = InstallMethodSpec(
            id="system", type="system", os_spec={"families": ["linux"]},
            manager="dnf", package="dolphin-emu", requires_root=True,
        )
        with mock.patch("emulibrary.core.installs._package_available", return_value=True), \
             mock.patch("emulibrary.core.installs._root_prefix", return_value=(["sudo"], None)):
            plan = build_plan(self.ctx.catalog, self.ctx.catalog.emulators["dolphin"], method, env,
                              allow_sudo=True)
        self.assertEqual(plan.reason, "SYSTEM_READ_ONLY")
        self.assertIn("Bazzite", plan.remediation)
        self.assertIn("Flatpak", plan.remediation)


class WingetTests(unittest.TestCase):
    """Windows installs through App Installer.

    The environment is a Linux host with a fake `winget` on PATH and an OsTarget
    that says windows/windows/11: the provider is OS-agnostic in its execution,
    and the target is what decides whether the catalogue row applies.
    """

    def setUp(self):
        self.home = tempdir("winget-")
        self.ctx = make_context(self.home)
        self.bin = self.home / "bin"
        self.bin.mkdir()
        self.state = self.home / "winget.json"
        self.win_os = OsTarget(family="windows", distro="windows", version="11", arch="amd64")

    def tearDown(self):
        self.ctx.close()
        cleanup(self.home)

    def _env(self, *, with_winget=True):
        path = host_path(self.bin)
        if with_winget:
            make_winget(self.bin, self.state)
        return snapshot(self.ctx.path_ctx, self.win_os, self.ctx.catalog, path_env=path)

    def _method(self, package="RetroArch.RetroArch"):
        return InstallMethodSpec(
            id="winget", type="winget", os_spec={"families": ["windows"]},
            packages={"windows": package}, scope="user",
        )

    def test_winget_plan_targets_the_package_id(self):
        env = self._env()
        emulator = self.ctx.catalog.emulators["retroarch"]
        plan = build_plan(self.ctx.catalog, emulator, self._method(), env)
        self.assertTrue(plan.applicable, plan.reason)
        self.assertEqual(plan.method_type, "winget")
        self.assertEqual(plan.provider_data["package_id"], "RetroArch.RetroArch")
        ids = [step.id for step in plan.steps]
        self.assertEqual(ids, ["install", "verify"])
        self.assertIn("--accept-package-agreements", plan.steps[0].command or [])

    def test_winget_missing_is_a_typed_refusal(self):
        env = self._env(with_winget=False)
        emulator = self.ctx.catalog.emulators["retroarch"]
        plan = build_plan(self.ctx.catalog, emulator, self._method(), env)
        self.assertFalse(plan.applicable)
        self.assertEqual(plan.reason, "WINGET_NOT_AVAILABLE")

    def test_winget_install_job_reports_the_installed_version(self):
        env = self._env()
        emulator = self.ctx.catalog.emulators["retroarch"]
        plan = build_plan(self.ctx.catalog, emulator, self._method(), env)
        job = self.ctx.jobs.create(emulator, plan, env)
        final = wait_job(self.ctx.jobs, job["id"])
        self.assertEqual(final["state"], "succeeded", final)
        self.assertEqual(final["result"]["method"], "winget")
        self.assertEqual(final["result"]["version"], "1.20.0")
        self.assertFalse(plan.already_installed)

    def test_winget_second_plan_sees_the_install(self):
        env = self._env()
        emulator = self.ctx.catalog.emulators["retroarch"]
        job = self.ctx.jobs.create(emulator, build_plan(self.ctx.catalog, emulator, self._method(), env), env)
        wait_job(self.ctx.jobs, job["id"])
        env2 = self._env()
        plan2 = build_plan(self.ctx.catalog, emulator, self._method(), env2)
        self.assertTrue(plan2.already_installed)
        self.assertEqual([step.id for step in plan2.steps], ["verify"])

    def test_failing_winget_without_the_package_fails_the_job(self):
        write(self.state, json.dumps({"fail": True}))
        env = self._env()
        emulator = self.ctx.catalog.emulators["retroarch"]
        plan = build_plan(self.ctx.catalog, emulator, self._method(), env)
        job = self.ctx.jobs.create(emulator, plan, env)
        final = wait_job(self.ctx.jobs, job["id"])
        self.assertEqual(final["state"], "failed", final)
        self.assertEqual(final["error"]["code"], "INSTALL_COMMAND_FAILED")

    def test_installer_that_asks_for_elevation_is_a_typed_refusal(self):
        # mGBA's installer asks for administrator rights; a job with a normal
        # token cannot answer UAC, so winget logs "You cancelled the
        # installation".  That must not read as a generic command failure.
        write(self.state, json.dumps({"fail": True, "elevation": True}))
        env = self._env()
        emulator = self.ctx.catalog.emulators["retroarch"]
        plan = build_plan(self.ctx.catalog, emulator, self._method(), env)
        job = self.ctx.jobs.create(emulator, plan, env)
        final = wait_job(self.ctx.jobs, job["id"])
        self.assertEqual(final["state"], "failed", final)
        self.assertEqual(final["error"]["code"], "INSTALL_NEEDS_ELEVATION")
        self.assertIn("administrator", final["error"]["message"].lower())

    def test_windows_binary_template_is_detected_without_path(self):
        # An installer under Program Files is not on PATH; the catalogue's
        # template is what makes detection truthful.
        local = self.home / "AppData" / "Local"
        exe = write(local / "RetroArch-Win64" / "retroarch.exe", b"MZ")
        env = self._env()
        env.path_ctx.env["LOCALAPPDATA"] = str(local)
        emulator = self.ctx.catalog.emulators["retroarch"]
        emulator.binaries_windows = ["{win_localappdata}/RetroArch-Win64/retroarch.exe"]
        status = detect_emulator(self.ctx.catalog, emulator, env)
        self.assertTrue(status.installed, status.to_dict())
        self.assertEqual(status.installs[0]["evidence"], "installer path")
        self.assertTrue(Path(status.installs[0]["path"]) == exe.resolve())


class PortableZipTests(unittest.TestCase):
    """GitHub release archives for emulators that publish nothing else."""

    PAYLOAD = b"PORTABLE-EMULATOR"

    def setUp(self):
        self.home = tempdir("portable-")
        self.ctx = make_context(self.home)
        self.win_os = OsTarget(family="windows", distro="windows", version="11", arch="amd64")
        self.server = None

    def tearDown(self):
        self.ctx.close()
        cleanup(self.home)
        if self.server is not None:
            self.server.shutdown()
            self.server.server_close()

    def _serve(self):
        import hashlib
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        payload = self.PAYLOAD
        digest = "sha256:" + hashlib.sha256(payload).hexdigest()

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                self.send_response(200)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, format, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.server = server
        url = f"http://127.0.0.1:{server.server_address[1]}/emulator.zip"
        release = {"tag_name": "v1.2.3", "assets": [
            {"name": "emulator-win64.zip", "browser_download_url": url, "size": len(payload), "digest": digest},
        ]}
        return release

    def _method(self, release=None, digest_ok=True):
        from unittest import mock
        return InstallMethodSpec(
            id="portable", type="portable_zip", os_spec={"families": ["windows"]},
            repo="example/emulator", asset=r"win64\.zip$",
            dest="{win_localappdata}/emulibrary/portable/emulator",
            binaries=["emulator.exe"],
        )

    def _env(self):
        env = snapshot(self.ctx.path_ctx, self.win_os, self.ctx.catalog,
                       path_env=host_path())
        # A Windows target without LOCALAPPDATA cannot resolve {win_localappdata}.
        env.path_ctx.env["LOCALAPPDATA"] = str(self.home / "AppData" / "Local")
        return env

    def test_a_pinned_url_and_hash_needs_no_release_api(self):
        # Dolphin publishes on its own host; the catalogue pins URL + SHA-256 there.
        method = InstallMethodSpec(
            id="portable", type="portable_zip", os_spec={"families": ["windows"]},
            url="https://dl.dolphin-emu.org/releases/2609b/dolphin-2609b-x64.7z",
            sha256="a" * 64,
            dest="{win_localappdata}/emulibrary/portable/dolphin",
            binaries=["Dolphin.exe"],
        )
        emulator = self.ctx.catalog.emulators["dolphin"]
        with mock.patch("emulibrary.core.installs.latest_github_release") as feed:
            plan = build_plan(self.ctx.catalog, emulator, method, self._env())
        feed.assert_not_called()
        self.assertTrue(plan.applicable, plan.reason)
        self.assertEqual(plan.provider_data["sha256"], "a" * 64)
        self.assertTrue(plan.provider_data["dest"].endswith("portable/dolphin"))

    def test_a_pinned_url_without_a_hash_is_refused(self):
        method = InstallMethodSpec(
            id="portable", type="portable_zip", os_spec={"families": ["windows"]},
            url="https://example.invalid/x.7z",
            dest="{win_localappdata}/emulibrary/portable/x", binaries=["x.exe"],
        )
        emulator = self.ctx.catalog.emulators["dolphin"]
        plan = build_plan(self.ctx.catalog, emulator, method, self._env())
        self.assertFalse(plan.applicable)
        self.assertEqual(plan.reason, "PORTABLE_SPEC_INCOMPLETE")

    def test_plan_refuses_a_release_without_a_checksum(self):
        from unittest import mock
        release = {"tag_name": "v1", "assets": [
            {"name": "emulator-win64.zip", "browser_download_url": "https://example.invalid/x.zip", "digest": ""},
        ]}
        emulator = self.ctx.catalog.emulators["rpcs3"]
        with mock.patch("emulibrary.core.installs.latest_github_release", return_value=(release, "")):
            plan = build_plan(self.ctx.catalog, emulator, self._method(), self._env())
        self.assertFalse(plan.applicable)
        self.assertEqual(plan.reason, "UNVERIFIED_DOWNLOAD_REFUSED")

    def test_plan_names_the_asset_and_destination(self):
        from unittest import mock
        release = self._serve()
        emulator = self.ctx.catalog.emulators["rpcs3"]
        with mock.patch("emulibrary.core.installs.latest_github_release", return_value=(release, "")):
            plan = build_plan(self.ctx.catalog, emulator, self._method(), self._env())
        self.assertTrue(plan.applicable, plan.reason)
        self.assertEqual(plan.provider_data["asset"], "emulator-win64.zip")
        self.assertEqual(plan.provider_data["version"], "v1.2.3")
        self.assertTrue(plan.provider_data["dest"].endswith("portable/emulator"), plan.provider_data["dest"])

    def test_executor_verifies_and_promotes_the_binary(self):
        # A real archive whose executable sits inside one wrapper folder, as
        # every release zip does.  The install must flatten it so the catalogue's
        # Windows path (`<dest>/emulator.exe`) is true.
        import hashlib
        import io
        import zipfile
        from unittest import mock
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as bundle:
            bundle.writestr("emulator-1.2.3/emulator.exe", b"MZ")
            bundle.writestr("emulator-1.2.3/readme.txt", b"hi")
        payload = buffer.getvalue()
        digest = "sha256:" + hashlib.sha256(payload).hexdigest()
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                self.send_response(200)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
            def log_message(self, format, *args):
                pass
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.server = server
        url = f"http://127.0.0.1:{server.server_address[1]}/emulator.zip"
        release = {"tag_name": "v1.2.3", "assets": [
            {"name": "emulator-win64.zip", "browser_download_url": url,
             "size": len(payload), "digest": digest},
        ]}
        env = self._env()
        env.path_ctx.env["LOCALAPPDATA"] = str(self.home / "AppData" / "Local")
        emulator = self.ctx.catalog.emulators["rpcs3"]
        with mock.patch("emulibrary.core.installs.latest_github_release", return_value=(release, "")):
            plan = build_plan(self.ctx.catalog, emulator, self._method(), env)
            self.assertTrue(plan.applicable, plan.reason)
            job = self.ctx.jobs.create(emulator, plan, env)
            final = wait_job(self.ctx.jobs, job["id"])
        self.assertEqual(final["state"], "succeeded", final)
        self.assertEqual(final["result"]["method"], "portable_zip")
        self.assertTrue(final["result"]["path"].endswith("emulator.exe"))
        self.assertTrue((self.home / "AppData" / "Local" / "emulibrary" / "portable").is_dir())


if __name__ == "__main__":
    unittest.main()
