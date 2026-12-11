"""cmd_health: the spent-worktree line `olivercode health` prints, the context-budget line, the skill-placement drift check and the tally it sums into."""

import contextlib
import io
import sys
import unittest
from pathlib import Path
from unittest import mock

from _fleet_case import ScratchHome
from _support import REPO_ROOT, quiet

sys.path.insert(0, str(REPO_ROOT / "scripts"))
from lib import cmd_health, context_budget, maintain, placement  # noqa: E402


class BudgetLine(ScratchHome):
    def health(self, within, text):
        still = ("_check_remotes_resolve", "_check_long_claude", "_check_pressure", "_check_temp_folder")  # live machine readings
        with mock.patch.object(cmd_health, "_claude_dir", lambda: self.home / ".claude"), \
                mock.patch.object(context_budget, "report", return_value=(within, text)), \
                mock.patch.multiple(cmd_health, **{name: mock.Mock(return_value=(0, 0, 0)) for name in still}):
            return quiet(cmd_health.command_health)[1]

    def test_a_failed_budget_prints_the_whole_report_and_a_pass_only_its_first_line(self):
        over = (f"Over budget: a session loads 500 words, 50 past the recorded 450. Largest files:\n"
                f"   300 words  {self.home}/VOICE.md\n"
                f"Trim the growth, or raise the record in {self.home}/context-words.json with the reason on the story.")
        with self.subTest("failed"):
            out = self.health(False, over)
            self.assertIn("[FAIL] Over budget", out)
            self.assertIn(f"{self.home}/VOICE.md", out)
            self.assertIn("Trim the growth", out)
        with self.subTest("passed"):
            out = self.health(True, "A session loads 500 words, within the recorded 500.\n   300 words  /x/VOICE.md")
            self.assertIn("[OK] A session loads 500 words, within the recorded 500.", out)
            self.assertNotIn("/x/VOICE.md", out)


class SpentWorktrees(unittest.TestCase):
    def test_a_clean_merged_worktree_is_listed_with_the_removing_command(self):
        wt, main = Path("/x/wt"), Path("/x/main")
        spent = placement.Worktree(wt, "story/9", False, True, main)
        with mock.patch.object(placement, "worktrees", return_value=[spent]):
            lines = cmd_health.spent_worktree_lines()
        self.assertEqual(1, len(lines))
        self.assertIn(f"git -C {main} worktree remove {wt}", lines[0])
        self.assertIn("the daily job removes it", lines[0])
        with mock.patch.object(placement, "worktrees", return_value=[placement.Worktree(wt, "story/9", True, True, main)]):
            self.assertEqual([], cmd_health.spent_worktree_lines())
        with mock.patch.object(placement, "worktrees", return_value=[spent]), \
                mock.patch.object(maintain, "swept_repos", return_value={main}):
            self.assertEqual([], cmd_health.spent_worktree_lines())  # goes when story 9 closes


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

    def test_no_claude_skills_folder_is_a_warning(self):
        (passed, failed, skipped, warned), out = self.drift()
        self.assertEqual((passed, failed, skipped, warned), (0, 0, 0, 1))
        self.assertIn("~/.claude/skills/ is not present", out)

    def test_a_checkout_nothing_links_to_is_a_warning_and_not_drift(self):
        self.skills.mkdir(parents=True)
        (passed, failed, skipped, warned), out = self.drift()
        self.assertEqual(failed, 0)
        self.assertEqual(warned, 1)
        self.assertIn("installed OliverCode", out)

    def test_every_skill_linked_passes(self):
        self.link("alpha")
        self.link("beta")
        (passed, failed, skipped, warned), out = self.drift()
        self.assertEqual((passed, failed, skipped, warned), (2, 0, 0, 0))
        self.assertIn("all 2", out)

    def test_a_drifted_link_fails_once_and_is_named(self):
        # (case, links, the name the output must carry, whether the all-linked line must stay off)
        rows = (
            ("no link", [("alpha", None)], "beta", True),
            ("another checkout", [("alpha", None), ("beta", self.tmp)], "pointing elsewhere: beta", True),
            ("a dangling link", [("alpha", None), ("beta", self.tmp / "moved")], "beta", True),
            ("a broken link", [("alpha", None), ("beta", None), ("stale", self.tmp / "moved")], "stale", False),
        )
        for case, links, named, must_stay_off in rows:
            with self.subTest(case):
                for old in self.skills.glob("*"):
                    old.unlink()
                for name, target in links:
                    self.link(name, target)
                (_, failed, _, _), out = self.drift()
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
        expected_one = "HEALTHY — 1 check passed, 1 warning (see WARN above); nothing failed"
        self.assertEqual(expected_one, tally.summary())
        tally.add(0, 0, 2)
        expected_two = ("HEALTHY — 1 check passed, 1 warning (see WARN above), "
                        "2 skipped for missing context; nothing failed")
        self.assertEqual(expected_two, tally.summary())
        tally.add(0, 1, 0)
        self.assertTrue(tally.summary().startswith("UNHEALTHY — 1 failed, 1 passed, 1 warning"))
        tally.add(0, 0, 0, 1)  # a check's warned count is a warning, not a skip
        self.assertIn("2 warnings (see WARN above)", tally.summary())
        self.assertNotIn("3 skipped", tally.summary())
