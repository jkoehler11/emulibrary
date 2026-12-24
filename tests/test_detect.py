from __future__ import annotations

import os
import subprocess
import sys
import unittest
from unittest import mock

from emulibrary.core import detect
from emulibrary.core.detect import detect_emulator, snapshot
from emulibrary.core.util import CREATE_NO_WINDOW, CmdResult, host_env, quiet_spawn
from tests.helpers import cleanup, host_path, make_context, make_flatpak, tempdir, write


class ManualBinaryDetectionTests(unittest.TestCase):
    """A manual build in ~/.local/bin is installed, whatever PATH says.

    A desktop app started by systemd (or over SSH) inherits the system PATH
    only, so a build the catalogue documents as "put it in ~/.local/bin" was
    reported manual_required while the binary sat there and ran fine.
    """

    def setUp(self):
        self.home = tempdir("detect-")
        self.ctx = make_context(self.home)
        self.empty_bin = self.home / "empty-bin"
        self.empty_bin.mkdir()

    def tearDown(self):
        self.ctx.close()
        cleanup(self.home)

    def _env(self):
        # No user directories on PATH at all: this is what a systemd user unit
        # hands a GUI app.
        return snapshot(self.ctx.path_ctx, self.ctx.os, self.ctx.catalog,
                        path_env=str(self.empty_bin))

    def _status(self, emulator_id):
        return detect_emulator(self.ctx.catalog, self.ctx.catalog.emulators[emulator_id], self._env())

    def test_ps4_emulators_in_local_bin_are_installed(self):
        for name, emulator_id in (("shadPS5", "shadps5"), ("shadps4", "shadps4")):
            executable = write(self.home / ".local" / "bin" / name, "#!/bin/sh\nexit 0\n")
            executable.chmod(0o755)
            status = self._status(emulator_id)
            self.assertTrue(status.installed, emulator_id)
            self.assertEqual(status.install_state, "installed")
            self.assertEqual([item["path"] for item in status.binaries],
                             [str(self.home / ".local" / "bin" / name)])

    def test_home_bin_is_searched_too(self):
        executable = write(self.home / "bin" / "shadps5", "#!/bin/sh\nexit 0\n")
        executable.chmod(0o755)
        status = self._status("shadps5")
        self.assertTrue(status.installed)
        self.assertEqual([item["path"] for item in status.binaries], [str(self.home / "bin" / "shadps5")])

    def test_absent_manual_binary_stays_manual_required(self):
        status = self._status("shadps5")
        self.assertFalse(status.installed)
        self.assertEqual(status.install_state, "manual_required")

    @unittest.skipUnless(sys.platform.startswith("linux"), "Linux folders")
    def test_a_release_unpacked_on_linux_is_found_though_it_is_not_on_path(self):
        program = write(self.home / ".local/share/emulibrary/portable/visual-pinball/VPinballX_BGFX", b"")
        status = self._status("visual-pinball")
        self.assertEqual([(i["path"], i["scope"], i["evidence"]) for i in status.installs],
                         [(str(program), "user", "installer path")])


class ToolVersionProbeTests(unittest.TestCase):
    """A tool's --version is asked once per binary, not once per snapshot.

    The environment snapshot is rebuilt on a 10 s timer.  Probing on every
    rebuild spawned a process per tool per refresh -- and a Windows GUI has no
    console, so each of those processes opened a console window of its own.
    """

    def setUp(self):
        detect._TOOL_VERSIONS.clear()
        self.home = tempdir("probe-")
        self.tool = write(self.home / "winget", "#!/bin/sh\necho v1.2.3\n")
        self.tool.chmod(0o755)

    def tearDown(self):
        detect._TOOL_VERSIONS.clear()
        cleanup(self.home)

    def _probe(self):
        return detect._tool_version("winget", str(self.tool), str(self.home))

    @mock.patch("emulibrary.core.detect.run")
    def test_the_same_binary_is_asked_once(self, run):
        run.return_value = CmdResult(["winget", "--version"], 0, "v1.2.3\n", "")
        self.assertEqual(self._probe(), "v1.2.3")
        self.assertEqual(self._probe(), "v1.2.3")
        self.assertEqual(run.call_count, 1)

    @mock.patch("emulibrary.core.detect.run")
    def test_a_replaced_binary_is_asked_again(self, run):
        run.return_value = CmdResult(["winget", "--version"], 0, "v1.2.3\n", "")
        self._probe()
        stamp = os.stat(self.tool).st_mtime_ns
        os.utime(self.tool, ns=(stamp + 1_000_000, stamp + 1_000_000))
        self._probe()
        self.assertEqual(run.call_count, 2)

    @mock.patch("emulibrary.core.detect.run")
    def test_a_failing_probe_is_not_repeated(self, run):
        run.return_value = CmdResult(["winget", "--version"], 1, "", "boom")
        self.assertIsNone(self._probe())
        self.assertIsNone(self._probe())
        self.assertEqual(run.call_count, 1)


