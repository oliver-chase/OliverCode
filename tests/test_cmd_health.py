"""cmd_health: the spent-worktree line `olivercode health` prints, the skill-placement drift check and the tally it sums into."""

import contextlib
import io
import sys
import unittest
from pathlib import Path
from unittest import mock

from _fleet_case import ScratchHome
from _support import REPO_ROOT, quiet

sys.path.insert(0, str(REPO_ROOT / "scripts"))
from lib import cmd_health, placement  # noqa: E402


class SpentWorktrees(unittest.TestCase):
    def test_a_clean_merged_worktree_is_listed_with_the_removing_command(self):
        wt, main = Path("/x/wt"), Path("/x/main")
        spent = placement.Worktree(wt, "story/9", False, True, main)
        with mock.patch.object(placement, "worktrees", return_value=[spent]):
            lines = cmd_health.spent_worktree_lines()
        self.assertEqual(1, len(lines))
        self.assertIn(f"git -C {main} worktree remove {wt}", lines[0])
        self.assertIn("maintain --fix", lines[0])
        with mock.patch.object(placement, "worktrees", return_value=[placement.Worktree(wt, "story/9", True, True, main)]):
            self.assertEqual([], cmd_health.spent_worktree_lines())


class TestPlacementDrift(ScratchHome):
    def setUp(self):
        super().setUp()
        self.skills = self.home / ".claude" / "skills"
        self.add_skill("alpha")
        self.add_skill("beta")

    def drift(self):
        return quiet(cmd_health._check_placement_drift, self.oc)

    def link(self, name, target=None):
        self.skills.mkdir(parents=True, exist_ok=True)
        (self.skills / name).symlink_to(target or self.oc / "skills" / name)

    def test_no_claude_skills_folder_is_a_skip(self):
        (passed, failed, skipped), out = self.drift()
        self.assertEqual((passed, failed, skipped), (0, 0, 1))
        self.assertIn("~/.claude/skills/ not present", out)

    def test_a_checkout_nothing_links_to_is_a_warning_and_not_drift(self):
        self.skills.mkdir(parents=True)
        (passed, failed, skipped), out = self.drift()
        self.assertEqual(failed, 0)
        self.assertEqual(skipped, 1)
        self.assertIn("installed OliverCode", out)

    def test_every_skill_linked_passes(self):
        self.link("alpha")
        self.link("beta")
        (passed, failed, skipped), out = self.drift()
        self.assertEqual((passed, failed, skipped), (2, 0, 0))
        self.assertIn("all 2", out)

    def test_a_skill_with_no_link_fails_and_is_named(self):
        self.link("alpha")
        (_, failed, _), out = self.drift()
        self.assertEqual(failed, 1)
        self.assertIn("beta", out)

    def test_a_link_to_another_checkout_fails_and_is_named(self):
        self.link("alpha")
        other = self.tmp / "other"
        other.mkdir()
        self.link("beta", other)
        (_, failed, _), out = self.drift()
        self.assertEqual(failed, 1)
        self.assertIn("pointing elsewhere: beta", out)

    def test_a_drifted_link_fails_once_and_is_named(self):
        # (case, links, the name the output must carry, whether the all-linked line must stay off)
        rows = (
            ("a dangling link", [("alpha", None), ("beta", self.tmp / "moved")], "beta", True),
            ("a broken link", [("alpha", None), ("beta", None), ("stale", self.tmp / "moved")], "stale", False),
        )
        for case, links, named, must_stay_off in rows:
            with self.subTest(case):
                for old in self.skills.glob("*"):
                    old.unlink()
                for name, target in links:
                    self.link(name, target)
                (_, failed, _), out = self.drift()
                self.assertEqual(1, failed)
                self.assertEqual(1, out.count("[FAIL]"))
                self.assertIn(named, out)
                if must_stay_off:
                    self.assertNotIn("correctly symlinked", out)


class HealthTally(unittest.TestCase):
    def test_a_warning_is_named_a_warning_and_a_skipped_check_is_named_as_missing_context(self):
        tally = cmd_health._HealthTally()
        with contextlib.redirect_stdout(io.StringIO()):
            tally.ok("one")
            tally.warn("no policy")
        self.assertEqual("HEALTHY — 1 checks passed, 1 warning (see WARN above); nothing failed", tally.summary())
        tally.add(0, 0, 2)
        self.assertEqual("HEALTHY — 1 checks passed, 1 warning (see WARN above), 2 skipped for missing context; nothing failed", tally.summary())
        tally.add(0, 1, 0)
        self.assertTrue(tally.summary().startswith("UNHEALTHY — 1 failed, 1 passed, 1 warning"))
