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
import unittest
import unittest.mock
from pathlib import Path

# A machine's global git settings, such as a global core.hooksPath, must not reach the temp repos these tests commit in.
# OLIVERCODE_LOCAL_CONFIG keeps a test from reading the machine's real olivercode.local.json (log_action reads engineBranch from it).
os.environ.update({"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1", "OLIVERCODE_LOCAL_CONFIG": os.devnull})

import complete_story as cs  # noqa: E402
import log_action  # noqa: E402

FIX = Path(__file__).parent / "fixtures"
BODY = str(FIX / "story-scenarios.body")


REAL_ORIGIN = log_action.backlog_setup.origin_owner_name


def access(args, push=True):
    """The reply to the read of the account's push access (#1744), or None for any other call."""
    if len(args) == 1 and re.fullmatch(r"repos/[^/]+/[^/]+", args[0]):
        return subprocess.CompletedProcess(args, 0, json.dumps({"permissions": {"push": push}}), "")
    return None


def own_origin(case, origin=("o", "r")):
    """Every config's checkout reads as having ORIGIN, the repo the test configs name."""
    case.enterContext(unittest.mock.patch.object(log_action.backlog_setup, "origin_owner_name", return_value=origin))


def remote_and_work(tmp, branch):
    """A bare remote whose default branch is BRANCH and a clone of it; returns the clone's path and a git runner."""
    env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t" + chr(64) + "t.test",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t" + chr(64) + "t.test"}
    def git(*a, cwd=tmp):
        return subprocess.run(["git", "-C", cwd, *a], capture_output=True, text=True, env=env, check=True).stdout.strip()
    remote, work = os.path.join(tmp, "remote"), os.path.join(tmp, "work")
    subprocess.run(["git", "init", "-q", "--bare", "-b", branch, remote], check=True)
    subprocess.run(["git", "clone", "-q", remote, work], check=True, capture_output=True, env=env)
    return work, git