class BundledLauncherEnvironmentTests(unittest.TestCase):
    """A bundled launcher's loader variables must not leak into host tools.

    The AppImage (and PyInstaller) launcher exports LD_LIBRARY_PATH and
    PYTHONHOME for its own tree.  A child `flatpak list` then loads the
    bundle's libraries against the host's ostree and dies with a symbol lookup
    error, so every Flatpak emulator -- RetroArch included -- reads as not
    installed in the packaged app while working from a checkout.
    """

    def setUp(self):
        self.home = tempdir("bundle-env-")
        self.ctx = make_context(self.home)
        self.bin = self.home / "bin"
        self.bin.mkdir()
        self.state = self.home / "flatpak.json"
        write(self.state, '["org.libretro.RetroArch"]')
        make_flatpak(self.bin, self.state)

    def tearDown(self):
        self.ctx.close()
        cleanup(self.home)

    def test_host_env_strips_bundle_vars_and_keeps_user_ones(self):
        bundled = host_env({
            "APPDIR": "/tmp/.mount_RomMArcade123/usr",
            "LD_LIBRARY_PATH": "/tmp/.mount_App/usr/lib:/usr/local/lib",
            "PYTHONHOME": "/tmp/.mount_App/usr",
            "PYTHONPATH": "/tmp/.mount_App/usr/pyshared",
            "HOME": "/home/james",
        })
        self.assertNotIn("LD_LIBRARY_PATH", bundled)
        self.assertNotIn("PYTHONHOME", bundled)
        self.assertNotIn("PYTHONPATH", bundled)
        self.assertEqual(bundled["HOME"], "/home/james")

        ordinary = host_env({"LD_LIBRARY_PATH": "/usr/local/lib", "HOME": "/home/james"})
        self.assertEqual(ordinary["LD_LIBRARY_PATH"], "/usr/local/lib")

    @unittest.skipIf(sys.platform == "win32", "POSIX environment test")
    def test_flatpak_detection_survives_an_appimage_environment(self):
        path = host_path(self.bin)
        with mock.patch.dict(os.environ, {
            "APPDIR": str(self.home / ".mount_RomMArcade"),
            "LD_LIBRARY_PATH": str(self.home / ".mount_RomMArcade" / "usr" / "lib"),
            "PYTHONHOME": str(self.home / ".mount_RomMArcade" / "usr"),
        }):
            env = snapshot(self.ctx.path_ctx, self.ctx.os, self.ctx.catalog, path_env=path)
        self.assertIn("org.libretro.RetroArch", env.flatpak_apps)
        status = detect_emulator(
            self.ctx.catalog, self.ctx.catalog.emulators["retroarch"], env,
        )
        self.assertTrue(status.installed)
        self.assertEqual(status.preferred_variant, "flatpak:org.libretro.RetroArch")


class QuietSpawnTests(unittest.TestCase):
    """A probe must never open a console window on Windows."""

    @unittest.skipIf(sys.platform == "win32", "POSIX children inherit the parent's terminal")
    def test_posix_asks_for_nothing(self):
        self.assertEqual(quiet_spawn(), {})

    @unittest.skipUnless(sys.platform == "win32", "Windows-only")
    def test_windows_children_get_no_console(self):
        kwargs = quiet_spawn()
        self.assertEqual(kwargs["creationflags"], CREATE_NO_WINDOW)
        hide = getattr(subprocess, "STARTF_USESHOWWINDOW", 0x00000001)
        self.assertTrue(kwargs["startupinfo"].dwFlags & hide)
