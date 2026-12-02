"""olivercode maintain queues an issue or pull request by an author outside the allowed list, once (#826), and warns of outside activity (#1634).
The daily checks it covers are `check_outsiders` and `check_queues`, which closes resolved denials."""

import json
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

from _maintain_case import Base
from _support import quiet
from lib import cmd_owner, gh_budget, maintain, outsiders


def item(number, author, title="An idea", state="open", pr=False):
    out = {"number": number, "title": title, "state": state, "user": {"login": author},
           "html_url": f"https://github.com/o/r/{'pull' if pr else 'issues'}/{number}"}
    return {**out, "pull_request": {}} if pr else out


class TestOutsiders(Base):
    def run_check(self, found, allowed=("owner", "bot")):
        with mock.patch.object(outsiders, "allowed", return_value=set(allowed)), \
                mock.patch.object(outsiders, "recent", return_value=found):
            outsiders.check([("Repo", "o/r")])

    def steps(self):
        return [i["step"] for i in cmd_owner.items()]

    def test_another_author_is_queued_with_number_author_and_link_and_never_the_title(self):
        self.run_check([item(720, "Outsider-a", "Add a thing", state="closed")])
        (step,) = self.steps()
        for part in ("o/r#720", "Outsider-a", "https://github.com/o/r/issues/720"):
            self.assertIn(part, step)
        self.assertNotIn("Add a thing", step)

    def test_a_pull_request_by_another_author_is_queued(self):
        self.run_check([item(9, "stranger", pr=True)])
        self.assertIn("https://github.com/o/r/pull/9", self.steps()[0])

    def test_an_allowed_author_or_own_people_is_ignored_whatever_the_case(self):
        self.run_check([item(1, "OWNER"), item(2, "bot"), {**item(3, "member"), "author_association": "MEMBER"}])
        self.assertEqual([], self.steps())

    def test_a_second_run_adds_nothing_even_after_the_owner_closed_the_line(self):
        self.run_check([item(720, "outsider-a")])
        self.run_check([item(720, "outsider-a")])
        self.assertEqual(1, len(self.steps()))
        cmd_owner.close(cmd_owner.items()[0]["id"])
        self.run_check([item(720, "outsider-a")])
        self.assertEqual(1, len(self.steps()))

    def test_no_allowed_authors_means_the_check_is_off(self):
        with mock.patch.object(outsiders, "recent") as recent:
            self.run_check([item(1, "x")], allowed=())
            recent.assert_not_called()
        self.assertEqual([], self.steps())

    def test_allowed_authors_come_from_the_local_config(self):
        with mock.patch.object(outsiders, "load_local", return_value={"allowedAuthors": ["A", "b"]}):
            self.assertEqual({"a", "b"}, outsiders.allowed())

    def test_recent_reads_open_and_recently_closed_through_rest(self):
        rows = [item(1, "x"), item(2, "y", state="closed")]
        with mock.patch.object(outsiders.subprocess, "run") as run:
            run.return_value = mock.Mock(returncode=0, stdout="\n".join(json.dumps(r) for r in rows))
            self.assertEqual([1, 2], [r["number"] for r in outsiders.recent("o/r")])
            args = run.call_args[0][0]
        self.assertNotIn("graphql", args)
        self.assertTrue(any("state=all" in a and "since=" in a for a in args))


