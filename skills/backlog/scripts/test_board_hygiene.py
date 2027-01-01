"""Test the sweep checks (status drift, required fields, duplicate cards, close gate), the REST reads and the config guards.
Run: python3 -m unittest discover -p "test_*.py"   (from this folder)
"""
import contextlib
import copy
import json
import os
import subprocess
import tempfile
import io
import sys
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "tests"))
from _support import git, scratch_repo  # noqa: E402  isolates git from the machine's settings
import check_board_hygiene as bh

CONFIG = {"repoOwner": "o", "repoName": "r", "fields": {}}


def item(number, status):
    content = {"number": number, "repository": "o/r", "title": "t"}
    return {"content": content, "status": status, "priority": "P1", "size": "S", "work Type": "Story"}


class DimensionScoping(unittest.TestCase):
    """--dimension limits a run to the named dimensions. No network: every read is replaced."""
    CFG = json.loads((Path(__file__).resolve().parent / "fixtures" / "backlog-config.json").read_text(encoding="utf-8"))

    def run_main(self, *flags):
        calls = []
        def spy(name):
            return lambda *a, **k: calls.append(name) or []
        patches = [
            mock.patch.object(bh, "load_config", return_value=self.CFG),
            mock.patch.object(bh, "load_items", return_value=[]),
            mock.patch.object(bh, "live_status_names", return_value={}),
            mock.patch.object(bh, "check_required_fields", spy("fields")),
            mock.patch.object(bh, "check_status_drift", spy("drift")),
            mock.patch.object(bh, "check_duplicate_cards", spy("duplicates")),
            mock.patch.object(bh, "check_close_gate", spy("close-gate")),
            mock.patch.object(bh, "check_grooming", spy("groom")),
            mock.patch("sys.argv", ["check_board_hygiene.py", "--config", "x.json", *flags]),
        ]
        with contextlib.ExitStack() as stack, redirect_stdout(io.StringIO()):
            for p in patches:
                stack.enter_context(p)
            bh.main()
        return calls

    def test_no_flag_runs_every_dimension(self):
        self.assertEqual({"fields", "drift", "duplicates", "close-gate", "groom"},
                         set(self.run_main()))

    def test_the_post_filing_pair_runs_only_fields_and_duplicates(self):
        self.assertEqual(["fields", "duplicates"],
                         self.run_main("--dimension", "fields", "--dimension", "duplicates"))


class Drift(unittest.TestCase):
    def setUp(self):
        self.enterContext(mock.patch.object(bh, "run_gh_soft", return_value=None))  # no REST read, so the fake gh below answers
        self.enterContext(mock.patch.object(bh, "run_gh", lambda args: json.dumps([
            {"number": 1, "state": "CLOSED", "title": "t"},
            {"number": 2, "state": "OPEN", "title": "t"},
            {"number": 3, "state": "OPEN", "title": "t"},
        ])))

    def test_closed_issue_on_open_status_and_open_issue_off_board_are_flagged(self):
        problems = bh.check_status_drift([item(1, "In Progress"), item(2, "Complete")], CONFIG)
        self.assertEqual(3, len(problems))
        self.assertEqual(3, len(bh.check_status_drift([item(1, "In Progress"), item(2, "Complete")], dict(CONFIG, repoOwner=CONFIG["repoOwner"].upper(), repoName=CONFIG["repoName"].upper()))), "case does not hide the repo")
        no_repo = {"content": {"number": 1, "title": "t"}, "status": "In Progress"}  # a card with no repository counts as the config's own repo
        self.assertEqual(3, len(bh.check_status_drift([no_repo, item(2, "Complete")], CONFIG)))

    def test_a_board_with_no_card_of_the_own_repo_still_lists_its_open_issues(self):
        elsewhere = item(1, "Backlog")
        elsewhere["content"]["repository"] = "o/elsewhere"
        problems = bh.check_status_drift([elsewhere], CONFIG)
        self.assertTrue(any("open issue not on the board" in p for p in problems))

    def test_a_comment_that_only_mentions_builder_is_not_an_entry(self):
        mention = [{"body": "Role: builder is next\n- Role: builder"}]
        self.assertEqual([], bh.built_not_moved([item(1, "Ready")], {1: mention}))


