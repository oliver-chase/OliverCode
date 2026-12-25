"""Open stories: priority and owner-gate parsing, ranking and the REST read, with no network."""

import sys
import unittest
from unittest import mock

from _support import REPO_ROOT

sys.path.insert(0, str(REPO_ROOT / "scripts"))
from lib import open_issues, outsiders  # noqa: E402
from log_action import gh_budget  # noqa: E402  the module the one gh runner reads its hold from


def issue(n, title="T", body="", labels=()):
    return {"number": n, "title": title, "body": body, "labels": [{"name": l} for l in labels], "html_url": f"https://github.com/o/a/issues/{n}"}


class TestOpenIssues(unittest.TestCase):
    def test_priority_comes_from_the_body_line_then_a_label(self):
        self.assertEqual("P1", open_issues.priority(issue(1, body="Priority: P1. Size: S.")))
        self.assertEqual("P0", open_issues.priority(issue(2, body="x", labels=["priority: P0"])))
        self.assertEqual("P2", open_issues.priority(issue(3, labels=["P2"])))
        self.assertEqual("P1", open_issues.priority(issue(4, body="Priority: P1", labels=["P3"])))
        self.assertEqual("", open_issues.priority(issue(5, body="no line")))

    def test_owner_gate_reads_labels_only(self):
        self.assertTrue(open_issues.owner_gated(issue(1, labels=["owner-gate"])))
        self.assertTrue(open_issues.owner_gated(issue(5, labels=["owner-action"])))
        # #1075: prose never gates a story; a scenario that creates an owner step is still built
        self.assertFalse(open_issues.owner_gated(issue(2, body="Then one open owner step names the board")))
        self.assertFalse(open_issues.owner_gated(issue(3, body="Needs owner approval first")))
        self.assertFalse(open_issues.owner_gated(issue(4, body="a normal story", labels=["bug"])))

    def test_rank_puts_p0_then_xs_stories_then_orders_by_priority_then_number(self):
        cases = {
            "priority then number": (
                [issue(3, body="Priority: P2"), issue(2, body="Priority: P1"), issue(1)],
                [2, 3, 1],
            ),
            "P0 M ahead of P1 XS": (
                [issue(1, body="Priority: P1. Size: XS."), issue(2, body="Priority: P0. Size: M.")],
                [2, 1],
            ),
            "XS first below P0": (
                [
                    issue(2, body="Priority: P1. Size: S."),
                    issue(3, body="Priority: P2. Size: XS."),
                    issue(1, body="Priority: P1. Size: XS."),
                ],
                [1, 3, 2],
            ),
            "no size line ranks with the non-XS": (
                [
                    issue(1, body="Priority: P1. Size: XS."),
                    issue(2, body="Priority: P0"),
                    issue(3, body="x" * 10),
                ],
                [2, 1, 3],
            ),
        }
        for name, (stories, want) in cases.items():
            with self.subTest(name):
                self.assertEqual(want, [i["number"] for i in sorted(stories, key=open_issues.rank)])

    def test_a_failed_or_unreadable_read_returns_none(self):
        for name, reply in (("gh exits 1", mock.Mock(returncode=1, stdout='{"number":1}\n')), ("unreadable reply", mock.Mock(returncode=0, stdout="not json"))):
            with self.subTest(name), mock.patch.object(gh_budget, "refusal", return_value=""), mock.patch.object(outsiders.subprocess, "run", return_value=reply):
                self.assertIsNone(open_issues.fetch("o/a"))

    def test_fetch_skips_pull_requests_and_honours_a_hold(self):
        out = '{"number":1,"title":"a"}\n{"number":2,"pull_request":{}}\n'
        with mock.patch.object(gh_budget, "refusal", return_value=""), mock.patch.object(outsiders.subprocess, "run", return_value=mock.Mock(returncode=0, stdout=out)):
            self.assertEqual([1], [i["number"] for i in open_issues.fetch("o/a")])
        with mock.patch.object(gh_budget, "refusal", return_value="held") as refusal, mock.patch.object(outsiders.subprocess, "run") as ran:
            self.assertIsNone(open_issues.fetch("o/a"))
            ran.assert_not_called()
            refusal.assert_called_with("rest")

    def test_a_full_minute_is_waited_out_and_the_stories_are_read(self):
        full = "This machine has made 30 gh calls in the last minute, the cap under GitHub's limit. Try again in 3 seconds."
        reply = mock.Mock(returncode=0, stdout='{"number":1}\n')
        with mock.patch.object(gh_budget, "refusal", return_value=""), mock.patch.object(gh_budget, "reserve_call", side_effect=[full, ""]), \
                mock.patch.object(gh_budget.time, "sleep") as slept, mock.patch.object(gh_budget.subprocess, "run", return_value=reply):
            self.assertEqual([{"number": 1}], open_issues.fetch("o/a"))
        slept.assert_called_once_with(3)


if __name__ == "__main__":
    unittest.main()
