"""Test complete_story.py against fixtures and a fake gh runner. No network and no gh.
Run: python3 -m unittest discover -p "test_*.py"   (from this folder)
"""
import contextlib
import io
import json
import os
import re
import shutil
import tempfile
import subprocess
import sys
import unittest
import unittest.mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "tests"))
from _support import access, git, recorded_writes, scratch_repo  # noqa: E402  isolates git and the local config from the machine's
import complete_story as cs  # noqa: E402
from lib import gh_budget  # noqa: E402
import log_action  # noqa: E402

FIX = Path(__file__).parent / "fixtures"
BODY = str(FIX / "story-scenarios.body")

def writes(calls):
    """The calls that change something."""
    return [c for c in calls if "PATCH" in c or "mutation" in c or "-f body" in c]


REAL_ORIGIN = log_action.backlog_setup.origin_owner_name


def own_origin(case, origin=("o", "r")):
    """Every config's checkout reads as having ORIGIN, the repo the test configs name."""
    case.enterContext(unittest.mock.patch.object(log_action.backlog_setup, "origin_owner_name", return_value=origin))

def board_page(*cards):
    """One REST page of the board, each card as (story number, item id)."""
    repo = "https://api.github.com/repos/o/r"
    page = [{"node_id": i, "content": {"number": n, "repository_url": repo}} for n, i in cards]
    return "HTTP/2 200\n\n" + json.dumps(page)



