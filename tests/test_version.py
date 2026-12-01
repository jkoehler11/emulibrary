from __future__ import annotations

import re
import unittest

from tests.helpers import DATA_DIR, ROOT


class VersionTests(unittest.TestCase):
    """One version, three files, and a native core that says the same thing.

    The native core reports EMULIBRARY_VERSION, which comes from the CMake
    project version. Nothing bumped it for 1.0.2 and 1.0.3, so every build since
    1.0.1 called itself 1.0.1 — and a client asking a cabinet what it was running
    got a confident, wrong answer.
    """

    def test_cmake_python_and_pyproject_agree(self):
        cmake = (ROOT / "CMakeLists.txt").read_text(encoding="utf-8")
        match = re.search(r"project\(emulibrary VERSION ([0-9.]+)", cmake)
        self.assertIsNotNone(match, "no project version in CMakeLists.txt")
        cmake_version = match.group(1)

        init = (ROOT / "emulibrary" / "__init__.py").read_text(encoding="utf-8")
        python_match = re.search(r'__version__ = "([0-9.]+)"', init)
        self.assertIsNotNone(python_match, "no __version__ in emulibrary/__init__.py")
        python_version = python_match.group(1)

        pyproject = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
        project_match = re.search(r'version = "([0-9.]+)"', pyproject)
        self.assertIsNotNone(project_match, "no version in pyproject.toml")
        project_version = project_match.group(1)

        self.assertEqual(cmake_version, python_version,
                         "the native core would report a version Python does not")
        self.assertEqual(python_version, project_version,
                         "the wheel and the package would disagree")

    def test_the_catalogue_is_readable(self):
        self.assertTrue((DATA_DIR / "catalog.json").is_file())