class BoardSpelling(unittest.TestCase):
    """A board that names its columns "Done" and "In progress" and has no Work Type field."""
    CFG = {"repoOwner": "o", "repoName": "r", "fields": {"status": {"id": "F", "options": {
        "Backlog": "a", "Ready": "b", "In Progress": "c", "Complete": "d"}}}}
    LIVE = {"a": "Backlog", "b": "Ready", "c": "In progress", "d": "Done"}

    def test_finished_and_open_names_come_from_the_live_board(self):
        finished, open_names = bh.resolve_statuses(self.CFG, self.LIVE)
        self.assertEqual("Done", finished)
        self.assertEqual({"Backlog", "Ready", "In progress"}, open_names)

    def test_the_issue_list_and_the_board_come_from_rest_when_it_answers(self):
        rest_issues = [{"number": 1, "state": "CLOSED", "title": "t"}]
        with mock.patch.object(bh.board_rest, "repo_issues", return_value=rest_issues), \
                mock.patch.object(bh, "run_gh", side_effect=AssertionError("GraphQL read")):
            self.assertEqual([], bh.check_status_drift([item(1, "Done")], self.CFG, "Done"))
        many = [{"number": n, "state": "CLOSED", "title": "t"} for n in range(1, bh.ITEM_LIMIT + 1)]
        with mock.patch.object(bh.board_rest, "repo_issues", return_value=many), \
                mock.patch.object(bh, "run_gh", side_effect=AssertionError("GraphQL read")):
            bh.check_status_drift([item(1, "Done")], self.CFG, "Done")  # the REST path has no list limit
        with mock.patch.object(bh.board_rest, "project_items", return_value=[{"id": 1}]), \
                mock.patch.object(bh, "run_gh", side_effect=AssertionError("GraphQL read")):
            self.assertEqual([{"id": 1}], bh.fetch_items(self.CFG))

    def test_in_progress_items_are_checked_under_the_board_spelling(self):
        it = item(2, "In progress")
        it["size"] = None
        _, open_names = bh.resolve_statuses(self.CFG, self.LIVE)
        self.assertEqual(1, len(bh.check_required_fields([it], self.CFG, open_names)))


class DuplicateCards(unittest.TestCase):
    def test_two_cards_for_one_issue_are_reported_with_their_statuses(self):
        items = [item(1, "Backlog"), item(1, "Complete"), item(2, "Ready")]
        found = bh.check_duplicate_cards(items)
        self.assertEqual(["o/r#1: 2 cards (Backlog, Complete, conflicting Status)"], found)


class Grooming(unittest.TestCase):
    @staticmethod
    def titled(number, status, title, work="Story"):
        found = item(number, status)
        found["content"]["title"] = title
        found["work Type"] = work
        return found

    def test_built_work_lagging_epics_and_overlapping_titles_are_flagged(self):
        builder = [{"body": "Agent action\n- Agent: b\n- Role: builder\n- Result: built"}]
        found = bh.built_not_moved([item(1, "Ready"), item(2, "QA"), item(3, "Backlog")],
                                   {1: builder, 2: builder, 3: [{"body": "a note"}]})
        self.assertEqual(["#1"], [f.split()[0] for f in found])

        epics = [self.titled(n, s, "e", "Epic") for n, s in
                 ((10, "Ready"), (11, "Backlog"), (12, "In Progress"), (13, "Complete"))]
        found = bh.epic_rollup(epics, {10: (3, 3), 11: (4, 1), 12: (4, 1), 13: (2, 2)}, "Complete")
        self.assertEqual(2, len(found))
        self.assertTrue(found[0].startswith("#10") and found[0].endswith("to Complete"))
        self.assertTrue(found[1].startswith("#11") and found[1].endswith("to In Progress"))

        stories = [self.titled(20, "Ready", "Fix the audit skill script paths"),
                   self.titled(21, "Backlog", "Audit skill: one script path style"),
                   self.titled(22, "Ready", "Rewrite the README"),
                   self.titled(23, "Ready", "Epic: audit skill script paths", "Epic")]
        found = bh.overlapping_titles(stories, {"Ready", "Backlog"})
        self.assertEqual(1, len(found))
        self.assertIn("#20 and #21", found[0])
        template = [self.titled(30, "Ready", "sampleeditor is audited and its ledger is current"),
                    self.titled(31, "Ready", "sample-planning-tool is audited and its ledger is current")]
        self.assertEqual([], bh.overlapping_titles(template, {"Ready"}), "one template, two subjects")


class EpicSummariesScope(unittest.TestCase):
    def test_an_epic_of_another_repo_is_not_counted(self):
        own = {"number": 1, "repository": "acme/widgets"}
        other = {"number": 2, "repository": "acme/other"}
        items = [{"content": c, "status": "Backlog", "work Type": "Epic"} for c in (own, other)]
        listed = [{"number": n, "state": "OPEN", "title": "e", "sub_issues_summary": {"total": 3, "completed": 1}} for n in (1, 2)]
        with mock.patch.object(bh.board_rest, "repo_issues", return_value=listed) as read:
            out = bh.epic_summaries(items, {"repoOwner": "acme", "repoName": "widgets"}, "Complete")
        self.assertEqual({1: (3, 1)}, out)
        read.assert_called_once_with("acme/widgets", bh.run_gh)


