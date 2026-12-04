from __future__ import annotations

import unittest

from emulibrary.core.detect import detect_emulator, snapshot
from tests.helpers import cleanup, make_context, tempdir, write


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
        for name, emulator_id in (("shadPS5", "shadps5"), ("rpcs4", "rpcs4")):
            executable = write(self.home / ".local" / "bin" / name, "#!/bin/sh\nexit 0\n")
            executable.chmod(0o755)
            status = self._status(emulator_id)
            self.assertTrue(status.installed, emulator_id)
            self.assertEqual(status.install_state, "installed")
            self.assertEqual([item["path"] for item in status.binaries],
                             [str(self.home / ".local" / "bin" / name)])

    def test_home_bin_is_searched_too(self):
        executable = write(self.home / "bin" / "rpcs4", "#!/bin/sh\nexit 0\n")
        executable.chmod(0o755)
        status = self._status("rpcs4")
        self.assertTrue(status.installed)
        self.assertEqual([item["path"] for item in status.binaries], [str(self.home / "bin" / "rpcs4")])

    def test_absent_manual_binary_stays_manual_required(self):
        status = self._status("rpcs4")
        self.assertFalse(status.installed)
        self.assertEqual(status.install_state, "manual_required")
