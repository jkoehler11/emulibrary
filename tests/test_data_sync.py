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


class DataConsistencyTests(unittest.TestCase):
    def test_every_launch_row_belongs_to_a_catalogue_emulator(self):
        # A row keyed by an id the catalogue lacks is never read: a Windows
        # `shadps4` contract sat unused while the emulator was `shadps5`.
        import json
        catalog = json.loads((NATIVE / "catalog.json").read_text(encoding="utf-8"))
        launch = json.loads((NATIVE / "launch.json").read_text(encoding="utf-8"))
        known = {emulator["id"] for emulator in catalog["emulators"]}
        self.assertEqual(sorted(set(launch["emulators"]) - known), [])
        self.assertEqual(sorted(known - set(launch["emulators"])), [])


if __name__ == "__main__":
    unittest.main()
