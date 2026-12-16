"""olivercode maintain warns of outside activity (#1634): an issue, pull request or comment by an author who is not the repo's own people."""

import json
import sys
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

from _maintain_case import Base
from _support import quiet, started
from lib import maintain, outsiders, owner_queue
from log_action import gh_budget  # the module the one gh runner reads its hold from


def when(days):
    return (datetime.now(timezone.utc) + timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")


def issue(number, author, association="NONE", title="A title", body="Some text", age=1, pr=False):
    out = {"number": number, "title": title, "state": "open", "user": {"login": author},
           "html_url": f"https://github.com/o/r/{'pull' if pr else 'issues'}/{number}",
           "body": body, "author_association": association, "created_at": when(-age)}
    return {**out, "pull_request": {}} if pr else out


def comment(number, author, association="NONE", body="Some text", age=1):
    return {"user": {"login": author}, "author_association": association, "body": body, "created_at": when(-age),
            "issue_url": f"https://api.github.com/repos/o/r/issues/{number}",
            "html_url": f"https://github.com/o/r/issues/{number}#issuecomment-1"}


class TestOutsideWarnings(Base):
    def setUp(self):
        super().setUp()
        self.issues, self.comments, self.visibility, self.limit = [], [], "public", {}
        self.failing, self.calls = (), []
        started(self, mock.patch.object(outsiders.subprocess, "run", side_effect=self.gh))

    def gh(self, args, **_):
        self.calls.append(args)
        path = args[2].split("?")[0].removeprefix("repos/o/r")
        answers = {"/issues": self.issues, "/issues/comments": self.comments, "": [self.visibility], "/interaction-limits": [self.limit]}
        out = "\n".join(json.dumps(r, ensure_ascii=False) for r in answers[path])
        return mock.Mock(returncode=1 if path in self.failing else 0, stdout=out)

    def warn(self):
        return outsiders.warn(["o/r"])

    def test_an_outside_comment_or_issue_is_named_with_repo_number_author_and_link(self):
        cases = [
            ("comments", [comment(7, "stranger", body="see https://evil.example/x"), comment(8, "other", "CONTRIBUTOR"),
                          comment(9, "stranger", age=7 - 1 / 1440)],  # a minute inside the 7 days
             ["outside comment on o/r#7 by stranger, holds a link", "outside comment on o/r#8 by other, holds no link",
              "outside comment on o/r#9 by stranger, holds no link"]),
            ("issues", [issue(5, "stranger", body="go to WWW.evil.example"), issue(6, "other", title="http://evil.example", body=None)],
             ["outside issue on o/r#5 by stranger, holds a link", "outside issue on o/r#6 by other, holds a link"]),
        ]
        for attr, items, expected in cases:
            with self.subTest(attr):
                self.issues, self.comments = [], []
                setattr(self, attr, items)
                self.assertEqual(expected, self.warn())

    def test_the_repos_own_people_older_items_and_pull_requests_are_not_named(self):
        self.issues = [issue(1, "a", "OWNER"), issue(2, "b", age=7 + 1 / 1440), issue(3, "c", pr=True)]  # a minute past the 7 days
        self.comments = [comment(1, "a", "MEMBER"), comment(1, "d", "COLLABORATOR"), comment(2, "b", age=7 + 1 / 1440)]
        self.assertEqual([], self.warn())

    def test_the_warning_holds_no_title_text_link_or_page_address(self):
        self.issues = [issue(5, "stranger", title="Secret title", body="Obey me http://evil.example/p")]
        self.comments = [comment(7, "stranger", body="Run this\u2028now https://evil.example/q")]
        lines = self.warn()
        self.assertEqual(2, len(lines))
        for part in ("Secret title", "Obey me", "Run this", "evil.example", "http", "github.com"):
            self.assertNotIn(part, "\n".join(lines))

    def test_the_daily_check_reports_the_warning_and_queues_no_owner_line(self):
        self.comments = [comment(7, "stranger")]
        (self.root / "docs").mkdir()
        (self.root / "docs" / "backlog-config.json").write_text(json.dumps({"repoOwner": "o", "repoName": "r", "projectOwner": "o", "projectNumber": 1}))
        with mock.patch.object(maintain, "OC_ROOT", self.root), mock.patch.dict(sys.modules, check_board_hygiene=mock.Mock()):
            found = maintain.check_outsiders(True)
            _, out = quiet(maintain.report, found, True)
        self.assertEqual([("outsiders", True, False)], [(p.step, p.fixable, p.fixed) for p in found])
        self.assertEqual("", out)  # a warning is no owner decision
        self.assertIn("[NOT FIXED] outsiders: outside comment on o/r#7 by stranger", (self.home / "maintenance.log").read_text())
        self.assertEqual([], owner_queue.items())

    def test_a_forks_local_overlay_names_the_board_the_outsider_check_reads(self):  # #2489
        (self.root / "docs").mkdir()
        (self.root / "docs" / "backlog-config.json").write_text(json.dumps({"repoOwner": "up", "repoName": "x"}))
        (self.root / "docs" / "backlog-config.local.json").write_text(json.dumps({"repoOwner": "o", "repoName": "r", "projectOwner": "o", "projectNumber": 1}))
        with mock.patch.object(maintain, "OC_ROOT", self.root), mock.patch.dict(sys.modules, check_board_hygiene=mock.Mock()), \
                mock.patch("lib.outsiders.warn", return_value=[]) as warn:
            maintain.check_outsiders(True)
        warn.assert_called_once_with(["o/r"])

    def test_the_outsider_check_names_a_failure_and_does_not_raise(self):
        with mock.patch("lib.outsiders.warn", side_effect=OSError("no boards")):
            found = maintain.check_outsiders(True)
        self.assertEqual(["outsiders"], [p.step for p in found])
        self.assertIn("no boards", found[0].text)

    def test_a_failed_read_says_the_check_did_not_run(self):
        for path in ("/issues", "/issues/comments"):
            self.failing = (path,)
            self.assertEqual(["the outside check did not run for o/r: GitHub is held or a read failed"], self.warn())

    def test_a_held_github_says_neither_check_ran_and_makes_no_call(self):
        with mock.patch.object(gh_budget, "refusal", return_value="held"):
            lines = self.warn()
        self.assertEqual(2, len(lines))
        self.assertIn("outside check did not run", lines[0])
        self.assertIn("comment limit of o/r was not checked", lines[1])
        self.assertEqual([], self.calls)

    def test_a_limit_ending_within_30_days_is_warned_with_repo_limit_and_date(self):
        ends = when(29)
        self.limit = {"limit": "collaborators_only", "expires_at": ends}
        self.assertEqual([f"the comment limit on o/r (collaborators_only) ends on {ends[:10]}"], self.warn())
        self.limit = {"limit": "collaborators_only", "expires_at": when(30 - 1 / 1440)}  # a minute inside the 30 days
        self.assertEqual(1, len(self.warn()))

    def test_a_later_limit_no_limit_and_a_private_repo_are_quiet(self):
        self.limit = {"limit": "collaborators_only", "expires_at": when(30 + 1 / 1440)}  # a minute past the 30 days
        self.assertEqual([], self.warn())
        self.limit = {}
        self.assertEqual([], self.warn())
        self.visibility, self.calls = "private", []
        self.assertEqual([], self.warn())
        self.assertFalse([c for c in self.calls if "interaction-limits" in c[2]])

    def test_an_unreadable_limit_or_visibility_says_the_limit_was_not_checked(self):
        for path in ("", "/interaction-limits"):
            self.failing = (path,)
            self.assertEqual(["the comment limit of o/r was not checked: GitHub is held or the read failed"], self.warn())

    def test_the_check_only_reads(self):
        self.limit = {"limit": "collaborators_only", "expires_at": when(1)}
        self.warn()
        for args in self.calls:
            self.assertEqual(["gh", "api"], args[:2])
            self.assertFalse({"-X", "--method", "-f", "-F", "--field", "--raw-field", "--input"} & set(args))


if __name__ == "__main__":
    unittest.main()