class GroomingReads(unittest.TestCase):
    """The grooming sweep reads its epic counts from one issue list and comments only for waiting items."""

    def test_epics_share_one_issue_list_and_only_waiting_items_have_comments_read(self):
        items = [Grooming.titled(n, "In Progress", "e", "Epic") for n in range(100, 130)]
        items += [Grooming.titled(1, "Ready", "story one"), Grooming.titled(2, "QA", "story two"),
                  Grooming.titled(3, "Backlog", "story three"), Grooming.titled(4, "Complete", "story four")]
        foreign = Grooming.titled(9, "Ready", "story of another repo")
        foreign["content"]["repository"] = "o/other"
        items.append(foreign)
        calls = []

        def runner(args):
            calls.append(args)
            if any("issues?state=all" in a for a in args):
                return "\n".join(json.dumps({"number": n, "state": "OPEN", "title": "e", "sub_issues_summary": {"total": 2, "completed": 2}})
                                 for n in range(100, 130))
            if args[1:2] == ["repos/o/r/issues/1/comments"]:
                return json.dumps([[{"body": "Agent action\n- Agent: b\n- Role: builder\n- Result: built", "author_association": "OWNER"}]])
            return "[]"

        found = bh.check_grooming(items, CONFIG, "Complete", {"Ready", "Backlog"}, runner)
        self.assertFalse([c for c in calls if "graphql" in c], "the epic counts spend no GraphQL points")
        self.assertEqual(1, sum(any("issues?state=all" in a for a in c) for c in calls), "one issue list holds all 30 epics' counts")
        self.assertEqual(["repos/o/r/issues/1/comments", "repos/o/r/issues/3/comments"], [c[1] for c in calls if "comments" in c[1]])
        self.assertEqual(len(calls), 3, "the card of another repo is never looked up")
        self.assertTrue(any(f.startswith("o/other#9") and "another repo" in f for f in found))
        self.assertEqual(30, sum(1 for f in found if "sub-issues closed" in f))
        self.assertTrue(any(f.startswith("#1 ") and "builder entry" in f for f in found))

    def test_only_a_builder_entry_by_the_repos_own_people_counts(self):  # #1630
        for who, listed in (("OWNER", True), ("MEMBER", True), ("COLLABORATOR", True), ("CONTRIBUTOR", False), ("NONE", False)):
            with self.subTest(who=who):
                pages = json.dumps([[{"body": "Agent action\n- Agent: b\n- Role: builder\n- Result: built", "author_association": who}]])
                found = bh.check_grooming([Grooming.titled(1, "Ready", "story one")], CONFIG, "Complete", {"Ready"}, lambda args: pages)
                self.assertEqual(listed, any("builder entry" in f for f in found))


class ConfigLoading(unittest.TestCase):
    def test_no_path_or_a_missing_file_exits_with_a_message_naming_the_flag(self):
        for path in (None, Path("/nonexistent/backlog-config.json")):
            with self.assertRaises(SystemExit) as raised:
                bh.load_config(path)
            self.assertIn("--config", str(raised.exception))
            self.assertIn("backlog-setup --apply", str(raised.exception))


class RestOnly(unittest.TestCase):
    def test_a_board_rest_cannot_read_stops_the_run_with_no_graphql_call(self):
        with tempfile.TemporaryDirectory() as home, \
                mock.patch.dict("os.environ", {"OLIVERCODE_HOME": home}), \
                mock.patch.object(bh, "run_gh_soft", return_value=None), \
                mock.patch.object(bh, "run_gh", side_effect=AssertionError("GraphQL read")), \
                self.assertRaises(SystemExit) as raised:
            bh.load_items({"projectNumber": 1, "projectOwner": "o"})
        self.assertIn("the board could not be read over REST", str(raised.exception))