class CompleteStory(unittest.TestCase):
    """complete_story.py closes a story on its builder entry and pushed commits, through a fake gh runner."""

    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.enterContext(unittest.mock.patch.dict(os.environ, {"OLIVERCODE_HOME": home.name}))
        own_origin(self)
        self.copy = Path(home.name) / "board-o-1.json"

    def test_an_empty_evidence_or_an_unreadable_config_exits_2_with_its_message(self):
        code, text, calls = self.run_it("no-builder.json", evidence="  ")
        self.assertEqual(2, code)
        self.assertIn("--evidence is empty", self.err.getvalue())
        err = io.StringIO()
        code = cs.main(["--story", "54", "--config", str(self.copy.parent / "missing.json"), "--evidence", "Run output:\nOK"],
                       runner=lambda args: self.fail(f"read {args} before the config"), out=io.StringIO(), err=err)
        self.assertEqual(2, code)
        self.assertIn("cannot read the config", err.getvalue())

    def test_a_failed_read_right_after_a_landed_entry_is_refused_not_raised(self):  # F218
        calls = []

        def fake_fetch(repo, story, runner):
            calls.append(story)
            if len(calls) > 1:
                raise RuntimeError("HTTP 500")
            return [], ""
        with unittest.mock.patch.object(cs, "fetch", side_effect=fake_fetch), \
             unittest.mock.patch.object(cs, "log_landed_builder", return_value=True):
            code, text, _ = self.run_it("no-builder.json")
        self.assertEqual(1, code, text)
        self.assertIn("cannot read #54", self.err.getvalue())

    def test_a_story_branch_with_a_commit_the_default_branch_lacks_is_unlanded(self):  # #1793
        with tempfile.TemporaryDirectory() as tmp:
            self.assertIn("not shown to be free", cs.unlanded(7, tmp))  # no repository, so nothing is shown
            scratch_repo(tmp, branch="main")
            git(tmp, "commit", "-q", "--allow-empty", "-m", "one")
            git(tmp, "update-ref", "refs/remotes/origin/main", "HEAD")
            self.assertIsNone(cs.unlanded(7, tmp))
            git(tmp, "branch", "story/7")
            for ref in ("refs/heads/story/7", "refs/remotes/origin/story/7"):
                with self.subTest(ref=ref):
                    git(tmp, "checkout", "-q", "--detach", "origin/main")
                    git(tmp, "commit", "-q", "--allow-empty", "-m", "two")
                    git(tmp, "update-ref", ref, "HEAD")
                    self.assertIn("not on origin/main", cs.unlanded(7, tmp))
                    git(tmp, "update-ref", "-d", ref)

    def run_it(self, comments, items="PVTI_1", extra=None, fail=None, failtext="HTTP 422: Validation Failed", pushed=lambda commit, root=None: None, live=None, subs=(), evidence="3 files, validate.sh exits 0", real=False, push=True, args=(), issue_state="open "):
        calls = []

        def runner(args):
            calls.append(args)
            if reply := access(args, push):
                return reply
            if fail and any(fail in a for a in args):
                return subprocess.CompletedProcess([], 1, "", failtext)
            text = ""
            if any("/sub_issues" in a for a in args):
                text = "\n".join(json.dumps({"number": n, "state": state, "state_reason": reason}) for n, state, reason in subs)
            elif "--slurp" in args:
                text = json.dumps([comments if isinstance(comments, list) else json.loads((FIX / comments).read_text())])
            elif ".body" in args:
                text = Path(BODY).read_text()
            elif any(a.startswith("repos/o/r/issues/54") and "--jq" in args for a in args):
                text = issue_state
            elif "-i" in args:
                text = board_page(*[(99, "PVTI_other"), (54, items)] if items else [])
            return subprocess.CompletedProcess([], 0, text, "")
        # A real text stream, as sys.stdout is from the command line.
        out = io.TextIOWrapper(io.BytesIO(), encoding="utf-8")
        cfg = tempfile.NamedTemporaryFile("w", suffix=".json", delete=False)
        cfg.write(json.dumps({"repoOwner": "o", "repoName": "r", "projectId": "PVT_x", "projectNumber": 1, "projectOwner": "o",
                              "fields": {"status": {"id": "F1", "options": {"Complete": "OPT_DONE"}}}, **(extra or {})}))
        cfg.close()
        self.addCleanup(os.unlink, cfg.name)
        self.err = io.StringIO()
        # `real` keeps the script's own gh runner, which counts its writes, and fakes only the process it starts
        faked = unittest.mock.patch.object(cs.subprocess, "run", lambda argv, **_: runner(argv[2:])) if real else contextlib.nullcontext()
        with faked:
            code = cs.main(["--story", "54", "--config", cfg.name, "--evidence", evidence, *args],
                           runner=cs.gh_api if real else runner, out=out, err=self.err, pushed=pushed, **({'live': live} if live else {}))
        out.flush()
        return code, out.buffer.getvalue().decode(), [" ".join(c) for c in calls]

    @staticmethod
    def entry(commit, who):
        return {"body": f"Agent action\n- Agent: b\n- Role: builder\n- Commit: {commit}\n- Result: built", "author_association": who}

    def test_a_clean_refusal_posts_its_reason_and_writes_nothing(self):
        olivercode = unittest.mock.patch.object(cs, "is_olivercode", lambda root: True)
        cases = (
            ("no builder entry", dict(comments="no-builder.json"), "has no builder entry"),
            ("outside builder entry (NONE)", dict(comments=[self.entry("abc1234", "NONE")]), "has no builder entry"),
            ("outside builder entry (CONTRIBUTOR)", dict(comments=[self.entry("abc1234", "CONTRIBUTOR")]), "has no builder entry"),
            ("cannot push", dict(comments="builder-only.json", push=False), "cannot push to o/r: point origin at your own repo"),
            ("gated with no run output", dict(comments="builder-only.json", extra={"closeGateFromIssue": 50}), "no run output"),
            ("unpushed commit", dict(comments="builder-only.json",
                                      pushed=lambda c, root=None: f"commit {c} is not on origin/main; push it first"), "not on origin/main"),
            ("the newest builder commit has not landed, past an older landed one", dict(
                comments=[self.entry("def1234", "OWNER"), self.entry("abc5678", "OWNER")],
                pushed=lambda c, root=None: "commit abc5678 is not on origin/main" if c == "abc5678" else None), "not on origin/main"),
            ("open sub-issue, with a builder entry", dict(comments="builder-only.json", subs=[(7, "closed", "completed"), (12, "open", None)],
                                                           evidence="Run output:\nOK"), "open sub-issue #12"),
            ("open sub-issue, no builder entry", dict(comments="no-builder.json", subs=[(7, "closed", "completed"), (12, "open", None)],
                                                       evidence="Run output:\nOK"), "open sub-issue #12"),
            ("epic with no sub-issue completed", dict(comments="no-builder.json", subs=[(8, "closed", "not_planned")],
                                                       evidence="#8 dropped.\nRun output:\nOK"), "no sub-issue closed as completed"),
            ("epic evidence does not name a dropped sub-issue", dict(comments="no-builder.json", subs=[(7, "closed", "completed"), (8, "closed", "not_planned")],
                                                                      evidence="#80 dropped.\nRun output:\nOK"), "does not name #8"),
            ("a failed run spanning lines is never proof", dict(comments="builder-only.json",
                                                                 evidence="Run output:\nRan 3 tests\nFAILED (failures=1)\nmore"), "`FAILED (failures=1)`"),
            ("a failed run on one line is never proof", dict(comments="builder-only.json", evidence="Run output: FAILED (failures=1)"), "`FAILED (failures=1)`"),
            ("not live yet", dict(comments="builder-only.json", live=lambda c, oc: ("the installed checkout lacks abc", None)), "the installed checkout lacks abc"),
        )
        for label, kwargs, said in cases:
            with self.subTest(label), (olivercode if "live" in kwargs else contextlib.nullcontext()):
                code, text, calls = self.run_it(**kwargs)
                self.assertEqual(1, code, text)
                self.assertIn(said, text)
                self.assertEqual([], writes(calls))

    def test_a_story_closes_past_an_older_builder_commit_that_never_landed(self):
        def abandoned(c, root=None):
            return f"commit {c} is not on origin/main" if c == "def1234" else None
        named = []

        def live(commits, oc):
            named.extend(commits)
            return None, "Live: ok."
        with unittest.mock.patch.object(cs, "is_olivercode", lambda root: True):
            code, text, calls = self.run_it(comments=[self.entry("def1234", "OWNER"), self.entry("abc5678", "OWNER")], pushed=abandoned, live=live)
        self.assertEqual(0, code, text)
        self.assertEqual(["abc5678"], named)
        self.assertTrue(any("Superseded (never landed): def1234." in c for c in calls), calls)
        with unittest.mock.patch.object(cs, "unlanded", lambda story, root: None):
            code, text, calls = self.run_it(comments=[self.entry("def1234", "OWNER")], args=("--report",), evidence="Run output:\nOK",
                                            pushed=lambda c, root=None: "never landed")
        self.assertEqual(0, code, text)
        self.assertTrue(any("Superseded (never landed): def1234." in c for c in calls), calls)

    def test_a_word_or_line_that_once_failed_does_not_block_a_later_clean_run(self):
        for evidence in ("FAILED (before the fix)\nRun output:\nOK", "Run output:\nOK\nthe old run said FAILED (failures=1)"):
            self.assertEqual(0, self.run_it("builder-only.json", evidence=evidence)[0], evidence)

    def test_a_read_or_write_refused_mid_close_reports_what_already_landed(self):
        for label, kwargs, said in (
            ("a failed sub-issue read refuses before any write", dict(fail="/sub_issues"), "cannot read #54"),
            ("a write that fails after the comment posted names what already landed", dict(fail="state=closed"), "already done: evidence comment posted"),
            ("a failed board read refuses before any write", dict(fail="projectsV2", items=None), "cannot find #54 on the board"),
        ):
            with self.subTest(label):
                code, _, _ = self.run_it("builder-only.json", **kwargs)
                self.assertEqual(1, code)
                self.assertIn(said, self.err.getvalue())
        code, _, _ = self.run_it("builder-only.json", fail="body=3", failtext="HTTP 403: You have exceeded a secondary rate limit")  # #2351
        self.assertEqual(1, code)
        self.assertTrue(gh_budget.blocked_until("rest"))  # the drain reads the hold and waits before it closes this story again

    def test_a_status_write_that_cannot_send_is_queued_or_the_card_already_settled(self):
        gh_budget.note_limit(resources=("graphql",), fetch=lambda: {})
        code, text, calls = self.run_it("builder-only.json")
        self.assertEqual(0, code)
        self.assertTrue(any("state=closed" in c for c in calls))
        self.assertIn("queued for the GraphQL reset", text)
        queued = (Path(os.environ["OLIVERCODE_HOME"]) / gh_budget.QUEUE).read_text()
        self.assertIn("OPT_DONE", queued)
        gh_budget.clear()

        code, text, calls = self.run_it("builder-only.json", fail="graphql", failtext="GraphQL: API rate limit exceeded")
        self.assertEqual(0, code)
        self.assertTrue(any("state=closed" in c for c in calls))
        self.assertIn("queued for the GraphQL reset", text)
        self.assertEqual(0, gh_budget.blocked_until("rest"))  # a GraphQL limit holds no REST write
        gh_budget.clear()

        code, text, calls = self.run_it("builder-only.json", fail="graphql", failtext="The item is archived and cannot be updated")
        self.assertEqual(0, code)
        self.assertTrue(any("state=closed" in c for c in calls))
        self.assertIn("already archived", text)

        code, text, calls = self.run_it("builder-only.json", items=None, issue_state="closed completed")
        self.assertEqual(0, code)
        self.assertIn("already closed", text)
        self.assertEqual([], writes(calls))

        code, text, calls = self.run_it("builder-only.json", items=None)  # no card yet: the issue closes and no card is written
        self.assertEqual(0, code, text)
        self.assertIn("no card was moved", text)
        self.assertTrue(any("state=closed" in c for c in calls), calls)
        self.assertFalse(any("mutation" in c for c in calls), calls)

    def test_a_builder_entry_by_any_of_the_own_people_closes_the_story(self):
        for who in ("OWNER", "MEMBER", "COLLABORATOR"):
            with self.subTest(who=who):
                code, text, calls = self.run_it([self.entry("abc1234", who)], extra={"closeGateFromIssue": 50}, evidence="Run output:\nOK")
                self.assertEqual(0, code, text)
                self.assertTrue(any("state=closed" in c for c in calls))

    def test_evidence_naming_a_fleet_repo_is_reworded_while_clean_evidence_posts_as_written(self):
        cases = (
            ("named", "Run output:\nOK\nSee zz-example-repo for details.\nAnd zz-example-repo again.", 2),
            ("clean", "Run output:\nOK", 0),
        )
        for label, evidence, want in cases:
            with self.subTest(label), unittest.mock.patch.object(cs.repo_name_guard, "fleet_names", return_value=["zz-example-repo"]):
                code, text, calls = self.run_it("builder-only.json", evidence=evidence)
                self.assertEqual(0, code, text)
                posted = next(c for c in calls if "-f body" in c)
                self.assertNotIn("zz-example-repo", posted)
                self.assertEqual(want, posted.count("another repo"))
                self.assertEqual(want > 0, "reworded" in text)

    def test_an_epic_with_a_completed_sub_issue_closes_without_a_builder_entry(self):
        subs = [(7, "closed", "completed"), (8, "closed", "not_planned"), (9, "closed", "duplicate")]
        code, text, calls = self.run_it("no-builder.json", subs=subs, evidence="#8 and #9 were dropped.", extra={"closeGateFromIssue": 1})
        self.assertEqual(0, code, text)
        self.assertTrue(any("state=closed" in c for c in calls))

    def test_a_live_checkout_proof_is_appended_before_the_close_posts(self):
        with unittest.mock.patch.object(cs, "is_olivercode", lambda root: True):
            code, _, calls = self.run_it("builder-only.json", live=lambda c, oc: (None, "Live: hook entry Stop wip_save.py is in settings.json."))
            self.assertEqual(0, code)
            self.assertTrue(any("Live: hook entry Stop wip_save.py" in c for c in calls))

    def test_only_the_own_peoples_commit_is_checked_and_named(self):  # #1631
        checked, named = [], []
        def live(commits, oc):
            named.extend(commits)
            return None, f"Live: installed checkout holds {', '.join(commits)}."
        with unittest.mock.patch.object(cs, "is_olivercode", lambda root: True):
            code, text, calls = self.run_it([self.entry("abc1234", "OWNER"), self.entry("def5678", "NONE")],
                                            pushed=lambda commit, root=None: checked.append(commit), live=live)
        self.assertEqual(code, 0, text)
        self.assertEqual((["abc1234"], ["abc1234"]), (checked, named))
        posted = next(c for c in calls if "-f body" in c)
        self.assertIn("abc1234", posted)
        self.assertNotIn("def5678", posted)

    def test_each_write_of_a_drains_close_is_recorded_in_its_share_whether_sent_or_queued(self):  # #1693
        home = os.environ["OLIVERCODE_HOME"]
        stamps = Path(home) / "gh-writes.json"
        with unittest.mock.patch.dict(os.environ, {gh_budget.LANE_ENV: "drain"}):
            self.assertEqual(0, self.run_it("builder-only.json", real=True)[0])
            self.assertEqual([int] * 3, [type(t) for t in recorded_writes(home)])  # comment, close, move and archive
            stamps.unlink()
            gh_budget.note_limit(resources=("graphql",), fetch=lambda: {})
            self.run_it("builder-only.json", real=True)
        gh_budget.clear()
        gh_budget.replay(run=lambda argv, cwd: subprocess.CompletedProcess(argv, 0, "", ""))
        self.assertEqual([int] * 3, [type(t) for t in recorded_writes(home)])  # the queued card write counts when replayed

    def test_a_broken_paged_read_falls_back_to_the_one_issue_graphql_lookup(self):
        # The REST read fails partway and never reaches story 54, so its card comes from GraphQL (#1304).
        def runner(args):
            calls.append(args)
            if "-i" in args:
                return subprocess.CompletedProcess([], 1, "", "unexpected end of JSON input")
            if "graphql" in args and any("projectItems" in a for a in args):
                nodes = [{"id": "PVTI_x", "project": {"number": 7}}, {"id": "PVTI_card", "project": {"number": 1}}] if found else []
                return subprocess.CompletedProcess([], 0, json.dumps({"data": {"repository": {"issue": {"projectItems": {"nodes": nodes}}}}}), "")
            return subprocess.CompletedProcess([], 0, "", "")
        cfg = {"repoOwner": "o", "repoName": "r", "projectNumber": 1, "projectOwner": "o"}
        calls, found = [], True
        self.assertEqual("PVTI_card", cs.item_id(cfg, 54, runner))
        calls, found = [], False
        self.assertIsNone(cs.item_id(cfg, 54, runner))

    def test_only_this_owners_card_is_found_when_another_owner_has_the_same_repo_name(self):
        cfg = {"repoOwner": "o", "repoName": "r", "projectNumber": 1, "projectOwner": "o"}
        items = [{"id": "OTHER", "content": {"number": 54, "repository": "x/r"}}, {"id": "MINE", "content": {"number": 54, "repository": "o/r"}}]
        with unittest.mock.patch.object(cs.board_rest, "project_items", return_value=items):
            self.assertEqual("MINE", cs.item_id(cfg, 54, lambda a: None))
        with unittest.mock.patch.object(cs.board_rest, "project_items", return_value=items[:1]), \
                unittest.mock.patch.object(cs, "call", return_value='{"data": {}}'):
            self.assertIsNone(cs.item_id(cfg, 54, lambda a: None), "the other owner's card alone is no match")


