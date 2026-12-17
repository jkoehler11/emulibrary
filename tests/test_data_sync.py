"""The catalogue ships twice: data/ for the native packages and emulibrary/data/
for the Python package.  An edit to one copy alone passes every other test (the
Python suite reads one, the native build packages the other), so this test
keeps them byte-identical."""
from __future__ import annotations

import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
NATIVE = ROOT / "data"
PYTHON = ROOT / "emulibrary" / "data"


class DataSyncTests(unittest.TestCase):
    def test_same_files(self):
        native = sorted(p.name for p in NATIVE.glob("*.json"))
        python = sorted(p.name for p in PYTHON.glob("*.json"))
        self.assertTrue(native)
        self.assertEqual(native, python)

    def test_copies_are_identical(self):
        for path in sorted(NATIVE.glob("*.json")):
            with self.subTest(file=path.name):
                self.assertEqual(path.read_bytes(), (PYTHON / path.name).read_bytes(),
                                 f"data/{path.name} and emulibrary/data/{path.name} differ; "
                                 "copy the edited one over the other")


if __name__ == "__main__":
    unittest.main()