class CompleteStory(unittest.TestCase):
    """complete_story.py closes a story on its builder entry and pushed commits, through a fake gh runner."""

    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.enterContext(unittest.mock.patch.dict(os.environ, {"OLIVERCODE_HOME": home.name}))
        own_origin(self)
        self.copy = Path(home.name) / "board-o-1.json"

    def test_a_completed_story_drops_the_shared_board_copy(self):
        self.copy.write_text("[]")
        self.run_it("builder-only.json")
        self.assertFalse(self.copy.exists())
        self.copy.write_text("[]")
        self.run_it("no-builder.json")  # nothing was written, so the copy stays
        self.assertTrue(self.copy.exists())

    def test_an_empty_evidence_or_an_unreadable_config_exits_2_with_its_message(self):
        code, text, calls = self.run_it("no-builder.json", evidence="  ")
        self.assertEqual((2, []), (code, calls))
        self.assertIn("--evidence is empty", self.err.getvalue())
        err = io.StringIO()
        code = cs.main(["--story", "54", "--config", str(self.copy.parent / "missing.json"), "--evidence", "Run output:\nOK"],
                       runner=lambda args: self.fail(f"read {args} before the config"), out=io.StringIO(), err=err)
        self.assertEqual(2, code)
        self.assertIn("cannot read the config", err.getvalue())

    def test_a_landed_builder_gets_its_entry_from_the_close_and_the_close_follows(self):  # #2029
        comments, logged = [], []

        def write_entry(story, root, config):
            logged.append(story)
            comments.append(self.entry("abc1234", "OWNER"))
            return True
        with unittest.mock.patch.object(cs, "log_landed_builder", side_effect=write_entry):
            code, text, calls = self.run_it(comments)
        self.assertEqual((0, [54]), (code, logged), text)
        self.assertTrue(any("state=closed" in c for c in calls))

    def test_a_report_closes_with_no_builder_entry_and_only_with_run_output_and_no_unlanded_commit(self):  # #1793
        for held, evidence, code, said in ((None, "Run output:\nOK", 0, "closed"), (None, "all met", 1, "no run output"),
                                           ("branch story/54 holds a commit", "Run output:\nOK", 1, "holds a commit")):
            with self.subTest(held=held, evidence=evidence), unittest.mock.patch.object(cs, "unlanded", return_value=held):
                got, text, calls = self.run_it("no-builder.json", evidence=evidence, args=["--report"])
                self.assertEqual(code, got, text)
                self.assertIn(said, text)
                self.assertEqual(code == 0, any("state=closed" in c for c in calls))

    def test_a_story_branch_with_a_commit_the_default_branch_lacks_is_unlanded(self):  # #1793
        with tempfile.TemporaryDirectory() as tmp:
            def git(*a):
                subprocess.run(["git", "-C", tmp, "-c", "user.name=t", "-c", "user.email=t" + chr(64) + "t.test", *a], capture_output=True, check=True)
            self.assertIn("not shown to be free", cs.unlanded(7, tmp))  # no repository, so nothing is shown
            git("init", "-q", "-b", "main")
            git("commit", "-q", "--allow-empty", "-m", "one")
            git("update-ref", "refs/remotes/origin/main", "HEAD")
            self.assertIsNone(cs.unlanded(7, tmp))
            git("branch", "story/7")
            self.assertIsNone(cs.unlanded(7, tmp))
            for ref in ("refs/heads/story/7", "refs/remotes/origin/story/7"):
                with self.subTest(ref=ref):
                    git("checkout", "-q", "--detach", "origin/main")
                    git("commit", "-q", "--allow-empty", "-m", "two")
                    git("update-ref", ref, "HEAD")
                    self.assertIn("not on origin/main", cs.unlanded(7, tmp))
                    git("update-ref", "-d", ref)

    def run_it(self, comments, items="PVTI_1", extra=None, fail=None, failtext="HTTP 422: Validation Failed", pushed=lambda commit, root=None: None, live=None, root_marker=False, subs=(), evidence="3 files, validate.sh exits 0", real=False, push=True, args=()):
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
            elif any("projectsV2" in a for a in args):
                text = "\n".join(json.dumps(r) for r in (
                    [{"number": 99, "id": "PVTI_other", "repo": ""}, {"number": 54, "id": items, "repo": "https://api.github.com/repos/o/r"}]
                    if items else []))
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

    def test_an_outside_builder_entry_is_refused_and_nothing_changes(self):  # #1631
        for who in ("NONE", "CONTRIBUTOR", None):  # a bot's comment carries one of these too
            code, text, calls = self.run_it([self.entry("abc1234", who)], pushed=lambda commit, root=None: self.fail(f"{commit} is an outside commit"))
            self.assertEqual(code, 1, who)
            self.assertIn("has no builder entry", text)
            self.assertEqual([], [c for c in calls if "PATCH" in c or "mutation" in c or "-f body" in c])

    def test_only_the_own_peoples_commit_is_checked_and_named(self):  # #1631
        checked, named = [], []
        def live(commits, oc, root):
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

    def test_a_builder_entry_by_each_of_the_own_people_closes_the_story_with_its_run_output(self):  # #1631
        for who in ("OWNER", "MEMBER", "COLLABORATOR"):
            code, text, calls = self.run_it([self.entry("abc1234", who)], extra={"closeGateFromIssue": 50}, evidence="Run output:\nOK")
            self.assertEqual(code, 0, text)
            self.assertTrue(any("state=closed" in c for c in calls), who)

    def test_a_held_graphql_share_still_comments_and_closes_and_queues_the_status(self):
        import gh_budget
        gh_budget.note_limit(resources=("graphql",), fetch=lambda: {})
        code, text, calls = self.run_it("builder-only.json")
        self.assertEqual(code, 0)
        joined = "\n".join(calls)
        self.assertIn("state=closed", joined)
        self.assertIn("-f body=3 files", joined)
        self.assertNotIn("graphql", joined)  # no GraphQL call is made while it is held
        self.assertIn("queued for the GraphQL reset", text)
        queued = (Path(os.environ["OLIVERCODE_HOME"]) / gh_budget.QUEUE).read_text()
        self.assertIn("updateProjectV2ItemFieldValue", queued)
        self.assertIn("OPT_DONE", queued)

    def test_a_held_graphql_share_queues_the_archive_after_the_status_move(self):
        import gh_budget
        gh_budget.note_limit(resources=("graphql",), fetch=lambda: {})
        self.run_it("builder-only.json")
        rows = (Path(os.environ["OLIVERCODE_HOME"]) / gh_budget.QUEUE).read_text().splitlines()
        self.assertEqual(2, len(rows))
        self.assertIn("updateProjectV2ItemFieldValue", rows[0])
        self.assertIn("archiveProjectV2Item", rows[1])

    def test_each_write_of_a_drains_close_is_recorded_in_its_share_whether_sent_or_queued(self):  # #1693
        import gh_budget
        stamps = Path(os.environ["OLIVERCODE_HOME"]) / "gh-writes.json"
        with unittest.mock.patch.dict(os.environ, {gh_budget.LANE_ENV: "drain"}):
            self.assertEqual(0, self.run_it("builder-only.json", real=True)[0])
            self.assertEqual([int] * 4, [type(t) for t in json.loads(stamps.read_text())])  # comment, close, move, archive
            stamps.unlink()
            gh_budget.note_limit(resources=("graphql",), fetch=lambda: {})
            self.run_it("builder-only.json", real=True)
        gh_budget.clear()
        gh_budget.replay(run=lambda argv, cwd: subprocess.CompletedProcess(argv, 0, "", ""))
        self.assertEqual([int] * 4, [type(t) for t in json.loads(stamps.read_text())])  # the move and archive count when replayed

    def test_a_story_in_a_repo_the_account_cannot_push_to_gets_no_comment_and_stays_open(self):  # #1744
        code, text, calls = self.run_it("builder-only.json", push=False)
        self.assertEqual(1, code)
        self.assertIn("#54 not completed: this account cannot push to o/r: point origin at your own repo", text)
        self.assertEqual([], [c for c in calls if "-f body" in c or "PATCH" in c or "mutation" in c])

    def test_the_evidence_comment_ends_with_the_close_mark_the_sweep_reads(self):
        code, _, calls = self.run_it("builder-only.json")
        self.assertEqual(code, 0)
        self.assertIn("3 files, validate.sh exits 0\n\nClosed by complete_story.py.", "\n".join(calls).replace("-f body=", ""))

    def test_a_gated_story_with_no_run_output_is_refused_and_one_with_it_closes(self):
        code, text, calls = self.run_it("builder-only.json", extra={"closeGateFromIssue": 50})
        self.assertEqual(code, 1)
        self.assertIn("no run output", text)
        self.assertFalse([c for c in calls if "state=closed" in c])
        code, _, calls = self.run_it("builder-only.json", extra={"closeGateFromIssue": 60})  # story 54 is below the gate
        self.assertEqual(code, 0)

    def test_a_graphql_limit_hit_on_the_status_write_queues_it_after_the_close(self):
        import gh_budget
        code, text, calls = self.run_it("builder-only.json", fail="graphql", failtext="GraphQL: API rate limit exceeded")
        self.assertEqual(code, 0)
        self.assertTrue(any("state=closed" in c for c in calls))
        self.assertIn("queued for the GraphQL reset", text)
        self.assertTrue((Path(os.environ["OLIVERCODE_HOME"]) / gh_budget.QUEUE).read_text().strip())

    def test_a_story_whose_commit_is_not_on_origin_main_is_refused_and_nothing_is_written(self):
        code, text, calls = self.run_it("builder-only.json", pushed=lambda commit, root=None: f"commit {commit} is not on origin/main; push it first: git push origin HEAD:main")
        self.assertEqual(code, 1)
        self.assertIn("not on origin/main", text)
        self.assertEqual([], [c for c in calls if "PATCH" in c or "mutation" in c or "-f body" in c])

    def test_commit_pushed_reads_the_remote_branches_that_contain_the_commit(self):
        with tempfile.TemporaryDirectory() as tmp:
            work, git = remote_and_work(tmp, "main")
            git("commit", "-q", "--allow-empty", "-m", "one", cwd=work)
            git("push", "-q", "origin", "HEAD:main", cwd=work)
            pushed = git("rev-parse", "HEAD", cwd=work)
            git("commit", "-q", "--allow-empty", "-m", "two", cwd=work)
            local = git("rev-parse", "HEAD", cwd=work)
            git("fetch", "-q", "origin", cwd=work)
            self.assertIsNone(cs.commit_pushed(pushed, work))
            self.assertIn("push it first", cs.commit_pushed(local, work))
            self.assertIn("not in this checkout", cs.commit_pushed("0" * 40, work))

    def test_a_commit_on_a_master_default_branch_counts_as_pushed(self):
        with tempfile.TemporaryDirectory() as tmp:
            work, git = remote_and_work(tmp, "master")
            git("commit", "-q", "--allow-empty", "-m", "one", cwd=work)
            git("push", "-q", "origin", "HEAD:master", cwd=work)
            git("fetch", "-q", "origin", cwd=work)
            git("remote", "set-head", "origin", "master", cwd=work)
            self.assertIsNone(cs.commit_pushed(git("rev-parse", "HEAD", cwd=work), work))

    def test_a_commit_on_the_engine_branch_counts_as_pushed_only_for_an_engine_checkout(self):
        """#1330: a story closes on staging; a commit on no remote branch is still refused."""
        import log_action
        with tempfile.TemporaryDirectory() as tmp:
            work, git = remote_and_work(tmp, "main")
            git("commit", "-q", "--allow-empty", "-m", "one", cwd=work)
            git("push", "-q", "origin", "HEAD:main", cwd=work)
            git("commit", "-q", "--allow-empty", "-m", "two", cwd=work)
            git("push", "-q", "origin", "HEAD:staging", cwd=work)
            staged = git("rev-parse", "HEAD", cwd=work)
            git("commit", "-q", "--allow-empty", "-m", "three", cwd=work)
            local = git("rev-parse", "HEAD", cwd=work)
            git("fetch", "-q", "origin", cwd=work)
            loop = log_action.agent_loop
            with unittest.mock.patch.object(loop, "setting", return_value="staging"), unittest.mock.patch.object(loop, "is_engine_repo", return_value=True):
                self.assertIsNone(cs.commit_pushed(staged, work))
                self.assertIn("push it first", cs.commit_pushed(local, work))
            with unittest.mock.patch.object(loop, "setting", return_value="staging"), unittest.mock.patch.object(loop, "is_engine_repo", return_value=False):
                self.assertIn("push it first", cs.commit_pushed(staged, work))

    def test_a_board_whose_finished_lane_is_named_done_closes_to_done(self):
        code, _, calls = self.run_it("builder-only.json", extra={"fields": {"status": {"id": "F1", "options": {"Done": "OPT_FINISHED"}}}})
        self.assertEqual(code, 0)
        self.assertIn("-f v=OPT_FINISHED", "\n".join(calls))

    def test_complete_writes_only_after_the_builder_check_passes_and_the_item_is_found(self):
        # A failed close names the write that already landed, so a rerun finishes the rest.
        code, _, _ = self.run_it("builder-only.json", fail="state=closed")
        self.assertEqual(code, 1)
        self.assertIn("already done: evidence comment posted", self.err.getvalue())
        code, _, calls = self.run_it("builder-only.json")
        self.assertEqual(code, 0)
        joined = "\n".join(calls)
        for wanted in ("-f i=PVTI_1","-f v=OPT_DONE", "-f body=3 files, validate.sh exits 0", "state=closed"):
            self.assertIn(wanted, joined)
        self.assertEqual(2, joined.count("graphql"))  # a status move and an archive complete a story; the item lookup is REST
        self.assertIn("archiveProjectV2Item", joined)
        writes = lambda cs: [c for c in cs if "PATCH" in c or "mutation" in c or "-f body" in c]
        code, text, calls = self.run_it("builder-only.json")  # a builder entry closes the story, and no QA comment is asked for
        self.assertEqual(code, 0)
        self.assertIn("state=closed", "\n".join(calls))
        code, text, calls = self.run_it("no-builder.json")  # no builder entry
        self.assertEqual(code, 1)
        self.assertIn("not completed", text)
        self.assertEqual([], writes(calls))
        code, text, calls = self.run_it("builder-only.json", items=None)
        self.assertEqual(code, 1)
        self.assertIn("not on the project board", text)
        self.assertEqual([], writes(calls))

    def test_an_epic_with_every_sub_issue_closed_closes_with_no_builder_entry(self):
        subs = [(7, "closed", "completed"), (8, "closed", "not_planned"), (9, "closed", "duplicate")]
        code, text, calls = self.run_it("no-builder.json", subs=subs, evidence="#8 and #9 were dropped.\nRun output:\nOK")
        self.assertEqual(code, 0, text)
        self.assertTrue(any("state=closed" in c for c in calls))

    def test_an_epic_is_refused_on_an_open_sub_issue_with_or_without_a_builder_entry(self):
        subs = [(7, "closed", "completed"), (12, "open", None)]
        for comments in ("no-builder.json", "builder-only.json"):
            code, text, calls = self.run_it(comments, subs=subs, evidence="Run output:\nOK")
            self.assertEqual(code, 1)
            self.assertIn("open sub-issue #12", text)
            self.assertNotIn("#7", text)
            self.assertEqual([], [c for c in calls if "PATCH" in c or "mutation" in c or "-f body" in c])

    def test_an_epic_with_no_builder_entry_needs_a_completed_sub_issue_each_dropped_one_named_and_run_output(self):
        done, dropped = (7, "closed", "completed"), (8, "closed", "not_planned")
        for subs, evidence, wanted in (([dropped], "#8 dropped.\nRun output:\nOK", "no sub-issue closed as completed"),
                                       ([done, dropped], "#80 dropped.\nRun output:\nOK", "does not name #8"),
                                       ([done, dropped], "#8 dropped.", "no run output")):
            code, text, calls = self.run_it("no-builder.json", subs=subs, evidence=evidence)
            self.assertEqual(code, 1, evidence)
            self.assertIn(wanted, text)
            self.assertEqual([], [c for c in calls if "PATCH" in c or "mutation" in c or "-f body" in c])

    def test_a_failed_sub_issue_read_refuses_the_close(self):
        code, _, calls = self.run_it("builder-only.json", fail="/sub_issues")
        self.assertEqual(code, 1)
        self.assertIn("cannot read #54", self.err.getvalue())
        self.assertFalse([c for c in calls if "state=closed" in c])

    def test_run_output_that_failed_is_refused_and_the_line_is_quoted(self):
        for evidence in ("Run output:\nRan 3 tests\nFAILED (failures=1)\nmore", "Run output: FAILED (failures=1)"):
            code, text, calls = self.run_it("builder-only.json", evidence=evidence)
            self.assertEqual(code, 1, evidence)
            self.assertIn("`FAILED (failures=1)`", text)
            self.assertEqual([], [c for c in calls if "PATCH" in c or "mutation" in c or "-f body" in c])
        for evidence in ("FAILED (before the fix)\nRun output:\nOK", "Run output:\nOK\nthe old run said FAILED (failures=1)"):
            self.assertEqual(0, self.run_it("builder-only.json", evidence=evidence)[0], evidence)

    def test_a_broken_paged_read_falls_back_to_the_one_issue_graphql_lookup(self):
        # The REST read fails partway and never reaches story 54, so its card comes from GraphQL (#1304).
        def runner(args):
            calls.append(args)
            if any("projectsV2" in a for a in args):
                return subprocess.CompletedProcess([], 1, json.dumps({"number": 99, "id": "PVTI_other", "repo": ""}) + "\n", "unexpected end of JSON input")
            if "graphql" in args and any("projectItems" in a for a in args):
                nodes = [{"id": "PVTI_x", "project": {"number": 7}}, {"id": "PVTI_card", "project": {"number": 1}}] if found else []
                return subprocess.CompletedProcess([], 0, json.dumps({"data": {"repository": {"issue": {"projectItems": {"nodes": nodes}}}}}), "")
            return subprocess.CompletedProcess([], 0, "", "")
        cfg = {"repoOwner": "o", "repoName": "r", "projectNumber": 1, "projectOwner": "o"}
        calls, found = [], True
        self.assertEqual("PVTI_card", cs.item_id(cfg, 54, runner))
        calls, found = [], False
        self.assertIsNone(cs.item_id(cfg, 54, runner))

    def test_an_olivercode_story_closes_only_when_it_is_live_and_the_evidence_names_the_proof(self):
        with unittest.mock.patch.object(cs, "is_olivercode", lambda root: True):
            code, text, calls = self.run_it("builder-only.json", live=lambda c, oc, root: ("the installed checkout lacks abc", None))
            self.assertEqual(code, 1)
            self.assertIn("not completed: the installed checkout lacks abc", text)
            self.assertEqual([], [c for c in calls if "PATCH" in c or "-f body" in c])
            code, _, calls = self.run_it("builder-only.json", live=lambda c, oc, root: (None, "Live: hook entry Stop wip_save.py is in settings.json."))
            self.assertEqual(code, 0)
            self.assertTrue(any("Live: hook entry Stop wip_save.py" in c for c in calls))