class CloseGateDimension(unittest.TestCase):
    CFG = {"repoOwner": "o", "repoName": "r", "closeGateFromIssue": 50}

    @staticmethod
    def own(body, who="OWNER"):
        return {"body": body, "author_association": who}

    @staticmethod
    def runner(comments_by_issue, reasons=None):
        def run(args):
            number = int(args[0].split("/")[-2] if "--slurp" in args else args[0].split("/")[-1])
            if "--slurp" in args:
                return subprocess.CompletedProcess([], 0, json.dumps([comments_by_issue.get(number, [])]), "")
            if ".state_reason" in args:
                return subprocess.CompletedProcess([], 0, f"{(reasons or {}).get(number, 'null')}\n", "")
            return subprocess.CompletedProcess([], 0, "", "")
        return run

    def test_an_issue_closed_without_the_mark_is_flagged_with_its_number_and_fix(self):
        for reason in ("null", "completed"):
            with self.subTest(reason=reason):
                items = [item(60, "Complete"), item(61, "Complete")]
                run = self.runner({61: [self.own("done\n\nClosed by complete_story.py.")], 60: [self.own("Closing.")]}, {60: reason})
                seen = []
                found = bh.check_close_gate(items, self.CFG, runner=lambda a: seen.append(a) or run(a))
                self.assertEqual(4, len(seen), "two REST calls per finished item")
                self.assertIn(["repos/o/r/issues/60/comments", "--paginate", "--slurp"], seen, "the comments call names no second `api`")
                self.assertEqual(1, len(found))
                self.assertIn("#60", found[0])
                self.assertIn("reopen #60 and run complete_story.py --story 60", found[0])

    def test_only_a_close_mark_by_the_repos_own_people_counts(self):  # #1630
        for who, gaps in (("OWNER", 0), ("MEMBER", 0), ("COLLABORATOR", 0), ("CONTRIBUTOR", 1), ("NONE", 1)):
            with self.subTest(who=who):
                comments = {60: [self.own("Closed by complete_story.py.", who)]}
                found = bh.check_close_gate([item(60, "Complete")], self.CFG, runner=self.runner(comments))
                self.assertEqual(gaps, len(found))
                self.assertTrue(all("closed without complete_story.py" in f for f in found))

    def test_a_not_planned_close_is_flagged_only_when_its_last_own_comment_names_no_reason(self):  # #2043
        cases = (
            ("a replacement story", [self.own("Duplicate of #70. Findings folded into #70.")], 0),
            ("a finding", [self.own("Not planned: the finding is a known limit.")], 0),
            ("no reason", [self.own("Closing.")], 1),
            ("a reason only in an earlier comment", [self.own("Duplicate of #70."), self.own("Closing.")], 1),
            ("a reason only from a stranger", [self.own("Closing."), self.own("Duplicate of #70.", "CONTRIBUTOR")], 1),
        )
        for label, comments, gaps in cases:
            with self.subTest(label):
                found = bh.check_close_gate([item(60, "Complete")], self.CFG, runner=self.runner({60: comments}, {60: "not_planned"}))
                self.assertEqual(gaps, len(found))
                self.assertTrue(all("closed as not planned with no reason" in f for f in found))

    def test_a_comment_that_only_quotes_the_mark_does_not_count(self):
        quoted = {60: [self.own("> Closed by complete_story.py."), self.own("Closed by complete_story.py. is the mark\nthanks")]}
        self.assertEqual(1, len(bh.check_close_gate([item(60, "Complete")], self.CFG, runner=self.runner(quoted))))

    def test_older_and_open_items_and_a_null_key_are_not_read(self):
        def boom(args):
            raise AssertionError("read")
        self.assertEqual([], bh.check_close_gate([item(60, "Complete")], dict(self.CFG, closeGateFromIssue=None), runner=boom))
        self.assertEqual([], bh.check_close_gate([item(40, "Complete"), item(60, "Ready")], self.CFG, runner=boom))

    def test_a_failed_read_stops_the_check_and_a_bad_key_is_refused(self):
        bad = lambda args: subprocess.CompletedProcess([], 1, "", "boom")
        with self.assertRaises(SystemExit):
            bh.check_close_gate([item(60, "Complete")], self.CFG, runner=bad)
        with self.assertRaises(SystemExit):
            bh.check_close_gate([], dict(self.CFG, closeGateFromIssue="50"))


def repo(tmp, origin):
    scratch_repo(tmp)
    git(tmp, "remote", "add", "origin", origin)


def write(tmp, config):
    path = Path(tmp) / "backlog-config.json"
    path.write_text(json.dumps(config))
    return path