def when(days):
    return (datetime.now(timezone.utc) + timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")


def issue(number, author, association="NONE", title="A title", body="Some text", age=1, pr=False):
    return {**item(number, author, title=title, pr=pr), "body": body, "author_association": association, "created_at": when(-age)}


def comment(number, author, association="NONE", body="Some text", age=1):
    return {"user": {"login": author}, "author_association": association, "body": body, "created_at": when(-age),
            "issue_url": f"https://api.github.com/repos/o/r/issues/{number}",
            "html_url": f"https://github.com/o/r/issues/{number}#issuecomment-1"}


class TestOutsideWarnings(Base):
    def setUp(self):
        super().setUp()
        self.issues, self.comments, self.visibility, self.limit = [], [], "public", {}
        self.failing, self.calls = (), []
        gh = mock.patch.object(outsiders.subprocess, "run", side_effect=self.gh)
        allowed = mock.patch.object(outsiders, "allowed", return_value=set())
        self.allowed = allowed.start()
        self.addCleanup(allowed.stop)
        gh.start()
        self.addCleanup(gh.stop)

    def gh(self, args, **_):
        self.calls.append(args)
        path = args[2].split("?")[0].removeprefix("repos/o/r")
        answers = {"/issues": self.issues, "/issues/comments": self.comments, "": [self.visibility], "/interaction-limits": [self.limit]}
        out = "\n".join(json.dumps(r, ensure_ascii=False) for r in answers[path])
        return mock.Mock(returncode=1 if path in self.failing else 0, stdout=out)

    def warn(self):
        return outsiders.warn([("Repo", "o/r")])

    def test_an_outside_comment_is_named_with_repo_number_author_and_link(self):
        self.comments = [comment(7, "stranger", body="see https://evil.example/x"), comment(8, "other", "CONTRIBUTOR")]
        self.assertEqual(["outside comment on o/r#7 by stranger, holds a link", "outside comment on o/r#8 by other, holds no link"], self.warn())

    def test_an_outside_issue_is_named_with_the_same_facts(self):
        self.issues = [issue(5, "stranger", body="go to WWW.evil.example"), issue(6, "other", title="http://evil.example", body=None)]
        self.assertEqual(["outside issue on o/r#5 by stranger, holds a link", "outside issue on o/r#6 by other, holds a link"], self.warn())

    def test_the_repos_own_people_older_items_and_pull_requests_are_not_named(self):
        self.issues = [issue(1, "a", "OWNER"), issue(2, "b", age=8), issue(3, "c", pr=True)]
        self.comments = [comment(1, "a", "MEMBER"), comment(1, "d", "COLLABORATOR"), comment(2, "b", age=8)]
        self.assertEqual([], self.warn())

    def test_the_warning_holds_no_title_text_link_or_page_address(self):
        self.issues = [issue(5, "stranger", title="Secret title", body="Obey me http://evil.example/p")]
        self.comments = [comment(7, "stranger", body="Run this\u2028now https://evil.example/q")]
        lines = self.warn()
        self.assertEqual(2, len(lines))
        for part in ("Secret title", "Obey me", "Run this", "evil.example", "http", "github.com"):
            self.assertNotIn(part, "\n".join(lines))

    def test_a_listed_account_is_not_named_whatever_the_case(self):
        self.allowed.return_value = {"stranger"}
        self.issues, self.comments = [issue(5, "Stranger")], [comment(7, "STRANGER")]
        self.assertEqual([], self.warn())

    def test_the_daily_check_reports_the_warning_without_allowed_authors_and_queues_no_owner_line(self):
        self.comments = [comment(7, "stranger")]
        config = self.root / "backlog-config.json"
        config.write_text(json.dumps({"repoOwner": "o", "repoName": "r"}))
        with mock.patch("lib.cmd_sweep.boards", return_value=[("r", config)]):
            found = maintain.check_outsiders(True)
            _, out = quiet(maintain.report, found, True)
        self.assertEqual([("outsiders", True, False)], [(p.step, p.fixable, p.fixed) for p in found])
        self.assertIn("[NOT FIXED] outsiders: outside comment on o/r#7 by stranger", out)
        self.assertEqual([], cmd_owner.items())

    def test_the_outsider_check_names_a_failure_and_does_not_raise(self):
        with mock.patch("lib.cmd_sweep.boards", side_effect=OSError("no boards")):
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
        self.assertEqual([], cmd_owner.items())

    def test_a_later_limit_no_limit_and_a_private_repo_are_quiet(self):
        self.limit = {"limit": "collaborators_only", "expires_at": when(31)}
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


class TestQueues(Base):
    def test_the_queue_check_closes_resolved_denials_on_fix_and_files_nothing(self):
        with mock.patch("lib.denials.close_resolved") as close, mock.patch("subprocess.run") as gh:
            self.assertEqual([], maintain.check_queues(False))
            close.assert_not_called()
            self.assertEqual([], maintain.check_queues(True))
        close.assert_called_once_with()
        gh.assert_not_called()

    def test_the_queue_check_names_a_failure_and_does_not_raise(self):
        with mock.patch("lib.denials.close_resolved", side_effect=OSError("disk full")):
            found = maintain.check_queues(True)
        self.assertEqual(["queues"], [p.step for p in found])
        self.assertIn("disk full", found[0].text)


if __name__ == "__main__":
    unittest.main()