class CloseEpics(unittest.TestCase):
    """Each finished epic closes itself, after a story close and in the daily job, through a fake gh runner (#1713)."""

    CFG = {"repoOwner": "o", "repoName": "r", "projectId": "PVT_x", "projectNumber": 1, "projectOwner": "o",
           "fields": {"status": {"id": "F1", "options": {"Complete": "OPT_DONE"}}}}

    def setUp(self):
        self.home = Path(tempfile.mkdtemp()).resolve()  # OC_ROOT is a resolved path too
        self.addCleanup(shutil.rmtree, self.home, True)
        self.enterContext(unittest.mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(self.home)}))
        self.issues, self.subs, self.comments, self.calls, self.refuse = {}, {}, {}, [], None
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
            rows = [{"number": n, "state": "open" if reason == "open" else "closed", "state_reason": None if reason == "open" else reason}
                    for n, reason in self.subs[number]]
        elif "--slurp" in args:
            return subprocess.CompletedProcess([], 0, json.dumps([self.comments.get(number, [])]), "")
        elif ".body" in args:
            return subprocess.CompletedProcess([], 0, self.issues.get(number, {}).get("body", ""), "")
        elif any("projectsV2" in a for a in args):
            rows = [{"number": n, "id": f"PVTI_{n}", "repo": ""} for n in self.subs]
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
        return [c for c in self.calls if "-f body=" in c or "PATCH" in c or "mutation" in c]

    def close_story(self, number):
        cfg = self.home / "docs" / "backlog-config.json"
        cfg.parent.mkdir(exist_ok=True)
        cfg.write_text(json.dumps(self.CFG))
        self.comments[number] = [CompleteStory.entry("abc1234", "OWNER")]
        out, err = io.StringIO(), io.StringIO()
        code = cs.main(["--story", str(number), "--config", str(cfg), "--evidence", "done"], runner=self.runner, out=out, err=err,
                       pushed=lambda commit, root=None: None)
        return code, out.getvalue(), err.getvalue()

    def test_an_account_that_cannot_push_closes_no_epic_and_one_line_says_why(self):  # #1744
        self.issue(5, [(7, "completed")])
        self.issue(6, [(8, "completed")])
        self.push = False
        closed, _, err = self.check()
        self.assertEqual(([], [], 1), (closed, self.writes(), len(err.splitlines())), err)
        self.assertIn("point origin at your own repo", err)

    def test_an_unread_access_or_another_origin_closes_no_epic(self):  # #1744
        self.issue(5, [(7, "completed")])
        self.refuse = None
        with unittest.mock.patch.object(log_action.backlog_setup, "origin_owner_name", return_value=("me", "r")):
            self.assertIn("origin is me/r, not o/r", self.check()[2])
        failed = self.runner
        self.runner = lambda args: subprocess.CompletedProcess(args, 1, "", "HTTP 502") if access(args) else failed(args)
        self.assertIn("could not be read: HTTP 502", self.check()[2])
        self.assertEqual([], self.writes())

    def test_one_run_reads_the_access_once_whether_it_closes_a_story_and_epics_or_nothing(self):  # #1744
        self.check()
        self.assertNotIn("repos/o/r", self.calls)  # nothing to write, so nothing is read
        self.issue(5, [(54, "open"), (7, "completed")])
        self.issue(54, body="Epic: #5")
        self.assertEqual(0, self.close_story(54)[0])
        self.assertEqual(1, self.calls.count("repos/o/r"))
        self.assertEqual(2, len(self.posted()))

    def test_the_last_sub_story_closing_through_the_script_closes_the_epic_and_calls_no_model(self):
        self.issue(5, [(54, "open"), (7, "completed")])
        self.issue(54, body="Epic: #5")
        with unittest.mock.patch.object(subprocess, "Popen", side_effect=AssertionError("no process, so no model")):
            code, out, err = self.close_story(54)
        self.assertEqual((0, ""), (code, err), out)
        self.assertIn("o/r#5 is Complete, commented, closed and archived", out)
        comment = self.posted()[-1]
        for wanted in ("issues/5/comments", "- #54: closed as completed", "- #7: closed as completed", "No epic scenario was run.", cs.CLOSE_MARKER):
            self.assertIn(wanted, comment)

    def test_a_list_that_still_shows_the_closed_story_as_open_holds_nothing(self):
        self.issue(5, [(54, "completed")])
        self.issue(54, body="Epic: #5")
        self.subs[5] = [(54, "completed")]
        stale = self.runner
        def runner(args):
            done = stale(args)
            if any("issues?state=open" in a for a in args):
                rows = [json.loads(line) for line in done.stdout.splitlines()]
                rows[0]["sub_issues_summary"]["completed"] = 0
                done.stdout = "\n".join(json.dumps(r) for r in rows)
            return done
        self.runner = runner
        self.assertEqual([5], self.check(done=[54])[0])

    def test_an_epic_closed_by_hand_or_merge_closes_with_the_same_comment_and_no_run_output(self):
        self.issue(5, [(7, "completed")], body="the goal", labels=["Epic"])
        closed, out, err = self.check()
        self.assertEqual(([5], ""), (closed, err), out)
        self.assertIn("- #7: closed as completed", self.posted()[0])

    def test_each_dropped_sub_story_is_named_with_its_close_reason(self):
        self.issue(5, [(7, "completed"), (8, "not_planned"), (9, "duplicate"), (10, None)])
        self.assertEqual([5], self.check()[0])
        for wanted in ("- #8: closed as not planned", "- #9: closed as duplicate", "- #10: closed with no reason given"):
            self.assertIn(wanted, self.posted()[0])

    def test_a_sub_issue_of_another_repo_is_not_named_as_one_of_this_repo(self):
        text = cs.epic_evidence("o/r", [{"number": 3, "state_reason": "completed", "repository_url": "https://api.github.com/repos/o/other"},
                                        {"number": 4, "state_reason": "completed", "repository_url": "https://api.github.com/repos/o/r"}])
        self.assertIn("- #3 of another repo: closed", text)
        self.assertIn("- #4: closed", text)

    def test_an_epic_with_everything_dropped_stays_open_and_one_line_says_why(self):
        self.issue(5, [(8, "not_planned"), (9, "duplicate")])
        self.issue(6, [(7, "completed")])  # its close starts a second pass, which says nothing again
        closed, _, err = self.check()
        self.assertEqual([6], closed)
        self.assertEqual("complete_story: o/r#5 stays open: no sub-issue closed as completed\n", err)

    def test_an_unfinished_epic_stays_open(self):
        self.issue(1)
        self.issue(2, [(7, "completed"), (8, "open")])
        self.issue(3, [(7, "completed")])
        self.issue(30, body="Work type: Story.\nEpic: #3")
        self.issue(4, [(7, "completed")])
        self.issue(40, body="**Epic:** o/r#4", who="NONE")
        self.assertEqual([], self.check()[0])
        self.assertEqual([], self.writes())

    def test_a_story_of_another_repo_in_an_epic_line_holds_nothing_here(self):
        self.issue(3, [(7, "completed")])
        self.issue(30, body="Epic: o/other#3")
        self.assertEqual([3], self.check()[0])

    def test_a_parent_that_is_no_epic_an_outside_epic_and_an_owner_labelled_epic_are_left_to_a_person(self):
        done = [(7, "completed")]
        self.issue(1, done, body="Work type: Story.")
        self.issue(2, done, who="NONE")
        self.issue(3, done, labels=["owner-action"])
        self.assertEqual([], self.check()[0])
        self.assertEqual(1, len(self.calls), self.calls)  # the one read of the open issues

    def test_a_parent_epic_closes_in_the_same_pass_and_the_open_issues_are_read_once(self):
        self.issue(1, [(2, "open")])
        self.issue(2, [(7, "completed")], body="Work type: Epic.\nEpic: #1")
        self.assertEqual([2, 1], self.check()[0])
        self.assertEqual(1, sum("issues?state=open" in c for c in self.calls))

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
            self.assertEqual([], self.writes())
            closed = self.check(pushed=lambda commit, root=None: None, live=lambda *a: (None, "Live: proof."))[0]
        self.assertEqual([5], closed)
        self.assertIn("Live: proof.", self.posted()[0])

    def test_a_refused_read_or_write_leaves_the_story_closed_names_it_in_one_line_and_is_tried_again(self):
        for fail in ("issues?state=open", "issues/5/sub_issues", "--slurp repos/o/r/issues/5/comments", "repos/o/r/issues/5 --jq .body",
                     "issues/5/comments -f", "PATCH repos/o/r/issues/5 "):
            with self.subTest(fail=fail):
                self.issues, self.subs = {}, {}
                self.issue(5, [(54, "open")])
                self.issue(54, body="Epic: #5")
                self.refuse = fail
                code, out, err = self.close_story(54)
                self.assertEqual(0, code, out)
                self.assertIn("#54 is Complete", out)
                self.assertEqual(1, len(err.splitlines()), err)
                self.assertIn("HTTP 403: refused", err)
                self.assertIn(5, self.issues)
                self.refuse = None
                self.assertEqual([5], self.check()[0])

    def test_a_refused_card_write_after_the_epic_closed_is_queued_to_run_again(self):
        self.issue(5, [(7, "completed")])
        self.refuse = "updateProjectV2ItemFieldValue"
        _, _, err = self.check()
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

        def daily(fix=True, saved='{"dailyRepoChanges": true}'):
            settings.write_text(saved)
            self.calls.clear()
            with unittest.mock.patch.dict(os.environ, {"OLIVERCODE_LOCAL_CONFIG": str(settings)}), \
                    unittest.mock.patch.object(maintain, "OC_ROOT", engine), unittest.mock.patch.object(maintain.intake, "OC_ROOT", engine), \
                    unittest.mock.patch.object(maintain, "_repos", return_value=[mine, fork]), \
                    unittest.mock.patch.object(maintain.repo_repair, "adopted", return_value=[mine, private]), \
                    unittest.mock.patch.object(log_action.backlog_setup, "origin_owner_name", REAL_ORIGIN), \
                    unittest.mock.patch.object(cs, "gh_api", self.runner), unittest.mock.patch("sys.stdout", io.StringIO()):
                self.assertEqual([], maintain.check_epics(None, fix))
            return [c.split("repos/")[1].split("/issues")[0] for c in self.calls if "issues?state=open" in c]

        self.assertEqual([], daily(fix=False))
        self.assertEqual(["o/r", "o/private"], daily())
        self.issue(5, [(7, "completed")])
        self.assertEqual(["o/engine", "o/r", "o/private"], daily(saved='{"dailyRepoChanges": true, "engineBranch": "staging"}'))
        self.assertEqual([], daily(saved="{}"))  # off by default (#1832)
        with unittest.mock.patch.object(maintain, "check_epics", return_value=[]) as step, \
                unittest.mock.patch.object(maintain.placement, "config"), unittest.mock.patch.multiple(maintain, **{
                    name: unittest.mock.Mock(return_value=[]) for name in dir(maintain) if name.startswith("check_") and name != "check_epics"}), \
                unittest.mock.patch.object(maintain.repo_repair, "check", return_value=[]):
            maintain.run(True, health=False)
        self.assertTrue(step.call_args.args[1])