class ForkGuard(unittest.TestCase):
    REAL = {"repoOwner": "owner", "repoName": "Repo", "projectNumber": 1,
            "projectId": "PVT_x", "fields": {}}

    def test_a_config_for_another_owners_repo_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo(tmp, "https://github.com/someone-else/Repo.git")
            with self.assertRaises(SystemExit) as raised:
                bh.load_config(write(tmp, self.REAL))
        self.assertIn("fork", str(raised.exception))
        self.assertIn("backlog-setup --apply", str(raised.exception))

    def test_the_example_is_refused_as_a_live_config(self):
        example = Path(__file__).resolve().parents[3] / "shared" / "backlog-config.example.json"
        self.assertIn("closeGateFromIssue", json.loads(example.read_text(encoding="utf-8")))  # a key the close gate reads
        base = json.loads((example.parent / "kanban-baseline.json").read_text(encoding="utf-8"))
        shipped = {k: list(v["options"]) for k, v in json.loads(example.read_text(encoding="utf-8"))["fields"].items()}
        self.assertEqual({"status": base["lanes"], **{k.replace(" ", "").lower(): v for k, v in base["fields"].items()}},
                         {k.lower(): v for k, v in shipped.items()})  # the example lists the baseline's lanes and options
        with self.assertRaises(SystemExit) as raised:
            bh.load_config(example)
        self.assertIn("placeholder", str(raised.exception))


class PushAccess(unittest.TestCase):
    """--verify-config through main(), with a stand-in `gh` on PATH that records its arguments. Push access is read
    through log_action.write_refusal, the same one function a comment's write is refused by."""

    def verify(self, answer, config=ForkGuard.REAL):
        """(exit value, output, gh calls) for a checkout whose origin matches ForkGuard.REAL. `answer` is the stand-in's shell body."""
        with tempfile.TemporaryDirectory() as tmp:
            repo(tmp, "https://github.com/owner/Repo.git")
            path = write(tmp, config)
            log, gh = Path(tmp) / "calls", Path(tmp) / "gh"
            gh.write_text(f'#!/bin/sh\necho "$@" >> "{log}"\n{answer}\n')
            gh.chmod(0o755)
            code, out = None, io.StringIO()
            with mock.patch.dict("os.environ", {"PATH": f"{tmp}{os.pathsep}{os.environ['PATH']}", "OLIVERCODE_HOME": tmp}), \
                    mock.patch("sys.argv", ["check_board_hygiene.py", "--config", str(path), "--verify-config"]), \
                    redirect_stdout(out):
                try:
                    bh.main()
                except SystemExit as stop:
                    code = stop.code
            return code, out.getvalue(), log.read_text().splitlines() if log.exists() else []

    def test_an_account_that_cannot_push_is_stopped_after_one_read(self):
        code, out, calls = self.verify('echo \'{"permissions": {"push": false}}\'')
        for words in ("cannot push", "point origin at your own repo", "then run `olivercode backlog-setup --apply`"):
            self.assertIn(words, code)
        self.assertEqual("", out)
        self.assertEqual(["api repos/owner/Repo"], calls)

    def test_access_that_is_not_read_is_stopped(self):
        for answer in ("exit 1", "echo null"):
            with self.subTest(answer=answer):
                self.assertIn("could not be read", self.verify(answer)[0])

    def test_placeholders_stop_with_no_gh_call(self):
        code, _, calls = self.verify('echo \'{"permissions": {"push": true}}\'', dict(ForkGuard.REAL, projectId="PVT_..."))
        self.assertIn("placeholder", code)
        self.assertEqual([], calls)


class BudgetAndCache(unittest.TestCase):
    CFG = {"projectOwner": "o", "projectNumber": 1}

    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        patcher = mock.patch.dict("os.environ", {"OLIVERCODE_HOME": home.name})
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_a_fresh_shared_copy_is_reused_without_a_gh_call(self):
        with mock.patch.object(bh, "fetch_items", return_value=[{"id": 1}]) as fetch:
            self.assertEqual(bh.load_items(self.CFG), [{"id": 1}])
            self.assertEqual(bh.load_items(self.CFG), [{"id": 1}])
            self.assertEqual(fetch.call_count, 1)

    def test_a_status_read_checks_the_budget_first(self):
        with mock.patch.object(bh, "run_gh") as gh, \
                mock.patch.object(bh.gh_budget, "points_refusal", return_value="GitHub has 100 GraphQL points left."):
            with self.assertRaises(SystemExit):
                bh.live_status_names({"fields": {"status": {"id": "F"}}})
            gh.assert_not_called()


class FixtureBoardConfig(unittest.TestCase):
    """A fixture config stands in for the owner's board, so these tests pass on a fork."""
    _fixtures = Path(__file__).resolve().parent / "fixtures"
    CONFIG = json.loads((_fixtures / "backlog-config.json").read_text(encoding="utf-8"))

    def test_a_config_without_a_qa_option_is_missing_that_lane(self):
        config = copy.deepcopy(self.CONFIG)
        del config["fields"]["status"]["options"]["QA"]
        self.assertEqual(["QA"], bh.missing_lanes(config))