class CloseRepoNameGuard(unittest.TestCase):
    """close() refuses evidence naming another repo the same way log_action refuses a comment, in any repo (#2905)."""

    CFG = {"repoOwner": "o", "repoName": "r", "fields": {"status": {"id": "F1", "options": {"Complete": "OPT_DONE"}}}}

    def test_evidence_naming_another_repo_is_refused_in_any_repo_before_any_write(self):
        err = io.StringIO()
        with unittest.mock.patch.object(cs.log_action, "name_refusal", return_value="this text names another repo on line 1.") as refusal:
            code = cs.close(self.CFG, 54, "#54", "evidence", lambda a: self.fail(f"called gh with {a}"), io.StringIO(), err)
        self.assertEqual((1, True), (code, "another repo" in err.getvalue()))
        self.assertEqual(("evidence\n\nClosed by complete_story.py.", "o/r"), refusal.call_args.args)  # o/r is not olivercode, yet the rule still runs


class CloseEpics(unittest.TestCase):
    """Each finished epic closes itself, after a story close and in the daily job, through a fake gh runner (#1713)."""

    CFG = {"repoOwner": "o", "repoName": "r", "projectId": "PVT_x", "projectNumber": 1, "projectOwner": "o",
           "fields": {"status": {"id": "F1", "options": {"Complete": "OPT_DONE"}}}}

    def setUp(self):
        self.home = Path(tempfile.mkdtemp()).resolve()  # OC_ROOT is a resolved path too
        self.addCleanup(shutil.rmtree, self.home, True)
        self.enterContext(unittest.mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(self.home)}))
        self.issues, self.subs, self.comments, self.calls, self.refuse, self.stage0 = {}, {}, {}, [], None, None
        self.push = True
        own_origin(self)

    def issue(self, number, subs=(), body="Work type: Epic.", who="OWNER", labels=()):
        """An open issue. `subs` holds (number, close reason) pairs, and a reason of "open" is an open sub-issue."""
        self.issues[number] = {"number": number, "body": body, "author_association": who, "labels": [{"name": n} for n in labels]}
        self.subs[number] = list(subs)

    def runner(self, args):
        self.calls.append(" ".join(args))
        if self.refuse and self.refuse in self.calls[-1]:
            return subprocess.CompletedProcess([], 1, "", "HTTP 403:\nrefused")
        if reply := access(args, self.push):
            return reply
        path = next((a for a in args if a.startswith("repos/")), "")
        found = re.search(r"issues/(\d+)", path)
        number, rows = int(found.group(1)) if found else 0, []
        if "issues?state=open" in path:
            for n, issue in self.issues.items():
                done = sum(reason != "open" for _, reason in self.subs[n])
                rows.append({**issue, "sub_issues_summary": {"total": len(self.subs[n]), "completed": done}})
        elif "/sub_issues" in path:
            rows = [{"number": n, "title": f"Stage 0 of #{number}: x" if n == self.stage0 else "x", "state": "open" if reason == "open" else "closed",
                     "state_reason": None if reason == "open" else reason} for n, reason in self.subs[number]]
        elif "--slurp" in args:
            return subprocess.CompletedProcess([], 0, json.dumps([self.comments.get(number, [])]), "")
        elif ".body" in args:
            return subprocess.CompletedProcess([], 0, self.issues.get(number, {}).get("body", ""), "")
        elif "-i" in args:
            text = board_page(*((n, f"PVTI_{n}") for n in self.subs))
            return subprocess.CompletedProcess([], 0, text, "")
        elif "state=closed" in args:
            self.issues.pop(number, None)  # a closed issue leaves the open list, and its parent counts it as closed
            for pairs in self.subs.values():
                pairs[:] = [(n, "completed" if n == number else reason) for n, reason in pairs]
        return subprocess.CompletedProcess([], 0, "\n".join(json.dumps(r) for r in rows), "")

    def check(self, **kwargs):
        out, err = io.StringIO(), io.StringIO()
        closed = cs.close_epics(self.CFG, self.home, runner=self.runner, out=out, err=err, **kwargs)
        return closed, out.getvalue(), err.getvalue()

    def posted(self):
        return [c for c in self.calls if "-f body=" in c]

    def writes(self):
        return writes(self.calls)

    def close_story(self, number):
        cfg = self.home / "docs" / "backlog-config.json"
        cfg.parent.mkdir(exist_ok=True)
        cfg.write_text(json.dumps(self.CFG))
        self.comments[number] = [CompleteStory.entry("abc1234", "OWNER")]
        out, err = io.StringIO(), io.StringIO()
        code = cs.main(["--story", str(number), "--config", str(cfg), "--evidence", "done"], runner=self.runner, out=out, err=err,
                       pushed=lambda commit, root=None: None)
        return code, out.getvalue(), err.getvalue()

    def test_an_access_or_origin_refusal_closes_no_epic(self):  # #1744
        self.issue(5, [(7, "completed")])
        self.issue(6, [(8, "completed")])
        self.push = False
        closed, _, err = self.check()
        self.assertEqual(([], []), (closed, self.writes()), err)
        self.assertIn("point origin at your own repo", err)

        self.issues, self.subs, self.push = {}, {}, True
        self.issue(5, [(7, "completed")])
        with unittest.mock.patch.object(log_action.backlog_setup, "origin_owner_name", return_value=("me", "r")):
            self.assertIn("origin is me/r, not o/r", self.check()[2])
        failed = self.runner
        self.runner = lambda args: subprocess.CompletedProcess(args, 1, "", "HTTP 502") if access(args) else failed(args)
        self.assertIn("could not be read: HTTP 502", self.check()[2])
        self.assertEqual([], self.writes())

        self.issues, self.subs, self.runner, self.calls = {}, {}, failed, []
        self.check()
        self.assertNotIn("repos/o/r", self.calls)  # nothing to write, so nothing is read
        self.issue(5, [(54, "open"), (7, "completed")])
        self.issue(54, body="Epic: #5")
        self.assertEqual(0, self.close_story(54)[0])
        self.assertEqual(1, self.calls.count("repos/o/r"))  # the access read is shared by the story close and the epic sweep
        self.assertEqual(2, len(self.posted()))

    def test_the_last_sub_story_closing_through_the_script_closes_the_epic_and_calls_no_model(self):
        self.issue(5, [(54, "open"), (7, "completed")])
        self.issue(54, body="Epic: #5")
        no_process = AssertionError("no process, so no model")
        with unittest.mock.patch.object(subprocess, "Popen", side_effect=no_process), \
                unittest.mock.patch.object(cs.placement, "sweep", return_value=[]):  # git only
            code, out, err = self.close_story(54)
        self.assertEqual((0, ""), (code, err), out)
        self.assertIn("o/r#5 is Complete, commented, closed and archived", out)
        comment = self.posted()[-1]
        for wanted in ("- #54: closed as completed", "- #7: closed as completed", cs.CLOSE_MARKER):
            self.assertIn(wanted, comment)

    def test_which_parents_close_as_epics_and_which_are_left_to_a_person(self):
        self.issue(5, [(7, "completed")], body="the goal", labels=["Epic"])
        closed, out, err = self.check()
        self.assertEqual(([5], ""), (closed, err), out)
        self.assertIn("- #7: closed as completed", self.posted()[0])

        self.issues, self.subs, self.calls = {}, {}, []
        done = [(7, "completed")]
        self.issue(1, done, body="Work type: Story.")
        self.issue(2, done, who="NONE")
        self.issue(3, done, labels=["owner-action"])
        self.assertEqual([], self.check()[0])
        self.assertEqual(1, len(self.calls), self.calls)  # the one read of the open issues

        self.issues, self.subs, self.calls = {}, {}, []
        self.issue(3, [(7, "completed")])
        self.issue(30, body="Epic: o/other#3")
        self.assertEqual([3], self.check()[0])

        self.issues, self.subs, self.calls = {}, {}, []
        self.issue(1, [(2, "open")])
        self.issue(2, [(7, "completed")], body="Work type: Epic.\nEpic: #1")
        self.assertEqual([2, 1], self.check()[0])
        self.assertEqual(1, sum("issues?state=open" in c for c in self.calls))

    def test_dropped_sub_stories_are_named_or_the_epic_stays_open_with_a_reason(self):
        self.issue(5, [(7, "completed"), (8, "not_planned"), (9, "duplicate"), (10, None)])
        self.assertEqual([5], self.check()[0])
        for wanted in ("- #8: closed as not planned", "- #9: closed as duplicate", "- #10: closed with no reason given"):
            self.assertIn(wanted, self.posted()[0])

        self.issues, self.subs, self.calls = {}, {}, []
        self.issue(5, [(8, "not_planned"), (9, "duplicate")])
        self.issue(6, [(7, "completed")])  # its close starts a second pass, which says nothing again
        closed, _, err = self.check()
        self.assertEqual([6], closed)
        self.assertEqual("complete_story: o/r#5 stays open: no sub-issue closed as completed\n", err)

    def test_a_sub_issue_of_another_repo_is_not_named_as_one_of_this_repo(self):
        text = cs.epic_evidence("o/r", [{"number": 3, "state_reason": "completed", "repository_url": "https://api.github.com/repos/o/other"},
                                        {"number": 4, "state_reason": "completed", "repository_url": "https://api.github.com/repos/o/r"}])
        self.assertIn("- #3 of another repo: closed", text)
        self.assertIn("- #4: closed", text)

    def test_an_epic_whose_only_closed_sub_issue_is_a_stage_0_stays_open(self):
        self.stage0 = 7
        self.issue(5, [(7, "completed")])
        self.assertEqual(([], ""), self.check()[::2])
        self.assertEqual([], self.writes())
        self.issue(5, [(7, "completed"), (8, "completed")])
        self.assertEqual([5], self.check()[0])

    def test_an_unfinished_epic_stays_open(self):
        self.issue(1)
        self.issue(2, [(7, "completed"), (8, "open")])
        self.issue(3, [(7, "completed")])
        self.issue(30, body="Work type: Story.\nEpic: #3")
        self.issue(4, [(7, "completed")])
        self.issue(40, body="**Epic:** o/r#4", who="NONE")
        self.assertEqual([], self.check()[0])
        self.assertEqual([], self.writes())

    def test_an_epic_with_a_builder_entry_keeps_the_pushed_and_live_checks(self):
        self.issue(5, [(7, "completed")])
        self.comments[5] = [CompleteStory.entry("abc1234", "OWNER")]
        closed, _, err = self.check(pushed=lambda commit, root=None: f"commit {commit} is not on origin/main")
        self.assertEqual([], closed)
        self.assertIn("o/r#5 not completed: commit abc1234 is not on origin/main", err)
        with unittest.mock.patch.object(cs, "is_olivercode", lambda root: True):
            closed, _, err = self.check(pushed=lambda commit, root=None: None, live=lambda *a: ("the installed checkout lacks abc", None))
            self.assertEqual([], closed)
            self.assertIn("the installed checkout lacks abc", err)
            closed = self.check(pushed=lambda commit, root=None: None, live=lambda *a: (None, "Live: proof."))[0]
        self.assertEqual([5], closed)
        self.assertIn("Live: proof.", self.posted()[0])

    def test_a_refused_read_or_write_leaves_the_story_closed_names_it_in_one_line_and_is_tried_again(self):
        for fail in ("issues?state=open", "issues/5/sub_issues", "repos/o/r/issues/5/comments", "repos/o/r/issues/5 --jq .body",
                     "issues/5/comments -f", "PATCH repos/o/r/issues/5 "):
            with self.subTest(fail=fail):
                self.issues, self.subs = {}, {}
                self.issue(5, [(54, "open")])
                self.issue(54, body="Epic: #5")
                self.refuse = fail
                code, out, err = self.close_story(54)
                self.assertEqual(0, code, out)
                self.assertIn("#54 is Complete", out)
                self.assertIn("HTTP 403: refused", err)
                self.assertIn(5, self.issues)
                self.refuse = None
                self.assertEqual([5], self.check()[0])

    def test_a_refused_card_write_after_the_epic_closed_is_queued_to_run_again(self):
        self.issue(5, [(7, "completed")])
        self.refuse = "updateProjectV2ItemFieldValue"
        closed, _, err = self.check()
        self.assertEqual([5], closed)  # the close counts, so the drain reports no refusal
        self.assertEqual(1, len(err.splitlines()), err)
        queued = (self.home / "gh-queue.jsonl").read_text()
        self.assertIn("updateProjectV2ItemFieldValue", queued)
        self.assertIn("archiveProjectV2Item", queued)

    def test_the_daily_fix_run_checks_each_repo_whose_config_names_its_origin_and_no_users_olivercode_checkout(self):
        from lib import maintain
        def repo(name, slug, origin=None):
            path = self.home / name
            (path / "docs").mkdir(parents=True)
            (path / "docs" / "backlog-config.json").write_text(json.dumps({**self.CFG, "repoName": slug}))
            subprocess.run(["git", "init", "-q", str(path)], check=True)
            subprocess.run(["git", "-C", str(path), "remote", "add", "origin", f"https://github.com/o/{origin or slug}.git"], check=True)
            return path
        engine, mine = repo("engine", "engine"), repo("mine", "r")
        fork, private = repo("fork", "theirs", origin="fork"), repo("private", "private")
        self.issue(5, [(7, "completed")])
        settings = self.home / "local.json"

        def daily(saved='{"dailyRepoChanges": true}'):
            settings.write_text(saved)
            self.calls.clear()
            with unittest.mock.patch.dict(os.environ, {"OLIVERCODE_LOCAL_CONFIG": str(settings)}), \
                    unittest.mock.patch.object(maintain, "OC_ROOT", engine), unittest.mock.patch.object(maintain.intake, "OC_ROOT", engine), \
                    unittest.mock.patch.object(maintain.repo_state, "fleet_repos", return_value=[mine, fork]), \
                    unittest.mock.patch.object(maintain.repo_repair, "adopted", return_value=[mine, private]), \
                    unittest.mock.patch.object(log_action.backlog_setup, "origin_owner_name", REAL_ORIGIN), \
                    unittest.mock.patch.object(cs, "gh_api", self.runner), unittest.mock.patch("sys.stdout", io.StringIO()):
                self.assertEqual([], maintain.check_epics(unittest.mock.Mock(), True))
            return [c.split("repos/")[1].split("/issues")[0] for c in self.calls if "issues?state=open" in c]

        self.assertEqual(["o/r", "o/private"], daily())
        self.issue(5, [(7, "completed")])
        self.assertEqual(["o/engine", "o/r", "o/private"], daily(saved='{"dailyRepoChanges": true, "engineBranch": "staging"}'))
        self.assertEqual(["o/r", "o/private"], daily(saved="{}"))  # the setting is off by default and epics still close (#2135)


