"""Owner-queue lines close when their story closed."""

import sys
import unittest
from unittest import mock

from _support import REPO_ROOT, HomeCase

sys.path.insert(0, str(REPO_ROOT / "scripts"))
from lib import cmd_owner, denials, intake  # noqa: E402


class TestDeniedJob(HomeCase):
    def open_lines(self):
        return [i for i in cmd_owner.items() if i["status"] == "open"]

    def test_a_question_closes_once_its_story_closed_and_stays_open_while_it_is_open_or_unreadable(self):
        for key in ("settle:o/r#2", "groom:o/r#2"): cmd_owner.add("s1", "Answer the question about story #2", key=key)
        for state, closed in (("open", 0), ("unreadable", 0), ("closed", 2)):
            with self.subTest(state=state), mock.patch.object(intake, "epic_state", return_value=state) as read:
                self.assertEqual(closed, denials.close_resolved())
                read.assert_called_with("o/r", 2)
        reasons = [i["reason"] for i in cmd_owner.items() if i["status"] == "done"]
        self.assertEqual(2, sum("Story #2 closed" in r for r in reasons))
        self.assertEqual([], self.open_lines())


if __name__ == "__main__":
    unittest.main()
