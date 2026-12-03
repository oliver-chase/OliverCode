"""A step the classifier denied is queued once with its exact command and closed when the owner ran it (#781, #787)."""

import os
import sys
import unittest
from unittest import mock

from _support import REPO_ROOT, temp_dir

sys.path.insert(0, str(REPO_ROOT / "scripts"))
from lib import cmd_owner, denials, intake  # noqa: E402

DENIED = "Permission for this action has been denied by the auto mode classifier."
LOAD = "launchctl bootstrap gui/501 /Users/me/Library/LaunchAgents/com.olivercode.maintain.plist"


class TestDeniedJob(unittest.TestCase):
    def setUp(self):
        self.home = temp_dir(self)
        patch = mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(self.home)})
        patch.start()
        self.addCleanup(patch.stop)

    def open_lines(self):
        return [i for i in cmd_owner.items() if i["status"] == "open"]

    def test_a_denied_load_queues_one_line_with_the_label_and_command_and_a_repeat_queues_none(self):
        self.assertIsNotNone(denials.record(LOAD, DENIED, "s1"))
        self.assertIsNone(denials.record(LOAD, DENIED, "s1"))
        (line,) = self.open_lines()
        self.assertEqual(LOAD, line["command"])
        self.assertIn("com.olivercode.maintain", line["step"])

    def test_a_command_that_ran_or_is_not_covered_queues_nothing(self):
        self.assertIsNone(denials.record(LOAD, "loaded", "s1"))
        self.assertIsNone(denials.record("ls -la", DENIED, "s1"))
        self.assertEqual([], self.open_lines())

    def test_the_maintenance_check_closes_the_line_when_the_job_is_loaded(self):
        denials.record(LOAD, DENIED, "s1")
        with mock.patch.object(denials, "_run", return_value=""):
            self.assertEqual(0, denials.close_resolved())
        with mock.patch.object(denials, "_run", return_value="state = running"):
            self.assertEqual(1, denials.close_resolved())
        self.assertEqual([], self.open_lines())

    def test_a_question_closes_once_its_story_closed_and_stays_open_while_it_is_open_or_unreadable(self):
        cmd_owner.add("s1", "Answer the question about story #2", extra={"key": "settle:o/r#2"})
        for state, closed in (("open", 0), ("unreadable", 0), ("closed", 1)):
            with self.subTest(state=state), mock.patch.object(intake, "epic_state", return_value=state) as read:
                self.assertEqual(closed, denials.close_resolved())
                read.assert_called_with("o/r", 2)
        (line,) = [i for i in cmd_owner.items() if i["status"] == "done"]
        self.assertIn("Story #2 closed", line["reason"])
        self.assertEqual([], self.open_lines())

    def test_a_denied_git_push_merge_hard_reset_or_rebase_abort_queues_one_line_each(self):
        for verb in ("push origin main", "merge story/1", "reset --hard origin/main", "rebase --abort"):
            self.assertIsNotNone(denials.record(f"git {verb}", DENIED, "s1", "/repo"), verb)
        self.assertEqual(4, len(self.open_lines()))
        self.assertIsNone(denials.record("git push origin main", DENIED, "s1", "/repo"))
        self.assertIsNone(denials.record("git status", DENIED, "s1", "/repo"))
        self.assertIsNone(denials.record("git reset --soft HEAD~1", DENIED, "s1", "/repo"))



if __name__ == "__main__":
    unittest.main()