class MeasureReadback(unittest.TestCase):
    """A closed story's Measure line is read back after its window: posted once and marked, or retried while unread (#3369)."""

    CFG = {"repoOwner": "o", "repoName": "r"}

    def setUp(self):  # a second sandbox-exec cannot nest inside a sealed run; the seal still drops the secrets
        self.enterContext(unittest.mock.patch.dict(os.environ, {"OLIVERCODE_SEALED": "1"}))

    def test_measure_line_reads_each_source_and_none_with_no_line(self):
        self.assertEqual(("command", "echo 12", 10.0, "2026-01-01"),
                         cs.measure_line("Measure: command `echo 12` >= 10 by 2026-01-01"))
        self.assertEqual(("file", "docs/metric.txt", 5.0, "2026-02-02"),
                         cs.measure_line("Measure: file docs/metric.txt >= 5 by 2026-02-02"))
        self.assertIsNone(cs.measure_line("no measure line here"))

    def search_runner(self, due, comments):
        """A fake gh runner: `due` is {number, body, author_association} rows for the search read, `comments` is
        {number: [body, ...]} of its own people."""
        def run(args):
            path = " ".join(args)
            if "search/issues" in path:
                return subprocess.CompletedProcess(args, 0, "\n".join(json.dumps(row) for row in due), "")
            if "--slurp" in args:
                number = int(re.search(r"issues/(\d+)/comments", path).group(1))
                page = [{"body": b, "author_association": "OWNER"} for b in comments.get(number, [])]
                return subprocess.CompletedProcess(args, 0, json.dumps([page]), "")
            return subprocess.CompletedProcess(args, 0, "", "")
        return run

    def test_readback_due_skips_a_window_not_yet_passed_and_one_already_marked(self):
        due = [{"number": 5, "body": "Measure: command `echo 12` >= 10 by 2026-01-01", "author_association": "OWNER"},
               {"number": 6, "body": "Measure: command `echo 12` >= 10 by 2026-01-01", "author_association": "OWNER"},
               {"number": 7, "body": "Measure: command `echo 12` >= 10 by 2099-01-01", "author_association": "OWNER"},
               {"number": 9, "body": "Measure: command `echo 1` >= 10 by 2026-01-01", "author_association": "OWNER"}]
        comments = {6: ["Measure readback: met."]}
        found = cs.readback_due("o/r", self.search_runner(due, comments), ["echo 12"], today="2026-06-01")
        self.assertEqual([5], [n for n, _ in found])

    def test_read_source_runs_a_command_without_the_owners_secrets(self):
        with unittest.mock.patch.dict(os.environ, {"GH_TOKEN": "s3cret", "MY_API_KEY": "s3cret"}):
            self.assertEqual(12.0, cs.read_source("command", "echo 12", "."))
            self.assertEqual(7.0, cs.read_source("command", 'test -z "$MY_API_KEY" && test "$GH_TOKEN" != s3cret && echo 7', "."))

    def test_readback_due_skips_an_issue_an_outsider_closed(self):
        """#3369: a self-closed issue with a crafted Measure line never reaches `readback`'s shell command, matching
        close_epics's own own_people gate (log_action.own_people, OWN_PEOPLE)."""
        due = [{"number": 8, "body": "Measure: command `touch /tmp/pwned` >= 0 by 2026-01-01", "author_association": "NONE"}]
        found = cs.readback_due("o/r", self.search_runner(due, {}), ["touch /tmp/pwned"], today="2026-06-01")
        self.assertEqual([], found)

    def post(self, args):
        """The posted comments from calls carrying `-f body=...`."""
        self.posted = getattr(self, "posted", [])
        if any(a.startswith("body=") for a in args):
            self.posted.append(next(a for a in args if a.startswith("body="))[len("body="):])
        return subprocess.CompletedProcess(args, 0, "", "")

    def test_a_met_result_posts_the_value_and_marks_met(self):
        body = "Measure: command `echo 12` >= 10 by 2026-01-01"
        self.assertEqual("met", cs.readback(self.CFG, 5, body, ".", self.post))
        self.assertIn("Measure readback: met.", self.posted[0])
        self.assertIn("read 12", self.posted[0])

    def test_a_missed_result_posts_the_value_and_marks_missed(self):
        body = "Measure: command `echo 5` >= 10 by 2026-01-01"
        self.assertEqual("missed", cs.readback(self.CFG, 5, body, ".", self.post))
        self.assertIn("Measure readback: missed.", self.posted[0])

    def test_an_unreadable_source_posts_a_retry_note_and_marks_neither(self):
        body = "Measure: command `exit 1` >= 10 by 2026-01-01"
        self.assertEqual("unread", cs.readback(self.CFG, 5, body, ".", self.post))
        self.assertIn("could not be read", self.posted[0])
        self.assertNotIn("Measure readback:", self.posted[0])
        posts = []
        run = self.search_runner([], {5: [self.posted[0]]})
        self.assertEqual("unread", cs.readback(self.CFG, 5, body, ".", lambda a: (posts.append(a), run(a))[1]))
        self.assertFalse([a for a in posts if any(x.startswith("body=") for x in a)])


