"""Every gap OliverCode has with a user's setup prints through cmd_gap.gap_line, the request it drafts or files, and the
not-planned case of maintain.check_temporary that keeps a declined gap's local fix (#3301)."""

import json
import os
import shlex
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
from _maintain_case import Base  # noqa: E402
from _support import quiet, temp_dir  # noqa: E402
from lib import cmd_gap, gh_budget, local_config, maintain  # noqa: E402


class LocalFile(unittest.TestCase):
    """A local config file of its own, so a record this test saves never reaches the suite's shared one."""

    def setUp(self):
        self.path = temp_dir(self) / "olivercode.local.json"
        self.path.write_text("{}")
        self.enterContext(mock.patch.dict(os.environ, {"OLIVERCODE_LOCAL_CONFIG": str(self.path)}))


class TestGapLine(unittest.TestCase):
    def test_names_what_failed_the_fix_and_the_command_naming_no_install_mode_or_role(self):
        line = cmd_gap.gap_line("the disk check fails on APFS snapshots", "skip the disk check (DISK_CHECK=off)")
        self.assertIn("the disk check fails on APFS snapshots", line)
        self.assertIn("skip the disk check (DISK_CHECK=off)", line)
        self.assertIn("olivercode gap", line)
        self.assertIn("gap in OliverCode", line)
        self.assertNotRegex(line, r"(?i)\bmaintainer\b|\brole\b|\binstall mode\b|\buser install\b")


class TestCommandGap(LocalFile):
    def setUp(self):
        super().setUp()
        self.enterContext(mock.patch.object(gh_budget, "run", side_effect=AssertionError("command_gap must post nothing itself")))

    def test_a_user_install_gets_a_scrubbed_draft_and_the_gh_command_and_posts_nothing(self):
        home = str(Path.home())
        what = f"the config at {home}/olivercode.local.json could not be read"
        with mock.patch.object(cmd_gap, "is_maintainer", return_value=False), \
                mock.patch.object(cmd_gap.gitfiles, "origin_of", return_value="acme/OliverCode"):
            code, out = quiet(cmd_gap.command_gap, [what, "--fix", "read it with `sudo` $(id)", "--undo", "chmod 644 the file"])
        self.assertEqual(0, code)
        self.assertIn("acme/OliverCode", out)
        self.assertIn('gh issue create --repo acme/OliverCode', out)
        self.assertIn("--body-file -", out)
        self.assertIn(f"--fix {shlex.quote('read it with `sudo` $(id)')}", out)  # the printed command quotes the fix, so pasting it runs nothing
        self.assertIn("--undo 'chmod 644 the file'", out)
        self.assertNotIn(home, out)  # scrubbed by intake.public_text

    def test_a_maintainer_install_gets_a_story_body_with_no_request_to_send(self):
        with mock.patch.object(cmd_gap, "is_maintainer", return_value=True):
            code, out = quiet(cmd_gap.command_gap, ["the gap", "--fix", "the fix", "--undo", "the undo"])
        self.assertEqual(0, code)
        self.assertIn("Story body", out)
        self.assertNotIn("gh issue create", out)
        self.assertNotIn("Run this to send it", out)

    def test_an_issue_saves_a_temporary_record_with_the_fix_its_undo_and_the_issue(self):
        code, out = quiet(cmd_gap.command_gap, ["the gap", "--fix", "the fix", "--undo", "the undo", "--issue", "acme/OliverCode#42"])
        self.assertEqual(0, code)
        self.assertEqual([{"change": "the fix", "undo": "the undo", "until": "acme/OliverCode#42"}], local_config.temporary())
        self.assertIn("acme/OliverCode#42", out)
        self.assertIn("the fix", out)
        self.assertIn("the undo", out)

    def test_a_bad_issue_reference_is_refused(self):
        code, out = quiet(cmd_gap.command_gap, ["the gap", "--fix", "x", "--undo", "y", "--issue", "not-an-issue"])
        self.assertEqual(1, code)
        self.assertIn("Usage:", out)
        self.assertEqual([], local_config.temporary())


class TestTemporaryNotPlanned(Base):
    """An issue closed as not planned keeps the local fix for good; one closed as completed still runs the undo."""

    def record(self, change, undo, until):
        path = self.home / "local.json"
        path.write_text(json.dumps({"temporary": [{"change": change, "undo": undo, "until": until}]}))
        self.enterContext(mock.patch.dict(os.environ, {"OLIVERCODE_LOCAL_CONFIG": str(path)}))

    def test_a_not_planned_close_keeps_the_fix_until_a_fixing_run_drops_its_record(self):
        self.record("the local fix", "undo it", "acme/OliverCode#9")
        with mock.patch.object(maintain.intake, "open_stories", return_value={}), \
                mock.patch.object(maintain.intake, "api_json", return_value={"state_reason": "not_planned"}):
            [problem] = maintain.check_temporary(False)
            self.assertFalse(problem.fixed)
            self.assertTrue(problem.fixable)
            self.assertIn("not planned", problem.text)
            self.assertIn("keep", problem.text)
            self.assertEqual(1, len(local_config.temporary()))

            [problem] = maintain.check_temporary(True)
            self.assertTrue(problem.fixed)
        self.assertEqual([], local_config.temporary())

    def test_a_completed_close_still_runs_the_undo(self):
        done = self.home / "done"
        self.record("pin", f"echo pin >> {done}", "acme/OliverCode#9")
        with mock.patch.object(maintain.intake, "open_stories", return_value={}), \
                mock.patch.object(maintain.intake, "api_json", return_value={"state_reason": "completed"}):
            [problem] = maintain.check_temporary(True)
        self.assertTrue(problem.fixed)
        self.assertEqual("pin\n", done.read_text())
        self.assertEqual([], local_config.temporary())


if __name__ == "__main__":
    unittest.main()
