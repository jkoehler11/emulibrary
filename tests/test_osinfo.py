from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from emulibrary.core.osinfo import detect_os, parse_os_string, version_matches
from tests.helpers import cleanup, tempdir, write


class FakePlatform:
    def __init__(self, system: str, version: str = "", release: str = "", machine: str = "AMD64",
                 mac: tuple[str, ...] = ("", "", "")):
        self._system = system
        self._version = version
        self._release = release
        self._machine = machine
        self._mac = mac

    def system(self) -> str:
        return self._system

    def version(self) -> str:
        return self._version

    def release(self) -> str:
        return self._release

    def machine(self) -> str:
        return self._machine

    def mac_ver(self) -> tuple[str, ...]:
        return self._mac


class OsParsingTests(unittest.TestCase):
    def test_parse_short_forms(self):
        self.assertEqual(parse_os_string("linux").canonical, "linux")
        self.assertEqual(parse_os_string("arch").canonical, "linux/arch/rolling")
        self.assertEqual(parse_os_string("linux/steamos/3.6").canonical, "linux/steamos/3.6")
        self.assertEqual(parse_os_string("debian/13").canonical, "linux/debian/13")
        self.assertEqual(parse_os_string("windows/11").canonical, "windows/windows/11")
        self.assertEqual(parse_os_string("windows/windows/11").canonical, "windows/windows/11")
        self.assertEqual(parse_os_string("macos/15").canonical, "macos/macos/15")

    def test_version_matching(self):
        self.assertTrue(version_matches("3.6", "3.6.20"))
        self.assertTrue(version_matches("13", "13.1"))
        self.assertTrue(version_matches("rolling", "anything"))
        self.assertTrue(version_matches(None, "13"))
        self.assertFalse(version_matches("12", "13"))

    def test_linux_detection(self):
        root = tempdir("os-release-")
        try:
            write(root / "etc/os-release", 'ID=steamos\nVERSION_ID="3.6.20"\nPRETTY_NAME="SteamOS"\nID_LIKE="arch"\n')
            target = detect_os(root, platform_module=FakePlatform("Linux", machine="x86_64"))
            self.assertEqual(target.canonical, "linux/steamos/3.6")
            self.assertEqual(target.version_full, "3.6.20")
            self.assertEqual(target.arch, "x86_64")
            self.assertTrue(target.matches(parse_os_string("linux")))
            self.assertTrue(target.matches(parse_os_string("linux/steamos/3.6")))
            self.assertFalse(target.matches(parse_os_string("linux/debian/13")))
        finally:
            cleanup(root)

    def test_bazzite_is_its_own_distro_not_fedora(self):
        # What Bazzite's image-info.sh writes: ID_LIKE=fedora would otherwise
        # make it Fedora, whose dnf installs do not work on an atomic system.
        root = tempdir("os-release-")
        try:
            write(root / "etc/os-release",
                  'NAME="Bazzite"\nVERSION="45.20261210 (Kinoite)"\nID=bazzite\nID_LIKE="fedora"\n'
                  'VERSION_ID=45\nPRETTY_NAME="Bazzite"\nVARIANT_ID=bazzite-deck\n')
            target = detect_os(root, platform_module=FakePlatform("Linux", machine="x86_64"))
            self.assertEqual(target.canonical, "linux/bazzite/45")
            self.assertEqual(target.extra["variant_id"], "bazzite-deck")
            self.assertFalse(target.matches(parse_os_string("linux/fedora")))
        finally:
            cleanup(root)

    def test_raspberry_pi_os_resolves_to_debian_packages(self):
        """Old Pi OS images say ID=raspbian; the catalog's packages say debian.

        Detection keeps the Debian identity so package lookups and install
        methods keep working; the device profile is what remembers it is a Pi.
        """
        root = tempdir("os-release-")
        try:
            write(root / "etc/os-release",
                  'ID=raspbian\nVERSION_ID="11"\nID_LIKE="debian"\nPRETTY_NAME="Raspberry Pi OS"\n')
            target = detect_os(root, platform_module=FakePlatform("Linux", machine="aarch64"))
            self.assertEqual(target.distro, "debian")
            self.assertEqual(target.arch, "aarch64")
            self.assertTrue(target.matches(parse_os_string("linux")))
        finally:
            cleanup(root)

        root = tempdir("os-release-")
        try:
            write(root / "etc/os-release", 'ID=debian\nVERSION_ID="12"\n')
            target = detect_os(root, platform_module=FakePlatform("Linux", machine="aarch64"))
            self.assertEqual(target.distro, "debian")
        finally:
            cleanup(root)

    def test_arch_is_rolling(self):
        root = tempdir("os-release-")
        try:
            write(root / "etc/os-release", "ID=arch\n")
            target = detect_os(root, platform_module=FakePlatform("Linux", machine="x86_64"))
            self.assertEqual(target.canonical, "linux/arch/rolling")
        finally:
            cleanup(root)

    def test_windows_detection(self):
        target = detect_os(platform_module=FakePlatform("Windows", version="10.0.22631", machine="AMD64"))
        self.assertEqual(target.canonical, "windows/windows/11")
        self.assertEqual(target.build, "22631")
        target10 = detect_os(platform_module=FakePlatform("Windows", version="10.0.19045", machine="AMD64"))
        self.assertEqual(target10.canonical, "windows/windows/10")

    def test_macos_detection(self):
        target = detect_os(platform_module=FakePlatform("Darwin", machine="arm64", mac=("15.1.0", "", "")))
        self.assertEqual(target.canonical, "macos/macos/15")
        self.assertEqual(target.arch, "aarch64")


if __name__ == "__main__":
    unittest.main()