class LogLandedBuilder(unittest.TestCase):
    """#2029: a story whose commit already names it on the landing branch gets its builder entry from the close."""

    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.enterContext(unittest.mock.patch.dict(os.environ, {"OLIVERCODE_HOME": home.name}))

    def make_repo(self, subject, files=()):
        root = scratch_repo(Path(tempfile.mkdtemp()), branch="main")
        self.addCleanup(shutil.rmtree, root, True)
        for name in files:
            (root / name).write_text("x", encoding="utf-8")
        if files:
            git(root, "add", *files)
        git(root, "commit", "--allow-empty", "-qm", subject)
        git(root, "update-ref", "refs/remotes/origin/main", "HEAD")
        git(root, "remote", "add", "origin", "https://github.com/o/r.git")
        (root / "docs").mkdir()
        (root / "docs" / "backlog-config.json").write_text('{"repoOwner": "o", "repoName": "r"}', encoding="utf-8")
        return root

    def log_landed(self, root):
        """(ok, the comment body posted) for a close on `root` that names story 7 on the landing branch."""
        seen = []
        def runner(args):
            seen.append(args)
            return subprocess.CompletedProcess(args, 0, '{"permissions": {"push": true}}' if args == ["repos/o/r"] else "https://x/1", "")
        with unittest.mock.patch.object(cs.agent_loop, "default_branch", return_value="main"):
            ok = cs.log_landed_builder(7, root, root / "docs" / "backlog-config.json", runner)
        return ok, (seen[-1][-3] if seen else "")

    def test_a_commit_that_names_the_story_writes_the_entry_with_its_file_count(self):
        root = self.make_repo("Do the thing (#7)", files=("a.py", "b.py", "c.py"))  # run from any folder: the commit is read in the config's checkout
        ok, body = self.log_landed(root)
        self.assertTrue(ok)
        self.assertIn("- Role: builder", body)
        self.assertIn("- Files changed: 3", body)

    def test_a_mention_in_the_commit_body_refuses(self):
        root = self.make_repo("Do another thing (#8)\n\nFollows (#7) closely")
        with unittest.mock.patch.object(cs.agent_loop, "default_branch", return_value="main"):
            self.assertFalse(cs.log_landed_builder(7, root, root / "docs" / "backlog-config.json", lambda a: self.fail(f"posted {a}")))

    def test_no_commit_that_names_the_story_refuses(self):
        root = self.make_repo("Do another thing (#8)")
        with unittest.mock.patch.object(cs.agent_loop, "default_branch", return_value="main"):
            self.assertFalse(cs.log_landed_builder(7, root, root / "docs" / "backlog-config.json", lambda a: self.fail(f"posted {a}")))
