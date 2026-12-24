"""The README's table of emulators, checked against the catalogue it describes."""
from __future__ import annotations

import json
import re
import unittest

from tests.helpers import DATA_DIR, ROOT


class ReadmeTests(unittest.TestCase):
    def setUp(self):
        self.readme = (ROOT / "README.md").read_text(encoding="utf-8")
        self.catalog = json.loads((DATA_DIR / "catalog.json").read_text(encoding="utf-8"))

    def test_every_emulator_is_in_the_table(self):
        section = self.readme.split("## What it supports", 1)[1].split("\n## ", 1)[0]
        rows = re.findall(r"^\| ([^|]+?) \|", section, flags=re.MULTILINE)
        listed = [name for name in rows if name not in ("Emulator", "---")]
        self.assertEqual(sorted(listed), sorted(item["name"] for item in self.catalog["emulators"]))

    def test_the_counts_are_right(self):
        platforms, emulators = len(self.catalog["platforms"]), len(self.catalog["emulators"])
        self.assertIn(f"{platforms} platforms and {emulators} emulators", self.readme)


if __name__ == "__main__":
    unittest.main()
