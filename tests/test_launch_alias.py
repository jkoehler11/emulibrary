"""RomM slugs: a plan must resolve them to the catalogue's platform id."""
import unittest

from emulibrary.core.launch import build_launch_plan
from tests.helpers import cleanup, make_context, make_env, tempdir


class PlatformSlugTests(unittest.TestCase):
    def setUp(self):
        self.home = tempdir("launch-alias-")
        self.ctx = make_context(self.home)
        self.env = make_env(self.ctx)

    def tearDown(self):
        self.ctx.close()
        cleanup(self.home)

    def test_a_slug_reaches_the_same_candidates_as_its_platform_id(self):
        # RomM can hand over a slug the catalogue keeps as an alias; leaving it
        # unresolved collapsed the candidate list to whichever emulator listed
        # that exact string, and Play then named the wrong emulator.
        canonical = self.ctx.catalog.platforms.get("3ds")
        self.assertIsNotNone(canonical)
        alias = next((a for a in canonical.aliases if a), None)
        self.assertIsNotNone(alias, "the catalogue should carry an alias for 3ds")
        from_id = build_launch_plan(self.ctx.catalog, self.env, "3ds", None, "/tmp/game.3ds")
        from_alias = build_launch_plan(self.ctx.catalog, self.env, alias, None, "/tmp/game.3ds")
        self.assertEqual(from_id.get("platform"), from_alias.get("platform"))
        self.assertEqual(from_id.get("reason"), from_alias.get("reason"))


if __name__ == "__main__":
    unittest.main()