class LiveCheck(unittest.TestCase):
    """live_check: the installed checkout holds the commits, after one update when it is behind (#713)."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t" + chr(64) + "t.test", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t" + chr(64) + "t.test"}
        self.oc = self.tmp / "oc"
        self.oc.mkdir()
        self.git("init", "-q", "-b", "main")
        (self.oc / "scripts" / "hooks").mkdir(parents=True); (self.oc / "docs").mkdir()
        (self.oc / "scripts" / "olivercode").write_text(""); (self.oc / "docs" / "RULES.md").write_text("")
        self.git("add", "."); self.git("commit", "-q", "-m", "base")
        self.settings = self.tmp / "settings.json"

    def git(self, *a):
        return subprocess.run(["git", "-C", str(self.oc), *a], capture_output=True, text=True, env=self.env, check=True).stdout.strip()

    def commit(self, rel, text):
        f = self.oc / rel; f.parent.mkdir(parents=True, exist_ok=True); f.write_text(text)
        self.git("add", "."); self.git("commit", "-q", "-m", rel)
        return self.git("rev-parse", "HEAD")

    def test_a_commit_the_installed_checkout_holds_passes_and_is_named(self):
        c = self.commit("docs/a.md", "x")
        reason, proof = cs.live_check([c], self.oc, self.oc, update=lambda oc: self.fail("no update needed"))
        self.assertIsNone(reason)
        self.assertIn(c[:10], proof)

    def test_a_checkout_that_is_behind_is_updated_first_and_then_passes(self):
        c = self.commit("docs/a.md", "x")
        self.git("reset", "-q", "--hard", "HEAD~1")
        updated = []
        reason, proof = cs.live_check([c], self.oc, self.oc, update=lambda oc: (updated.append(oc), self.git("reset", "-q", "--hard", c)))
        self.assertEqual(updated, [self.oc])
        self.assertIsNone(reason)

    def test_a_checkout_that_stays_behind_after_the_update_refuses_the_close(self):
        c = self.commit("docs/a.md", "x")
        self.git("reset", "-q", "--hard", "HEAD~1")
        reason, proof = cs.live_check([c], self.oc, self.oc, update=lambda oc: None)
        self.assertIn("even after `olivercode update`", reason)
        self.assertIsNone(proof)

    def test_an_installed_checkout_ahead_of_origin_refuses_the_close_with_the_fix_and_changes_nothing(self):
        """An ahead checkout is refused before any update runs, and the refusal names its commits and the one fix (#785)."""
        self.git("update-ref", "refs/remotes/origin/main", self.git("rev-parse", "HEAD"))
        c = self.commit("docs/a.md", "x")
        reason, proof = cs.live_check([c], self.oc, self.oc, update=lambda oc: self.fail("an ahead checkout is not updated"))
        self.assertIn("origin/main lacks", reason)
        self.assertIn("t: docs/a.md", reason)  # the author name and subject of the commit it holds
        self.assertIn("branch olivercode-local", reason)
        self.assertIsNone(proof)

    def test_a_missing_installed_checkout_refuses_the_close(self):
        reason, _ = cs.live_check(["a" * 40], None, self.oc)
        self.assertIn("$OC", reason)

    def test_a_hook_story_needs_its_entry_in_settings_and_names_it(self):
        c = self.commit("scripts/hooks/wip_save.py", "x")
        reason, _ = cs.live_check([c], self.oc, self.oc, settings=self.settings)
        self.assertIn("wip_save.py is not in", reason)
        cs.claude_settings.install(self.settings, self.oc / "scripts" / "hooks")
        reason, proof = cs.live_check([c], self.oc, self.oc, settings=self.settings)
        self.assertIsNone(reason)
        self.assertIn("hook entry Stop wip_save.py", proof)

    def test_a_script_with_two_hook_entries_has_both_named(self):
        c = self.commit("scripts/hooks/gh_watch.py", "x")
        cs.claude_settings.install(self.settings, self.oc / "scripts" / "hooks")
        reason, proof = cs.live_check([c], self.oc, self.oc, settings=self.settings)
        self.assertIsNone(reason)
        self.assertIn("hook entry PostToolUse gh_watch.py", proof)
        self.assertIn("hook entry PostToolUseFailure gh_watch.py", proof)

    def test_a_job_story_needs_the_job_loaded_and_names_its_label(self):
        c = self.commit("scripts/lib/cmd_job.py", 'LABEL = "com.olivercode.demo-job"\n'
                        'def schedule(on):\n    return launchd.schedule(on, LABEL, lambda: launchd.job(LABEL, ["x"], "x.out"), "a", "b")\n')
        reason, _ = cs.live_check([c], self.oc, self.oc, loaded=lambda label: False, scheduled=lambda label: True)
        self.assertIn("com.olivercode.demo-job is not loaded", reason)
        reason, proof = cs.live_check([c], self.oc, self.oc, loaded=lambda label: label == "com.olivercode.demo-job", scheduled=lambda label: True)
        self.assertIsNone(reason)
        self.assertIn("launchd job com.olivercode.demo-job is loaded", proof)

    def test_a_label_listed_only_as_register_data_is_not_demanded(self):
        c = self.commit("scripts/lib/features.py", 'FEATURES = {"burndown": _job("com.olivercode.burndown")}\n')
        reason, proof = cs.live_check([c], self.oc, self.oc, loaded=lambda label: self.fail(f"{label} is data, not a job"))
        self.assertIsNone(reason)
        self.assertNotIn("launchd job", proof)

    def test_a_job_built_inside_a_test_file_is_not_demanded(self):
        c = self.commit("skills/backlog/scripts/test_fake.py", 'launchd.schedule(True, "com.olivercode.fake-job", plist, "a", "b")\n')
        reason, _ = cs.live_check([c], self.oc, self.oc, loaded=lambda label: self.fail(f"{label} is a test fixture"))
        self.assertIsNone(reason)

    def test_a_plist_label_or_literal_schedule_call_is_demanded(self):
        c = self.commit("scripts/lib/cmd_plist.py", 'def plist():\n    return {"Label": "com.olivercode.plist-job"}\n'
                        'launchd.schedule(True, "com.olivercode.lit-job", plist, "a", "b")\n')
        reason, _ = cs.live_check([c], self.oc, self.oc, loaded=lambda label: label != "com.olivercode.plist-job", scheduled=lambda label: True)
        self.assertIn("com.olivercode.plist-job is not loaded", reason)
        reason, _ = cs.live_check([c], self.oc, self.oc, loaded=lambda label: label != "com.olivercode.lit-job", scheduled=lambda label: True)
        self.assertIn("com.olivercode.lit-job is not loaded", reason)

    def test_a_job_the_owner_never_scheduled_is_not_demanded(self):
        c = self.commit("scripts/lib/cmd_job.py", 'launchd.schedule(True, "com.olivercode.maintain", plist, "a", "b")\n')
        reason, proof = cs.live_check([c], self.oc, self.oc, loaded=lambda label: self.fail(f"{label} is not scheduled"), scheduled=lambda label: False)
        self.assertIsNone(reason)
        self.assertNotIn("launchd job", proof)


class LogLandedBuilder(unittest.TestCase):
    """#2029: a story whose commit already names it on the landing branch gets its builder entry from the close."""

    def make_repo(self, subject):
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root, True)
        def git(*a):
            subprocess.run(["git", "-C", str(root), *a], check=True, capture_output=True)
        git("init", "-q", "-b", "main")
        git("-c", "user.email=a@b.c", "-c", "user.name=t", "commit", "--allow-empty", "-qm", subject)
        git("update-ref", "refs/remotes/origin/main", "HEAD")
        return root

    def test_a_commit_that_names_the_story_writes_the_entry(self):
        root = self.make_repo("Do the thing (#7)")
        real, seen = subprocess.run, []
        def fake(args, **kw):
            if args[0] == "git":
                return real(args, **kw)
            seen.append(args)
            return subprocess.CompletedProcess(args, 0, "", "")
        with unittest.mock.patch.object(cs.agent_loop, "default_branch", return_value="main"), unittest.mock.patch.object(cs.subprocess, "run", side_effect=fake):
            self.assertTrue(cs.log_landed_builder(7, root, "docs/backlog-config.json"))
        self.assertEqual("builder", seen[0][seen[0].index("--role") + 1])

    def test_no_commit_that_names_the_story_refuses(self):
        root = self.make_repo("Do another thing (#8)")
        with unittest.mock.patch.object(cs.agent_loop, "default_branch", return_value="main"):
            self.assertFalse(cs.log_landed_builder(7, root, "docs/backlog-config.json"))
