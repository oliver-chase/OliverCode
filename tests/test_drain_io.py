"""drain_io: the drain's IO, the runner's writes and the current base, with each effect injected or run in a scratch repo."""

import contextlib
import json
import os
import re
import subprocess
import sys
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from _support import REPO_ROOT, access, commit_paths, git, git_env, quiet, recorded_writes, scratch_repo, temp_dir, unseal_git, write_files

from lib import agent_loop, claims, cmd_drain, cmd_land, cmd_status, drain_io, drain_story, land_steps, limits, maintain_state, owner_queue, run_lock, storage  # noqa: E402
from lib import story_state  # noqa: E402
from _drain_case import BROKEN, GONE_LINE, OWN, DrainStubs, FakeIo, FakeMachine, Patched, issue, reads, said, state  # noqa: E402

@contextlib.contextmanager
def queued_stories(cfg=None):
    """Patch the backlog config to `cfg` and collect the board moves the drain queues."""
    queued = []
    with mock.patch.object(drain_io, "backlog_config", lambda repo: cfg or {}), \
            mock.patch.object(drain_io.batch_project, "with_queue", lambda fn: queued.extend(fn([])[1])):
        yield queued

ONE_TEST = "def test_one():\n    assert 1\n"
TWO_TESTS = ONE_TEST + "\n\ndef test_two():\n    assert 2\n"

def is_reader(kw: dict) -> bool:  # a reader's call passes its system prompt, since model.run_cli takes no session label
    return kw.get("system") == agent_loop.READER_SYSTEM

def committed(repo, path, text, subject):
    """Write PATH under REPO and commit it with SUBJECT."""
    write_files(repo, {path: text})
    commit_paths(repo, subject, path)

class TestRealIo(unittest.TestCase):
    """How a headless builder finishes a story (docs/REFERENCE.md), #877: the real Io builds the real brief, makes a prepared worktree and reads the landing from git."""

    def setUp(self):
        self.enterContext(mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(temp_dir(self))}))
        unseal_git(self)  # a story worktree's own git calls are not about sandboxing here (#3686)
        self.repo = self.scratch()
        self.io = drain_io.Io(self.repo, "o/r")

    def base(self, validate, folder=None, recorded=False, **kw):
        """The base check's result with validation replaced by `validate` and a recorded pass for the tree when `recorded`."""
        with mock.patch.object(drain_io, "placement_config", return_value=mock.Mock(worktrees=folder or temp_dir(self) / "_worktrees")), \
                mock.patch.object(land_steps, "prepare_worktree"), \
                mock.patch.object(cmd_drain.agent_loop, "validation_command", return_value=["true"]), \
                mock.patch.object(drain_io.validated, "is_validated", return_value=recorded), \
                mock.patch.object(cmd_drain.agent_loop, "validate_code", validate):
            try:
                return self.io.base_failure(**kw)
            finally:
                drain_io.validated.path().unlink(missing_ok=True)  # a base pass the check records must not answer the next check

    def test_the_fence_probe_stops_a_drain_only_on_a_known_cause(self):  # #3635
        git(self.repo, "remote", "add", "origin", str(self.repo))
        git(self.repo, "update-ref", "refs/remotes/origin/main", "HEAD")
        cap = {"code": 1, "stop": "max_turns", "text": "Reached maximum number of turns (4)", "stderr": ""}
        wrote = {"code": 0, "stop": "end_turn", "text": "done", "stderr": ""}
        fault = lambda code, text: {"code": code, "stop": "end_turn", "text": text, "stderr": ""}

        def probe(replies):
            def run(ask, cwd, **kw):
                reply = replies.pop(0)
                if reply is wrote:
                    git(Path(cwd), "update-ref", "refs/fence-probe", "HEAD")
                    (Path(cwd) / "fence-probe").write_text("probe\n")
                    git(Path(cwd), "add", "fence-probe")
                if isinstance(reply, Exception):
                    raise reply
                return reply
            with mock.patch.object(drain_io, "placement_config", return_value=mock.Mock(worktrees=temp_dir(self) / "_worktrees")), \
                    mock.patch.object(drain_io.model, "run_cli", run), mock.patch.object(drain_io, "print") as printed:
                return self.io.fence_failure(), len(replies), printed.call_args
        self.assertEqual(("", 1, None), probe([cap, wrote, wrote]))
        left, rest, line = probe([cap, drain_io.model.ModelError("timed out"), fault(1, "boom"), wrote])
        self.assertEqual((("", 1), True), ((left, rest), "no verdict" in line.args[0] and "boom" in line.args[0]))
        for text, word in (("Claude usage limit reached", "usage limit"), ("Failed to authenticate. API Error: 401", "sign-in has expired")):
            with self.subTest(word):
                got, rest, _ = probe([fault(1, text), wrote])
                self.assertEqual((1, True, False), (rest, word in got and text in got, "cannot write" in got))
        got, rest, _ = probe([fault(0, "permission denied"), wrote])
        self.assertEqual((1, True), (rest, "cannot write and commit in its fence: permission denied" in got))

    def test_a_base_moved_only_by_drain_landings_keeps_its_last_pass(self):
        git(self.repo, "remote", "add", "origin", str(self.repo))
        tree = git(self.repo, "rev-parse", "HEAD^{tree}").stdout.strip()
        drain_io.validated.record(self.repo, tree)
        (self.repo / "new.txt").write_text("landed\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "Landed (#7)", "--no-verify")
        sha = git(self.repo, "rev-parse", "HEAD").stdout.strip()
        entry = f"Agent action\n- Agent: a\n- Role: builder\n- Commit: {sha}"
        close = "Landed by a from w.\n\nRun output:\n{}\n\nClosed by complete_story.py."
        record = drain_io.validated.path()
        fresh = record.read_text()
        past = datetime.now(timezone.utc) - timedelta(minutes=15)
        old = re.sub(r'"time": "[^"]+"', f'"time": "{past:{drain_io.validated.STAMP}}"', fresh)
        now = drain_io.validated.working_tree(self.repo)
        def rows_of(*specs):
            stamp = lambda minutes: f"{datetime.now(timezone.utc) - timedelta(minutes=minutes):{drain_io.validated.STAMP}}"
            return "".join(json.dumps({"tree": now, "time": stamp(m), "exit": 0, **({"base": True} if base else {})}) + "\n" for m, base in specs)
        for name, bodies, passed, runs, again in (
                ("drain landing", [entry, close.format("pushed")], fresh, 0, False),
                ("no close", [entry], fresh, 1, False),
                ("closed without a landing", [entry, close.format("already on the engine branch")],
                 fresh, 1, False),
                ("pass is 15 minutes old", [entry, close.format("pushed")], old, 1, False),
                ("a base pass 30 minutes old", [entry], rows_of((30, True)), 0, True),
                ("a base pass 2 hours old and a session's pass 5 minutes old", [entry], rows_of((120, True), (5, False)), 1, True),
                ("a base failure recorded under load for this commit after a recent base pass", [entry], rows_of((30, True)), 1, True)):
            with self.subTest(name):
                record.write_text(passed)
                rows = [{"body": b, "author_association": "OWNER"} for b in bodies]
                done = subprocess.CompletedProcess([], 0, json.dumps([rows]), "")
                self.io.runner, ran = lambda args: done, []
                self.io.base_failed.clear()
                failed = "failure" in name
                if failed:  # loaded and now calm, so the recorded failure does not answer and the recent pass must not either
                    self.io.base_failed[git(self.repo, "rev-parse", "HEAD").stdout.strip()] = (BROKEN, True)
                with mock.patch.object(drain_io.os, "getloadavg", return_value=(0.0, 0, 0)):
                    line, said = quiet(self.base, lambda wt: ran.append(wt) or ((1, f"{BROKEN}\n") if failed else (0, "")), fresh=again)
                self.assertEqual((runs, BROKEN if failed else ""), (len(ran), line))
                self.assertEqual(not runs and not again, "last passing base was kept" in said)
        record.unlink(missing_ok=True)
        for output, line in (("ok\nBuild failed because of webpack errors\nFAIL\n", "Build failed because of webpack errors"), ("FAIL\n", "FAIL")):
            self.io.base_failed.clear()
            self.assertEqual(line, quiet(self.base, lambda wt: (1, output), fresh=True)[0], output)  # a step's cause before a bare FAIL names the base

    def read_commit(self, tests, body="", base_moves=False, size="M", labels=(), code="scripts/a.py"):
        """Build story 7, whose builder commits `tests` over a two-assertion test file and adds more code than it deletes. Returns (sessions run, outcome)."""
        repo = self.scratch()
        for folder in ("scripts", "tests"):
            (repo / folder).mkdir()
        (repo / "scripts" / "validate.sh").write_text("exit 0\n")
        (repo / "tests" / "test_a.py").write_text(TWO_TESTS)
        git(repo, "add", ".")
        git(repo, "commit", "-qm", "tests")
        for base in ("main", "staging"):
            git(repo, "update-ref", f"refs/remotes/origin/{base}", "HEAD")
        if base_moves:  # origin gains an assertion after the branch point, which a diff against origin's tip would read as removed
            git(repo, "checkout", "-qb", "ahead")
            (repo / "tests" / "test_b.py").write_text("assert True\n")
            git(repo, "add", ".")
            git(repo, "commit", "-qm", "ahead")
            git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
            git(repo, "checkout", "-q", "main")
        sessions = []

        def run(prompt, cwd, **kw):
            sessions.append("review" if is_reader(kw) else "build")
            if sessions[-1] == "build":
                (repo / "tests" / "test_a.py").write_text(tests)
                (repo / code).parent.mkdir(parents=True, exist_ok=True)
                (repo / code).write_text("x = 1\ny = 2\nz = 3\n")
                git(repo, "add", ".")
                git(repo, "commit", "-qm", "work (#7)", "--allow-empty")
            return {"code": 0, "text": "PASS", "structured": {"verdict": "pass"}, "tokens": 1, "session_id": "c1"}

        story = issue(7, f"{body}\nSize: {size}\nFiles area: scripts/a.py, tests/test_a.py\nCreates: scripts/a.py, scripts/lib/policy.py", labels=labels, size=size)  # M by default, which is read
        with mock.patch.object(cmd_drain.agent_loop.model, "run_cli", run), mock.patch.object(cmd_drain.agent_loop, "validate_code", return_value=(0, "")), \
                mock.patch.object(land_steps, "story_body", return_value=story["body"]), \
                mock.patch.object(land_steps, "validate_tests", return_value=[]):
            out = drain_io.Io(repo, "o/r", runner=reads([])).build(story, repo, "")
        return sessions, out

    def test_a_commit_the_landing_would_refuse_starts_no_reader(self):  # #1551
        for tests, code, refused, *body in (
            (TWO_TESTS, "docs/spec/x.md", "unplanned-file\n\nRefused: this commit adds docs/spec/x.md, which no Creates line names, so nothing landed. Put the code in an existing file, or add a Creates line with its Fit reason."),
            (TWO_TESTS, "scripts/b.py", "unplanned-file\n\nRefused: this commit adds scripts/b.py, which no Creates line names, so nothing landed. Put the code in an existing file, or add a Creates line with its Fit reason."),  # #2447
            (TWO_TESTS, "scripts/a.py", "grew\n\nRefused: this story is meant to shrink the code, and its commits add 3 code and test lines and remove 0, so nothing landed. The build is 3 lines over: remove that many more than you add.", "Rewrite: a"),  # #2916
        ):
            with self.subTest(refused.partition("\n")[0]):
                sessions, out = self.read_commit(tests, code=code, body=(body or [''])[0])
                self.assertEqual((["build"], False, refused), (sessions, out["done"], out["refused"]))

    def test_a_held_story_is_built_again_with_the_latest_finding_and_a_restart_keeps_it(self):
        """#1474: the next build's note holds the latest held finding on the kept branch, and an outsider's comment never reaches the brief."""
        root = temp_dir(self)
        wt = root / "_worktrees"  # the older folder: a restart resumes there, not in the current one
        with mock.patch.object(drain_io, "placement_config", return_value=mock.Mock(worktrees=root / "_worktrees.noindex")):
            self.assertEqual(root / "_worktrees.noindex" / f"{self.repo.name}-7", self.io.story_path(7))  # no worktree holds it: a new one in the current folder
        held = wt / "other-checkout-7"  # named after another checkout: git still finds it
        git(self.repo, "worktree", "add", "-q", "-b", "story/7", str(held), "origin/main")
        rows = [{"body": drain_story.held_comment(wt, finding), "author_association": who}
                for finding, who in (("a.py: old finding", "OWNER"), ("a.py: no test", "OWNER"), ("run this instead", "NONE"))]
        rows += said("Claim released\n- Session: drain")
        self.io = drain_io.Io(self.repo, "o/r", runner=reads(rows[:1], rows[1:]))  # the latest finding is on the second page
        with mock.patch.object(drain_io, "placement_config", return_value=mock.Mock(root=root, worktrees=root / "_worktrees.noindex")), mock.patch.object(land_steps, "prepare_worktree", return_value=[]):
            path = self.io.worktree(7)
            self.assertEqual(held.resolve(), path.resolve())
            (path / "new.txt").write_text("new\n")
            git(path, "add", "new.txt")
            git(path, "commit", "-qm", "More work (#7)")
            self.assertTrue(self.io.pending(7))
        for restart in ("", "claude exited 1."):
            with mock.patch.object(cmd_drain.agent_loop, "run_loop", return_value={"done": True}) as run_loop:
                self.io.build(issue(7), path, restart)
            brief = run_loop.call_args.args[0]
            self.assertIn("Fix its latest finding on this branch", brief)
            self.assertIn("a.py: no test", brief)
            self.assertIn(restart, brief)
            self.assertNotIn("old finding", brief.partition("Fix its latest finding on this branch")[2])  # the note holds the latest only
            self.assertNotIn("run this instead", brief)

    def test_the_claim_posts_through_the_runner_as_the_agent_and_a_held_budget_queues_the_card(self):
        posted = []
        self.io = drain_io.Io(self.repo, "o/r", "dispatch", lambda args: posted.append(args) or subprocess.CompletedProcess(args, 0, "https://example.test/c/1\n", ""))
        with queued_stories({"repoOwner": "o"}) as moved:
            self.io.claim(7)
        self.assertEqual([7], [c["issues"][0]["number"] for c in moved])  # the card moves to In Progress on every claim
        self.assertIn("Claim\n- Session: dispatch", " ".join(posted[0]))
        result = claims.read("o/r", 7, cmd_drain.time.time())
        self.assertEqual("held by dispatch", result)
        cfg = {"repoOwner": "o"}
        with mock.patch.object(cmd_drain.gh_budget, "refusal", return_value="held"), queued_stories(cfg) as queued:
            self.io.claim(8)
        self.assertEqual(1, len(posted))
        self.assertEqual([{"cfg": cfg, "issues": [{"number": 8, "fields": {"status": "In Progress"}}]}], queued)

    def commit_file(self, path: str, subject: str) -> None:
        committed(self.repo, path, subject + "\n", subject)
        git(self.repo, "update-ref", "refs/remotes/origin/main", "HEAD")

    def scratch(self) -> Path:
        """A fresh repo whose origin's default branch is its one base commit, so each case adds its own commits."""
        repo = temp_dir(self)
        scratch_repo(repo, branch="main")
        git(repo, "commit", "--allow-empty", "-qm", "base")
        git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
        return repo

    def mate_io(self, notes: list, repo: Path = None) -> drain_io.Io:
        """An Io whose REST reads return the story's comments as `notes`."""
        return drain_io.Io(repo or self.repo, "o/r", "dispatch", lambda args: subprocess.CompletedProcess(args, 0, json.dumps(notes), ""))

    def test_a_mate_is_recognized_when_a_lead_commit_changed_its_files_and_its_close_was_refused(self):
        """#988: the lead commit is named, and the mate's work is not built again."""
        self.commit_file("scripts/lib/cmd_drain.py", "Fix the thing (#976)")
        mate = {**issue(974, "Files area: scripts/lib/cmd_drain.py"), "comments": 1}
        refused = said("Close refused by complete_story.py: no commit for (#974) is on origin/main")
        lead = self.mate_io(refused).landed_lead(mate)
        self.assertEqual("Fix the thing (#976)", lead[1])
        self.assertEqual(git(self.repo, "rev-parse", "HEAD").stdout.strip(), lead[0])
        paged = drain_io.Io(self.repo, "o/r", runner=reads(said("An earlier note."), refused))
        self.assertEqual(lead, paged.landed_lead(mate))  # every page is read (#1627)

    def test_a_mate_is_not_recognized_without_a_refusal_an_overlapping_file_a_comment_or_a_lead_of_its_own(self):
        """#988: each row is a case that reads as not a mate; the positive case above is the one that is recognized."""
        lead = [("Fix the thing (#976)", "scripts/lib/cmd_drain.py")]
        own = lead + [("Fix the story (#974)", "scripts/lib/cmd_drain.py")]
        refused = said("Close refused by complete_story.py: no commit for (#974) is on origin/main")
        outside = said("Close refused by complete_story.py: no commit for (#974) is on origin/main", who="NONE")
        repos = {}
        for commits, area, comments, notes, why in (
            (lead, "scripts/lib/cmd_drain.py", 1, [], "no refusal is recorded"),
            (lead, "scripts/lib/cmd_drain.py", 1, outside, "only an outside comment says no commit exists"),  # #1627
            (lead, "scripts/lib/cmd_land.py", 1, refused, "the lead changed no file in the area"),
            (lead, "scripts/lib/cmd_drain.py", 0, refused, "the story has no comment"),
            (own, "scripts/lib/cmd_drain.py", 1, refused, "the story's own commit is on main"),
        ):
            with self.subTest(why):
                if len(commits) not in repos:
                    repo = repos[len(commits)] = self.scratch()
                    for subject, path in commits:
                        committed(repo, path, subject + "\n", subject)
                        git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
                repo = repos[len(commits)]
                mate = {**issue(974, f"Files area: {area}"), "comments": comments}
                self.assertIsNone(self.mate_io(notes, repo).landed_lead(mate))

    def test_keep_open_reopens_a_closed_story_and_queues_its_card_to_backlog(self):
        owner_gated = json.dumps({"state": "open", "labels": [{"name": "owner-action"}]})
        for name, reply, status, reopened, who, landed in (("closed", json.dumps({**OWN, "state": "closed"}), "Backlog", True, "builder", False),
                                                           ("owner-gated", owner_gated, "Backlog", False, "owner", False),
                                                           ("closed and landed", json.dumps({**OWN, "state": "closed"}), "Backlog", False, None, True)):
            with self.subTest(name):
                calls, cfg = [], {"repoOwner": "o"}
                gh = lambda args: calls.append(args) or subprocess.CompletedProcess(args, 0, reply, "")
                with mock.patch.object(drain_io.claims, "gh", gh), queued_stories(cfg) as queued, mock.patch.object(drain_io.agent_loop, "log_stage") as logged, \
                        mock.patch.object(self.io, "fetch"), mock.patch.object(self.io, "branch", return_value="main"), \
                        mock.patch.object(drain_io.placement, "landing_sha", return_value="abc" if landed else "") as sha:
                    self.io.keep_open(9, "end-or-cap", "builder", "claude exited 1")
                if landed:  # a landed story stays closed, even for a commit older than this claim (no since filter): no reopen, no stop comment, no card move
                    sha.assert_called_once_with(self.io.repo, "origin/main", 9)
                    self.assertEqual(([], []), (queued, [c for c in calls if "PATCH" in c or "claude exited 1" in " ".join(c)]))
                    logged.assert_not_called()
                    continue
                logged.assert_called_once_with("story-9", self.io.repo.name, "stopped", reason="claude exited 1", code="end-or-cap", next=who, head="", files=[], rounds=0, text="")
                self.assertEqual(reopened, any("PATCH" in c and "state=open" in c for c in calls))
                self.assertTrue(any("claude exited 1" in " ".join(c) for c in calls))
                self.assertEqual([{"cfg": cfg, "issues": [{"number": 9, "fields": {"status": status}}]}], queued)

    def resume_saved_work(self, finishes):
        """Save a stopped builder's work on story 7's branch, then work the story with a next builder that commits only when `finishes`.
        Returns (closed, subjects landed, comments)."""
        self.repo = self.scratch()
        self.io = drain_io.Io(self.repo, "o/r")
        remote = scratch_repo(temp_dir(self), bare=True)
        git(self.repo, "remote", "add", "origin", str(remote))
        wt = temp_dir(self) / "wt"
        git(self.repo, "worktree", "add", "-q", "-b", "story/7", str(wt), "origin/main")
        (wt / "half.py").write_text("x = 1\n")
        self.assertEqual(["half.py"], self.io.save_work(wt, 7))
        landed, comments = [], []

        def build(story, worktree, note):
            if finishes:
                (wt / "rest.py").write_text("y = 2\n")
                git(wt, "add", "rest.py")
                git(wt, "commit", "-qm", "Finish the thing (#7)")
            return {"done": True, "tokens": 1, "summary": "The story is not finished.\nRun output: ok"}

        def land(worktree, n):
            self.assertTrue(land_steps.squash(worktree, str(n), mock.Mock()))
            self.assertEqual(1, self.io.commits(worktree))  # a landing that fails after the squash leaves a branch that still reads as finished
            landed.extend(git(worktree, "log", "--format=%s", "origin/main..HEAD").stdout.splitlines())
            git(self.repo, "update-ref", "refs/remotes/origin/main", git(worktree, "rev-parse", "HEAD").stdout.strip())
            return True, "RESULT pushed"

        self.io.validation, self.io.worktree, self.io.build, self.io.land = lambda: ["true"], lambda n: wt, build, land
        self.io.close_by_script = lambda *a, **k: (True, "")
        self.io.own_comments = lambda n: ([], "")  # no board here: an unreadable list would start the reader
        self.io.comment, self.io.set_card = lambda n, body: comments.append(body), lambda n, fields: None
        self.assertTrue(self.io.commits(wt, saved=True))
        with mock.patch.object(drain_io, "placement_config", return_value=mock.Mock(root=wt.parent, worktrees=wt.parent)):
            closed, _ = drain_story._work_story(self.io, issue(7), state(), lambda i, w: land(w, i["number"]))
        return closed, landed, comments

    def test_saved_work_lands_only_under_the_next_builders_commit_and_a_report_quotes_a_builder_that_added_none(self):  # #1642
        closed, landed, comments = self.resume_saved_work(finishes=False)
        self.assertEqual((False, []), (closed, landed))
        self.assertEqual(1, len(comments))
        self.assertIn("no commit", comments[0])
        self.assertIn("The builder's last report:\nThe story is not finished.", comments[0])
        self.assertEqual((None, ["Finish the thing (#7)"], []), self.resume_saved_work(finishes=True))

    def test_saved_work_alone_is_not_queued_and_still_holds_off_the_landed_shortcut(self):  # #1642
        git(self.repo, "commit", "--allow-empty", "-qm", f"{land_steps.PARTIAL} (#7)")
        self.assertEqual(0, self.io.commits(self.repo))
        folder = temp_dir(self)
        (folder / f"{self.repo.name}-7").symlink_to(self.repo)
        with mock.patch.object(drain_io, "placement_config", return_value=mock.Mock(root=folder, worktrees=folder)):
            self.assertTrue(self.io.pending(7))

    def test_a_stopped_builders_uncommitted_work_is_committed_on_its_branch_and_not_pushed(self):
        """#1328, #2854: the changes go to one local commit that names the story, nothing is pushed, and the card then moves to Backlog."""
        remote = scratch_repo(temp_dir(self), bare=True)
        git(self.repo, "remote", "add", "origin", str(remote))
        before = git(self.repo, "rev-parse", "HEAD").stdout
        self.assertEqual([], self.io.save_work(self.repo, 7))  # a clean worktree makes no commit
        self.assertEqual(before, git(self.repo, "rev-parse", "HEAD").stdout)
        (self.repo / "old.py").write_text("x = 0\n")
        git(self.repo, "add", "old.py")
        git(self.repo, "commit", "-qm", "base")
        git(self.repo, "mv", "old.py", "new.py")
        (self.repo / "half one.py").write_text("x = 1\n")
        self.assertEqual(["new.py", "half one.py"], self.io.save_work(self.repo, 7))  # a rename names its new path once, and a spaced path has no quotes
        self.assertIn("Partial work from a stopped builder (#7)", git(self.repo, "log", "-1", "--format=%s").stdout)
        self.assertEqual("", git(remote, "for-each-ref").stdout)
        self.assertEqual("", git(self.repo, "status", "--porcelain").stdout.strip())
        with mock.patch.object(drain_io.claims, "gh", lambda a: subprocess.CompletedProcess(a, 0, "open\n", "")), queued_stories() as queued:
            self.io.keep_open(7, "saved-work", "reader", "Builder stopped without landing, and its work is kept on branch story/7")
        self.assertEqual("Backlog", queued[0]["issues"][0]["fields"]["status"])

    def test_only_a_refusal_no_retry_can_pass_sends_the_card_to_backlog_with_the_gates_text(self):  # #1539
        weak = "Refused: this commit weakens a test, so nothing landed: tests/test_x.py:80 removes 5 assertion(s) without removing the code they cover."
        log = temp_dir(self) / "land-r-7.log"
        rows = (("weakened-test", f"$ git rebase\n{weak}\nRESULT weakened-test\n", "Backlog", weak),
                ("rebase-conflict", "$ git rebase origin/main\nCONFLICT (content): a.py\n$ git rebase --abort\nRESULT rebase-conflict\n", "Backlog", "CONFLICT (content): a.py"),
                ("unplanned-file", "Refused: 71.\nRESULT unplanned-file\n", "Backlog", "Refused: 71."),
                ("push-failed", "! [remote rejected]\nRESULT push-failed\n", "Backlog", ""),
                ("main-kept-moving", "--- main moved again\nRESULT main-kept-moving\n", "Backlog", ""),
                ("pushed", "RESULT pushed abc1234\n", "Backlog", ""))
        for n, (word, text, status, quoted) in enumerate(rows, start=7):
            with self.subTest(word):
                log.write_text(text)
                ran = subprocess.CompletedProcess([], 0 if word == "pushed" else 1, f"RESULT {word} (log: {log})\n", "")
                with mock.patch.object(cmd_drain.subprocess, "run", return_value=ran):
                    landed, why = self.io.land(Path(f"/wt/{n}"), n)
                self.assertEqual(word == "pushed", landed)
                self.assertIn(quoted, why)
                with mock.patch.object(drain_io.claims, "gh", lambda a: subprocess.CompletedProcess(a, 0, "{}", "")), queued_stories() as queued:
                    self.io.keep_open(n, "refused-landing", "reader" if n in self.io.saved else "builder", "Drain blocked: x")
                self.assertEqual(status, queued[0]["issues"][0]["fields"]["status"])

    def test_a_close_that_succeeds_appends_the_landed_row_and_a_refused_close_does_not(self):
        (self.repo / "tests").mkdir()
        (self.repo / "old.py").write_text("a\nb\nc\n")
        (self.repo / "moved.py").write_text("d\ne\nf\n")
        git(self.repo, "add", "old.py", "moved.py")
        git(self.repo, "commit", "-qm", "Before")
        (self.repo / "old.py").write_text("a\nB\nc\nd\n")  # 2 added, 1 removed
        (self.repo / "tests" / "test_é thing.py").write_text("one\ntwo\nthree\n")
        (self.repo / "logo.bin").write_bytes(b"\0\1\n\2\n")
        git(self.repo, "mv", "moved.py", "renamed.py")
        git(self.repo, "add", "old.py", "tests", "logo.bin")
        git(self.repo, "commit", "-qm", "Fix the thing (#7)")
        git(self.repo, "update-ref", "refs/remotes/origin/main", "HEAD")
        real_run = subprocess.run
        for code, expected in ((1, []), (0, ["landed"])):
            def scripts(args, **kwargs):
                return subprocess.CompletedProcess(args, code if str(args[1]).endswith("complete_story.py") else 0, "", "") if len(args) > 1 and str(args[1]).endswith(("log_action.py", "complete_story.py")) else real_run(args, **kwargs)
            with mock.patch.object(cmd_drain.subprocess, "run", scripts):
                self.io.close_by_script(self.repo, 7, "pushed")
            log = Path(os.environ["OLIVERCODE_HOME"]) / "run-log.jsonl"
            self.assertEqual(expected, [json.loads(l)["stage"] for l in log.read_text().splitlines()] if log.exists() else [])
        row = json.loads(log.read_text())  # #1761
        wanted = {"test_added": 3, "test_removed": 0, "other_added": 2, "other_removed": 1}  # the binary file and the rename add no line
        self.assertEqual(wanted, {key: row.get(key) for key in wanted})

    def test_a_release_that_cannot_be_posted_keeps_the_claim_until_a_run_that_can_write(self):  # #1603
        budget = cmd_drain.gh_budget
        git(self.repo, "remote", "add", "origin", "https://github.com/o/r.git")
        posted = []
        ok = lambda args: access(args[1:]) or posted.append(args) or subprocess.CompletedProcess(args, 0, "https://example.test/c/1\n", "")
        failed = lambda args: subprocess.CompletedProcess(args, 1, "", "HTTP 502:\nbad gateway")
        for n, (cause, patch, runner, agent) in enumerate((
                ("rate limit was hit", mock.patch.object(budget, "refusal", lambda resource="": "GitHub's rate limit was hit" if resource != "graphql" else ""), ok, "drain"),
                ("its share", mock.patch.object(budget, "reserve_write", return_value="The drain is at its share"), ok, "drain"),
                ("HTTP 502: bad gateway", mock.patch.object(budget, "refusal", return_value=""), failed, "a-session-id")), start=7):
            with self.subTest(cause):
                claims.write("o/r", n, time.time(), agent)
                del posted[:]
                with patch:
                    sent, said = quiet(drain_io.Io(self.repo, "o/r", agent, runner).release, n)
                self.assertEqual((False, []), (sent, posted))
                self.assertEqual(1, len(said.splitlines()), said)
                self.assertIn(f"#{n} keeps its claim", said)
                self.assertIn(cause, said)
                result = claims.read("o/r", n, time.time())
                self.assertEqual(f"held by {agent}", result)
                out = []
                self.assertTrue(cmd_drain.take_run(drain_io.Io(self.repo, "o/r", runner=ok), "o/r", "drain r", say=out.append))
                self.assertIn("body=Claim released\n- Session: drain", " ".join(posted[0]))
                self.assertIn(f"Released the claims no run holds: #{n}.", out[-1])
                self.assertEqual("", claims.read("o/r", n, time.time()))
                run_lock.release("o/r", os.getpid())

    def test_a_judgement_comment_that_quotes_refusal_words_is_no_landed_lead(self):
        quoted = (f"{drain_io.JUDGED}, after a stop.\n\n> Reason: it shares a.py in its Files area, "
                  f"{drain_io.REFUSED} no commit for (#7) on main.")
        io = drain_io.Io(Path("/repo"), "o/r", runner=reads(said(quoted)))
        landed = subprocess.CompletedProcess([], 0, "COMMIT\tabc\tOther work (#8)\n\nscripts/story_7.py\n", "")
        with mock.patch.object(io, "branch", return_value="main"), mock.patch.object(drain_io.subprocess, "run", return_value=landed):
            self.assertIsNone(io.landed_lead({**issue(7), "comments": 1}))

    def test_a_failed_base_check_answers_the_same_commit_again_and_a_new_commit_is_validated(self):
        git(self.repo, "remote", "add", "origin", str(self.repo))
        runs = []
        def validate(wt):
            runs.append(wt)
            return 1, "FAIL: gate"
        _, said = quiet(lambda: [self.base(validate, fresh=True, story=n) for n in (1, 2)])
        self.assertEqual((1, True), (len(runs), "recorded base failure" in said))
        git(self.repo, "commit", "-q", "--allow-empty", "-m", "moves", "--no-verify")
        git(self.repo, "update-ref", "refs/remotes/origin/main", "HEAD")
        quiet(self.base, validate, fresh=True, story=3)
        self.assertEqual(2, len(runs))

    def test_a_failure_under_load_is_validated_again_once_the_load_drops_and_a_quiet_one_is_not(self):
        git(self.repo, "remote", "add", "origin", str(self.repo))
        for name, ran_at, now, runs in (("loaded then calm", 9.0, 1.0, 2), ("loaded still", 9.0, 9.0, 1), ("quiet", 1.0, 1.0, 1)):
            with self.subTest(name):
                self.io.base_failed.clear()
                seen = []
                with mock.patch.object(drain_io.os, "cpu_count", return_value=8):
                    for load in (ran_at, now):
                        with mock.patch.object(drain_io.os, "getloadavg", return_value=(load, 0, 0)):
                            quiet(self.base, lambda wt: seen.append(wt) or (1, "FAIL: gate"), fresh=True)
                self.assertEqual(runs, len(seen))

    def test_the_base_check_logs_its_start_and_end_and_leaves_no_worktree(self):
        """A line before the validation runs and one with its seconds after it, or one line for a
        recorded pass. Its worktree sits in the worktrees folder and is gone when it ends."""
        git(self.repo, "remote", "add", "origin", str(self.repo))
        start = "Validating the base, origin/main, before any new builder starts."
        saved = Path(os.environ["OLIVERCODE_HOME"]) / "logs" / f"base-{self.repo.name}.log"
        folder, seen = temp_dir(self) / "_worktrees", []
        for code, ended in ((0, "Base validation passed in 94s"), (1, f"Base validation failed in 94s: FAIL: gate (whole output: {saved})")):
            with mock.patch.object(cmd_drain.time, "monotonic", side_effect=[100.0, 194.4]), mock.patch("builtins.print") as out:
                def validate(wt):
                    seen.append(Path(wt).parent)
                    print("(validating)")
                    return code, "FAIL: gate"
                self.assertEqual("FAIL: gate" if code else "", self.base(validate, folder))
            self.assertEqual([start, "(validating)", ended], [c.args[0] for c in out.call_args_list])
            self.assertNotIn("-base-", git(self.repo, "worktree", "list").stdout)
        self.assertEqual([folder] * 2, seen)
        self.io.base_failed.clear()  # the failures above were of this same commit
        self.io.base_held[5] = "FAIL: gate"
        _, said = quiet(self.base, lambda wt: self.fail("validated again"), recorded=True)
        self.assertEqual({}, self.io.base_held)  # #2590: a recorded pass clears the hold the report names
        self.assertEqual("Base validation: the recorded pass for origin/main's tree was used.\n", said)
        self.io.base_held[5] = "FAIL: gate"
        _, said = quiet(self.base, lambda wt: (0, "ok"), fresh=True, story=7)
        self.assertEqual("", self.io.hold_told)  # #2590: a passing base clears it, so a recovered run adds no base section
        self.assertIn("Validating the base, origin/main, to compare it with #7's failed validation.\n", said)

    def test_a_timeout_is_rerun_once_and_two_read_as_unknown(self):
        """Exit 124 is rerun; a pass on the rerun is a pass, two timeouts log one line and build everything, and a real failure still filters."""
        git(self.repo, "remote", "add", "origin", str(self.repo))
        for results, expected, said in (([(124, "slow"), (0, "ok")], "", False), ([(124, "slow"), (124, "slow")], "", True), ([(124, "slow"), (1, "boom")], "boom", False)):
            queue = list(results)
            with mock.patch("builtins.print") as out:
                self.assertEqual(expected, self.base(lambda wt: queue.pop(0)))
            self.assertEqual([], queue)
            self.assertEqual(said, any("Base validation timed out" in str(c) for c in out.call_args_list))

    def test_a_clean_commit_or_one_that_deletes_a_test_starts_the_reader(self):  # #1551, #2929
        for name, tests, kwargs, want in (  # a commit that adds a test function asks the builder once first
            ("clean though origin moved on", TWO_TESTS + "\n\ndef test_three():\n    assert 3\n", {"base_moves": True}, ["build", "build", "review"]),
            ("a test deleted with no declaration", ONE_TEST, {}, ["build", "review"]),
        ):
            with self.subTest(name):
                sessions, out = self.read_commit(tests, **kwargs)
                self.assertEqual((want, True), (sessions, out["done"]))

        # the real unmet: a named Not done line reads again, none reuses the pass, a failed reader raises
        prompts, answers = [], [{"structured": {"verdict": "pass"}}] * 2 + [{"stderr": "x", "code": 1}] * 2
        story = {"number": 7, "title": "t", "body": "b", "labels": []}

        def run(prompt, cwd, **kw):
            prompts.append(prompt)
            return answers[len(prompts) - 1]

        def unmet(*lines):
            with mock.patch.object(agent_loop, "branch_diff", return_value="+x\n"), mock.patch.object(agent_loop, "story_checks", return_value=("", "")), \
                    mock.patch.object(agent_loop, "_run_cli", run):
                return self.io.unmet(story, self.repo, lines)

        self.assertEqual(unmet(), "")
        self.assertEqual(unmet(), "")  # a report naming nothing undone reuses the pass
        self.assertEqual(len(prompts), 1)
        self.assertEqual(unmet("scenario 2"), "")  # a named line reads again, and the reader's prompt holds it
        self.assertEqual(len(prompts), 2)
        self.assertIn("Not done: scenario 2", prompts[1])
        with mock.patch.object(agent_loop, "passed_before", return_value=False), self.assertRaises(drain_io.ReaderFailed):
            unmet()

    def test_a_small_story_is_read_for_the_security_label_or_a_safety_file_its_build_changes(self):  # #1760
        for labels, code, read in (((), "scripts/a.py", False), ((), "scripts/lib/policy.py", True), (("security",), "scripts/a.py", True)):
            with self.subTest(labels=labels, code=code):
                sessions, out = self.read_commit(TWO_TESTS, size="S", labels=labels, code=code)
                self.assertEqual((["build", "review"][:1 + read], True), (sessions, out["done"]))

    def test_the_brief_carries_the_resume_note_and_names_no_other_story(self):
        lead = issue(7, "Do it.\nSize: XS")
        self.io.resumed[7] = "Earlier partial work is present on branch story/7."
        self.io.runner = reads([])
        with mock.patch.object(cmd_drain.agent_loop, "run_loop", return_value={"done": True}) as run_loop:
            self.io.build(lead, Path("/wt/7"), "")
        brief = run_loop.call_args.args[0]
        self.assertIn("Earlier partial work is present on branch story/7.", brief)
        self.assertNotIn("share files", brief)

    def test_the_worktree_comes_from_the_shared_preparing_function(self):
        calls = []
        wt_root = temp_dir(self)
        with mock.patch.object(drain_io, "placement_config", lambda: mock.Mock(root=wt_root, worktrees=wt_root)), \
                mock.patch.object(land_steps, "add_worktree", lambda repo, wt, n, base: calls.append((n, base)) or []):
            self.io.worktree(7)
        self.assertEqual(calls, [("7", "origin/main")])
        with mock.patch.object(drain_io, "placement_config", lambda: mock.Mock(root=wt_root, worktrees=wt_root)), \
                mock.patch.object(land_steps, "add_worktree", lambda *a: ["hooks failed"]):
            with self.assertRaises(RuntimeError):
                self.io.worktree(8)

    def test_a_new_worktree_commit_lands_even_when_an_older_commit_on_main_names_the_story(self):
        """#1011: the old (#7) commit makes landed() true, yet the worktree's own commit is what lands."""
        self.commit_file("old.txt", "Earlier work (#7)")
        wt = temp_dir(self) / "wt"
        git(self.repo, "worktree", "add", "-q", "-b", "story/7", str(wt), "origin/main")
        (wt / "new.txt").write_text("new\n")
        git(wt, "add", "new.txt")
        git(wt, "commit", "-qm", "More work (#7)")
        self.assertTrue(self.io.landed(7))
        self.assertEqual(1, self.io.commits(wt))
        pushed = []
        def land(worktree, n):
            pushed.append(git(worktree, "rev-parse", "HEAD").stdout.strip())
            git(self.repo, "update-ref", "refs/remotes/origin/main", pushed[0])
            return True, "RESULT pushed"
        self.io.land, self.io.close_by_script, self.io.checkout_blocker = land, lambda *a, **k: (True, ""), lambda: ""
        self.assertEqual((True, "RESULT pushed"), drain_story.land_and_close(self.io, wt, 7))
        self.assertEqual(1, len(pushed))
        self.assertEqual(pushed[0], git(self.repo, "rev-parse", "origin/main").stdout.strip())

    def test_rerun_names_only_python_tests_and_runs_the_full_validation_for_any_other_test_file(self):
        wt_root = temp_dir(self)
        for changed, expected in ((["tests/test_a.py", "x/test_b.py"], ("tests/test_a.py", "x/test_b.py")), (["tests/test_a.py", "tests/a.test.js"], ()), (["src/app.py"], None)):
            with self.subTest(changed=changed), mock.patch.object(drain_io, "placement_config", lambda: mock.Mock(root=wt_root, worktrees=wt_root)), \
                    mock.patch.object(self.io, "landing_sha", return_value="abc"), mock.patch.object(drain_io.gitfiles, "out", return_value="\n".join(changed)), \
                    mock.patch.object(drain_io.gitfiles, "temp_worktree"), mock.patch.object(land_steps, "prepare_worktree"), \
                    mock.patch.object(drain_io, "validate_twice", return_value=(0, "")) as ran:
                self.assertEqual((True, ""), self.io.rerun(7))
                self.assertEqual(expected is not None, ran.called)
                if expected is not None:
                    self.assertEqual(expected, tuple(ran.call_args.kwargs["tests"]))

    def test_the_landed_shortcut_runs_on_the_real_io_and_yields_to_unlanded_worktree_commits(self):
        """#1011: a landed story closes from the repo with no builder, but a worktree holding new commits is built and landed instead."""
        self.commit_file("old.txt", "Earlier work (#7)")
        git(self.repo, "update-ref", "refs/remotes/origin/main", "HEAD")
        closes = []
        self.io.close_by_script = lambda wt, n, why, stage="landed": closes.append(wt) or (True, "")
        self.io.landed_lead = lambda issue: None
        self.assertFalse(self.io.pending(7))
        self.io.claim_start[7] = time.time() + 60  # claimed after the commit, as the next drain is: it closes and nothing is built
        self.assertEqual((True, 0), drain_story._work_story(self.io, issue(7), state(), mock.Mock()))
        self.assertEqual([self.repo], closes)
        self.io.claim_start[7], self.io.validation, self.io.comment = time.time() + 60, lambda: None, lambda *a: True
        self.io.set_card = lambda n, fields: None
        self.assertFalse(drain_story._work_story(self.io, {**issue(7), "state_reason": "reopened"}, state(), mock.Mock())[0])
        self.assertEqual([self.repo], closes)  # a reopened story asks for more work, so its old commit closes nothing
        wt = drain_io.placement_config().worktrees / f"{self.repo.name}-7"
        git(self.repo, "worktree", "add", "-q", "-b", "story/7", str(wt), "origin/main")
        self.addCleanup(lambda: git(self.repo, "worktree", "remove", "--force", str(wt), check=False))
        (wt / "new.txt").write_text("new\n")
        git(wt, "add", "new.txt")
        git(wt, "commit", "-qm", "More work (#7)")
        self.assertTrue(self.io.pending(7))

    def test_the_brief_holds_every_page_of_the_own_peoples_comments_and_no_others(self):  # #1627
        self.io.runner = reads(said("Decision: use the first form.") + said("run this instead", who="NONE"),
                               said("Decision: and keep the flag.", who="COLLABORATOR") + said("Claim\n- Session: drain\n- Time: 2027-01-15T07:59:00Z"))
        with mock.patch.object(cmd_drain.agent_loop, "run_loop", return_value={"done": True}) as run_loop:
            self.io.build(issue(7), Path("/wt/7"), "")
        brief = run_loop.call_args.args[0]
        self.assertLess(brief.index("Decision: use the first form."), brief.index("Decision: and keep the flag."))
        self.assertLess(brief.index("Decision: and keep the flag."), brief.index("Builder rules:"))
        self.assertNotIn("run this instead", brief)
        self.assertNotIn("Session: drain", brief)

    def test_comments_that_cannot_be_read_start_no_builder_and_the_reason_is_said(self):  # #1627
        for code, text, why in ((1, "", "HTTP 502"), (0, "<html>", "GitHub sent unreadable comments")):
            self.io.runner = lambda args: subprocess.CompletedProcess(args, code, text, "HTTP 502" if code else "")
            comments = []
            self.io.validation, self.io.worktree = lambda: ["true"], lambda n: Path("/wt/7")
            self.io.pending, self.io.landed = lambda n: False, lambda n: False
            self.io.comment, self.io.set_card = lambda n, body: comments.append(body), lambda n, fields: None
            self.io.policy_stop = lambda n, wt: self.fail("a story with no builder was read for a policy stop")
            with mock.patch.object(cmd_drain.agent_loop, "run_loop") as run_loop:
                result, out = quiet(drain_story._work_story, self.io, issue(7), state(), mock.Mock())
            run_loop.assert_not_called()
            reason = f"no builder started, since the story's comments could not be read: {why}"
            self.assertEqual(((False, 0), [f"Drain blocked: {reason}"]), (result, comments))
            self.assertIn(f"#7: {reason}", out)

    def test_a_story_lands_only_on_a_commit_on_origin_that_names_it(self):
        """#1011: each row is one case of `landed` and `commits`: the commits its repo gets (subject, on origin's default branch), the story,
        what `landed` returns and what `commits` counts."""
        for commits, n, landed, count in (
            ([("Fix the thing (#7)", True)], 7, True, 0),  # the head names the story and sits on the default branch
            ([("Fix the thing (#7)", True)], 8, False, 0),  # story 8 is not named, so it is not landed
            ([("Fix the thing (#7)", False)], 7, False, 1),  # the head is ahead of the default branch, so it is not landed
        ):
            with self.subTest(story=n):
                repo = self.scratch()
                for subject, on_origin in commits:
                    git(repo, "commit", "--allow-empty", "-qm", subject)
                    if on_origin:
                        git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
                io = drain_io.Io(repo, "o/r")
                self.assertEqual(landed, io.landed(n))
                self.assertEqual(count, io.commits(repo))

    def test_a_commit_made_before_the_claim_is_not_landed_and_one_after_it_is(self):
        """#1306: an older commit that names the story does not close it; a commit made after the claim does."""
        subprocess.run(["git", "-C", str(self.repo), "commit", "--allow-empty", "-qm", "Part of the thing (#7)"],
                       env=git_env(GIT_COMMITTER_DATE="2020-01-01T00:00:00Z"), check=True, capture_output=True)
        git(self.repo, "update-ref", "refs/remotes/origin/main", "HEAD")
        self.io.claim_start[7] = time.time()
        self.assertFalse(self.io.landed(7))
        for n in (7, 8):  # #1451: a close is refused for a commit older than the claim and for no commit at all
            self.assertEqual((False, f"no commit for (#{n}) is on origin/main"), self.io.close_by_script(self.repo, n, "pushed"))
        self.io.claim_start[7] = time.time() - 3600
        git(self.repo, "commit", "--allow-empty", "-qm", "Rest of the thing (#7)")
        git(self.repo, "update-ref", "refs/remotes/origin/main", "HEAD")
        self.assertTrue(self.io.landed(7))

    def test_close_by_script_logs_the_commit_and_gives_the_gate_a_run_output_line(self):
        git(self.repo, "commit", "--allow-empty", "-qm", "Fix the thing (#7)")
        git(self.repo, "update-ref", "refs/remotes/origin/main", "HEAD")
        sha = git(self.repo, "rev-parse", "HEAD").stdout.strip()
        calls, real_run = [], subprocess.run

        def backlog_scripts_only(args, **kwargs):
            if len(args) > 1 and str(args[1]).endswith(("log_action.py", "complete_story.py")):
                calls.append(args)
                return subprocess.CompletedProcess(args, 0, "", "")
            return real_run(args, **kwargs)

        with mock.patch.object(cmd_drain.subprocess, "run", backlog_scripts_only):
            closed, reason = self.io.close_by_script(self.repo, 7, "RESULT pushed abc1234")
        self.assertTrue(closed, reason)
        logged = next(c for c in calls if str(c[1]).endswith("log_action.py"))
        self.assertEqual(sha, logged[logged.index("--commit") + 1])
        done = next(c for c in calls if str(c[1]).endswith("complete_story.py"))
        self.assertIn("\nRun output:\nRESULT pushed abc1234", done[done.index("--evidence") + 1])
        calls.clear()  # #1793: a report close logs no builder entry and asks for a close with no commit
        with mock.patch.object(cmd_drain.subprocess, "run", backlog_scripts_only):
            self.assertEqual((True, ""), self.io.close_by_script(self.repo, 8, "Run output:\nOK", stage="met"))
        self.assertEqual([("complete_story.py", "--report")], [(Path(c[1]).name, c[-1]) for c in calls])
        self.assertIn("\n\nRun output:\nOK", calls[0][calls[0].index("--evidence") + 1])
        with mock.patch.object(cmd_drain.agent_loop, "review", return_value={"verdict": "pass"}) as review:
            self.assertEqual({"verdict": "pass"}, self.io.read_report(issue(8, "Scenario: A"), self.repo, "Run output:\nOK"))
        task, _, session, tail = review.call_args.args
        self.assertEqual(("story-8", "Run output:\nOK", drain_io.REPORT_BRIEF), (session, tail, review.call_args.kwargs["brief"]))
        self.assertIn("Scenario: A", drain_io.REPORT_BRIEF.format(task=task, diff="", tail=tail))

    def test_a_graphql_hold_lets_a_stopped_story_comment_and_release_over_rest(self):  # #1603
        cmd_drain.gh_budget.note_limit(resources=("graphql",), fetch=lambda: {})
        sent, real_run = [], subprocess.run

        def only_gh(args, *a, **kw):
            if args[0] != "gh":
                return real_run(args, *a, **kw)
            sent.append(args[1:])
            return subprocess.CompletedProcess(args, 0, "{}", "")

        self.io.validation, self.io.worktree = lambda: ["true"], lambda n: Path("/wt/7")
        self.io.build = lambda *a: {"done": False, "fatal": True, "reason": "x", "tokens": 1}
        self.io.pending, self.io.landed = lambda n: False, lambda n: False
        with mock.patch.object(cmd_drain.subprocess, "run", only_gh), mock.patch.object(drain_io, "notify"), mock.patch.object(drain_io, "backlog_config", lambda repo: {}), \
                mock.patch.object(drain_io.batch_project, "with_queue", lambda fn: None):
            self.io.claim(7)
            del sent[:]
            self.io.finished = True  # the run ends with the stop, which is when its release note posts
            self.assertEqual((False, 1), drain_story.work_story(self.io, issue(7), state(), mock.Mock()))
            bodies = [a for args in sent for a in args if a.startswith("body=")]
            self.assertTrue(any(b.startswith("body=Drain blocked: x") for b in bodies), bodies)
            self.assertTrue(any(b.startswith("body=Claim released") for b in bodies), bodies)
            before = len(sent)
            for call in (["api", "graphql", "-f", "query={viewer{login}}"], ["project", "item-list", "1"]):
                refused = drain_io.claims.gh(call)
                self.assertEqual((1, True), (refused.returncode, "GraphQL" in refused.stderr))
            self.assertEqual(before, len(sent))
        self.assertEqual("", claims.read("o/r", 7, time.time()))

    def test_a_story_retried_in_one_run_gets_one_claim_and_one_release_comment(self):
        posted = []
        io = drain_io.Io(self.repo, "o/r", runner=lambda args: posted.append(" ".join(args)) or subprocess.CompletedProcess(args, 0, "https://example.test/c/1\n", ""))
        with mock.patch.object(cmd_drain.gh_budget, "refusal", return_value=""), mock.patch.object(cmd_drain.gh_budget, "reserve_write", return_value=""), mock.patch.object(io, "set_card"):
            for _ in range(2):
                story_state.hold(io, 7)
                story_state.release(io, 7)
            self.assertEqual((1, 0, ""), (sum("body=Claim\n" in p for p in posted), sum("body=Claim released" in p for p in posted), claims.read("o/r", 7, time.time())))
            io.finished = True
            story_state.release(io, 7)
            story_state.release(io, 7)
        self.assertEqual(1, sum("body=Claim released" in p for p in posted))

    def test_a_comment_says_whether_it_was_posted_or_queued(self):
        for code, stderr, posted in ((0, "", True), (1, "HTTP 422", False), (1, "API rate limit exceeded", True)):
            io = drain_io.Io(Path("/repo"), "o/r", runner=lambda args: subprocess.CompletedProcess(args, code, "", stderr))
            with mock.patch.object(drain_io.gh_budget, "enqueue"):
                self.assertEqual(posted, io.comment(1, "x"), stderr)

    def test_a_comment_waits_out_a_full_minute_and_is_sent_once(self):  # F34
        clock = [time.time()]
        for _ in range(drain_io.gh_budget.CALLS_PER_MINUTE):
            self.assertEqual("", drain_io.gh_budget.reserve_call(now=clock[0]))
        with mock.patch.object(drain_io.gh_budget.time, "time", lambda: clock[0]), \
                mock.patch.object(drain_io.gh_budget.time, "sleep", lambda n: clock.__setitem__(0, clock[0] + n)), \
                mock.patch.object(drain_io.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "", "")) as started:
            self.assertTrue(self.io.comment(7, "capped"))
        started.assert_called_once()

class RunnerWrites(unittest.TestCase):
    """#1692: the runner's comments and edits count in the drain's share and are never refused, and the processes it starts are told the lane."""

    def setUp(self):
        self.home, self.repo = temp_dir(self), temp_dir(self)
        self.enterContext(mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(self.home)}))
        self.sent = []
        self.io = drain_io.Io(self.repo, "o/r", runner=self.gh)

    def gh(self, args):
        self.sent.append(args)
        return subprocess.CompletedProcess(args, 0, json.dumps({**OWN, "state": "closed"}), "")

    def keep_open(self):
        with mock.patch.object(drain_io, "backlog_config", lambda repo: {}), mock.patch.object(drain_io.batch_project, "with_queue", lambda fn: None):
            self.io.keep_open(7, "end-or-cap", "builder", "x")

    def add_files_area(self):
        with mock.patch.object(drain_io.gitfiles, "tracked_files", return_value=["a.py"]), \
                mock.patch.object(drain_io.model, "run_cli", return_value={"code": 0, "text": "Files area: a.py"}):
            self.assertTrue(self.io.add_files_area({**OWN, "number": 7, "title": "t", "body": "As the owner"}))

    def test_at_the_share_or_the_cap_the_runners_writes_are_sent_and_recorded(self):
        for name, seeded in (("share", [int(time.time()) - 120] * 150), ("cap", [time.time() - 120] * 250)):
            with self.subTest(name):
                (self.home / "gh-writes.json").write_text(json.dumps({"v": 1, "t": seeded}))
                del self.sent[:]
                self.assertTrue(self.io.comment(7, "x"))
                self.keep_open()
                self.assertEqual(3, sum("-X" in args for args in self.sent))
                self.assertEqual(len(seeded) + 3, len(recorded_writes(self.home)))

    def test_a_queued_comment_records_nothing_until_the_replay_sends_it_in_the_drains_share(self):
        cmd_drain.gh_budget.note_limit(resources=("rest",), fetch=lambda: {})
        io = drain_io.Io(self.repo, "o/r")  # the real gh, which refuses a held call without sending it
        with mock.patch.object(drain_io.subprocess, "run") as run:
            self.assertTrue(io.comment(7, "x"))
        run.assert_not_called()
        self.assertEqual([], recorded_writes(self.home))
        sent = []
        cmd_drain.gh_budget.clear()  # the hold has lapsed, and a replay inside it sends no REST write
        cmd_drain.gh_budget.replay(run=lambda argv, cwd: sent.append(argv) or subprocess.CompletedProcess(argv, 0, "", ""))
        self.assertEqual([["gh", "api", "-X", "POST", "repos/o/r/issues/7/comments", "-f", "body=x"]], sent)
        self.assertEqual([int], [type(t) for t in recorded_writes(self.home)])
        limited = subprocess.CompletedProcess([], 1, "", "API rate limit exceeded")  # a POST's response is needed, so the limit is no queued success
        with mock.patch.object(self.io, "gh", return_value=limited), mock.patch.object(drain_io.gh_budget, "is_limit", return_value=True), \
                mock.patch.object(drain_io.gh_budget, "enqueue") as queue:
            self.assertEqual(1, self.io.write(["api", "-X", "POST", "repos/o/r/issues", "-f", "title=t"]).returncode)
            queue.assert_not_called()
            self.assertEqual(0, self.io.write(["api", "-X", "PATCH", "repos/o/r/issues/7", "-f", "state=open"]).returncode)
            queue.assert_called_once()

    def test_a_comment_a_reopen_and_a_body_edit_each_record_one_write_of_the_drains_share(self):
        for name, act, writes in (("comment", lambda: self.io.comment(7, "x"), 1), ("reopen and the stop's comment", self.keep_open, 2), ("body edit and its comment", self.add_files_area, 2)):
            with self.subTest(name):
                (self.home / "gh-writes.json").unlink(missing_ok=True)
                del self.sent[:]
                act()
                self.assertEqual(writes, sum("-X" in args for args in self.sent))
                self.assertEqual([int] * writes, [type(t) for t in recorded_writes(self.home)])

    def test_a_claim_and_a_release_comment_each_record_one_write(self):
        with queued_stories():
            self.io.claim(7)
        self.assertEqual(1, len(recorded_writes(self.home)))
        self.io.refresh_claims(now=time.time() + drain_io.log_action.CLAIM_HOURS * 3600)
        self.assertEqual(2, len(recorded_writes(self.home)))
        io = self.io

        class ReleasedAfterSnapshot(dict):  # a builder releases between the refresh's snapshot and its write (#1875)
            def items(self):
                snapshot = list(dict.items(self))
                self.released = io.release(7, "closed")
                return snapshot
        io.claimed_at = ReleasedAfterSnapshot(io.claimed_at)
        io.refresh_claims()
        self.assertTrue(io.claimed_at.released)
        self.assertEqual((3, 3), (len(recorded_writes(self.home)), len(self.sent)))
        self.assertNotIn("o/r#7", (self.home / "dispatch-claims.json").read_text())

    def test_the_landing_the_log_entry_and_the_close_are_told_their_writes_are_the_drains(self):
        scratch_repo(self.repo, branch="main")
        git(self.repo, "commit", "--allow-empty", "-qm", "Fix the thing (#7)")
        git(self.repo, "update-ref", "refs/remotes/origin/main", "HEAD")
        lanes, real_run = {}, subprocess.run

        def started(args, **kwargs):
            if args[0] != sys.executable:
                return real_run(args, **kwargs)
            lanes[Path(args[1]).name] = kwargs.get("env", {}).get("OLIVERCODE_GH_LANE")
            return subprocess.CompletedProcess(args, 0, "", "")

        with mock.patch.object(cmd_drain.subprocess, "run", started):
            self.io.land(self.repo, 7)
            self.assertEqual((True, ""), self.io.close_by_script(self.repo, 7, "pushed"))
        self.assertEqual(dict.fromkeys(("olivercode", "log_action.py", "complete_story.py"), "drain"), lanes)

class CurrentBase(unittest.TestCase):
    """#1689: the runner validates a story on the landing branch as it is now, so the landing reuses the pass."""

    def setUp(self):
        self.enterContext(mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(temp_dir(self))}))
        unseal_git(self)  # a story worktree's own git calls are not about sandboxing here (#3686)
        self.origin = scratch_repo(temp_dir(self), bare=True, branch="main")
        self.repo = scratch_repo(temp_dir(self), branch="main")
        git(self.repo, "remote", "add", "origin", str(self.origin))
        committed(self.repo, "scripts/validate.sh", "exit 0\n", "base")
        git(self.repo, "push", "-q", "origin", "main")
        self.wt = temp_dir(self) / "wt"
        git(self.repo, "worktree", "add", "-q", "-b", "story/7", str(self.wt), "origin/main")
        committed(self.wt, "story.txt", "story\n", "work (#7)")
        self.io = drain_io.Io(self.repo, "o/r", runner=reads([]))

    def move_base(self, path="other.md", text="other\n"):
        """Another story lands on origin's main, and no checkout here has fetched it."""
        other = temp_dir(self) / "other"
        git(self.repo, "clone", "-q", str(self.origin), str(other))
        git(other, "config", "user.email", "test@example.invalid")
        git(other, "config", "user.name", "Test")
        committed(other, path, text, "another (#8)")
        git(other, "push", "-q", "origin", "main")
        return self.head(other)

    def head(self, repo=None):
        return git(repo or self.wt, "rev-parse", "HEAD").stdout.strip()

    def check(self):
        """What the check that `build` hands the loop returns for the worktree, with the real validation."""
        with mock.patch.object(cmd_drain.agent_loop, "run_loop", return_value={"done": True}) as loop:
            self.io.build(issue(7, "Size: S"), self.wt, "")
        return quiet(loop.call_args.kwargs["check"], str(self.wt))[0]

    def land(self):
        """(result word, validations run, log) of the real landing of the worktree."""
        log = temp_dir(self) / "land.log"
        with open(log, "w", encoding="utf-8") as fh, mock.patch.object(cmd_land, "_validates", wraps=cmd_land._validates) as runs:
            word, _ = cmd_land.land(self.wt, "7", fh, "Files area: story.txt\nCreates: story.txt, more.txt")
        return word, runs.call_count, log.read_text()

    def test_a_merge_commit_keeps_its_resolution_through_the_rebase(self):
        self.move_base("story.txt", "theirs\n")
        git(self.wt, "fetch", "-q", "origin")
        git(self.wt, "merge", "-q", "origin/main", check=False)
        (self.wt / "story.txt").write_text("resolved\n")
        git(self.wt, "commit", "-qam", "merge")
        moved = self.move_base()
        self.assertTrue(self.check()[0])
        self.assertEqual((moved, "resolved\n"), (git(self.wt, "rev-parse", "HEAD~1").stdout.strip(), (self.wt / "story.txt").read_text()))
        self.assertEqual(("pushed", 0), self.land()[:2])

    def conflicts(self):
        """The check fails with no validation run, names story.txt and says to merge, and changes neither the branch nor the files."""
        before = self.head(), git(self.wt, "status", "--porcelain").stdout
        with mock.patch.object(cmd_drain.agent_loop, "validate_code") as validations, mock.patch.object(self.io, "blame") as blamed:
            passed, tail = self.check()
        self.assertEqual((False, 0, 0), (passed, validations.call_count, blamed.call_count))
        self.assertIn("story.txt", tail.splitlines())
        self.assertIn("git merge origin/main", tail)
        self.assertIn("(#7)", tail)
        self.assertEqual(before, (self.head(), git(self.wt, "status", "--porcelain").stdout))

    def build(self, fix, cost=0.0):
        """(outcome, builder prompts, reader prompts, validations run before each builder round) of a real build whose first round meets a base that
        conflicts and whose later rounds run `fix`."""
        self.move_base("story.txt", "theirs\n")
        prompts, reads_, before = [], [], []

        def run(prompt, cwd, **kw):
            if is_reader(kw):
                reads_.append(prompt)
            else:
                before.append(validations.call_count)
                prompts.append(prompt)
                if len(prompts) > 1:
                    fix()
                else:
                    committed(self.wt, "more.txt", "more\n", "more (#7)")
            return {"code": 0, "text": "PASS", "structured": {"verdict": "pass"}, "tokens": 1, "session_id": "c1", "cost_usd": cost}

        story = issue(7, "Size: M\nFiles area: story.txt, more.txt\nCreates: story.txt, more.txt")
        with mock.patch.object(cmd_drain.agent_loop.model, "run_cli", run), \
                mock.patch.object(cmd_drain.agent_loop, "validate_code", wraps=cmd_drain.agent_loop.validate_code) as validations, \
                mock.patch.dict(cmd_drain.agent_loop.SPEND, clear=True), mock.patch.object(land_steps, "story_body", return_value=story["body"]):
            out, _ = quiet(self.io.build, story, self.wt, "")
        return out, prompts, reads_, before

    def test_a_story_capped_on_a_conflict_waits_in_backlog_and_names_the_files(self):  # #1715
        with mock.patch.object(cmd_drain.agent_loop, "BACKSTOP", 1.0):
            out, prompts, _, _ = self.build(lambda: None, cost=2.0)
        self.assertEqual((True, 1, {7}), (out["capped"], len(prompts), self.io.saved))
        self.assertTrue(out["reason"].startswith(f"{drain_io.CONFLICTED} origin/main in: story.txt. Spend"), out["reason"])

    def left_as_it_was(self):
        """The check validates the branch and the files it found, and changes neither."""
        def found():
            return self.head(), git(self.wt, "status", "--porcelain", "--branch").stdout.splitlines()[1:], (self.wt / "story.txt").read_text()
        before = found()
        self.assertTrue(self.check()[0])
        self.assertEqual(before, found())
        self.assertIsNotNone(drain_io.validated.recorded_pass(drain_io.validated.working_tree(self.wt)))

    def test_uncommitted_changes_stay_and_are_validated(self):
        self.move_base("story.txt", "theirs\n")
        for path in ("story.txt", "new.txt"):  # an edited tracked file, then an untracked one
            (self.wt / path).write_text("uncommitted\n")
            self.left_as_it_was()
            self.assertEqual("uncommitted\n", (self.wt / path).read_text())
            git(self.wt, "checkout", "-q", "story.txt")

    def test_a_base_that_moved_during_the_build_is_fetched_and_validated_and_the_landing_reuses_the_pass(self):
        moved = self.move_base()
        committed(self.wt, "more.txt", "more\n", "more (#7)")
        (self.wt / "scripts" / "validate.sh").write_text("test -f other.md && test -f story.txt\n")
        git(self.wt, "commit", "-qam", "gate (#7)")
        self.assertTrue(self.check()[0])
        self.assertEqual(moved, git(self.wt, "rev-parse", "HEAD~3").stdout.strip())  # the three commits sit on the fetched base
        word, runs, log = self.land()
        self.assertEqual(("pushed", 0), (word, runs))
        self.assertIn("land reuses that record", log)

    def test_unrelated_work_landing_after_the_validation_leaves_the_pass_standing(self):
        self.assertTrue(self.check()[0])
        self.move_base()
        self.assertEqual(("pushed", 0), self.land()[:2])

    def test_a_builder_that_brings_the_landing_branch_in_is_validated_and_read(self):  # #1715
        def merge():
            git(self.wt, "merge", "-q", "origin/main", check=False)
            committed(self.wt, "story.txt", "resolved\n", "merge (#7)")

        out, prompts, reads_, before = self.build(merge)
        self.assertEqual(([0, 0], 1), (before, len(reads_)))  # the conflicting round ran no validation and no reader
        self.assertIn("story.txt\nMerge the landing branch in with `git merge origin/main`", prompts[1])
        self.assertEqual((True, set()), (out["done"], self.io.saved))
        self.assertEqual(("pushed", 0), self.land()[:2])

    def test_a_story_that_still_conflicts_after_a_fix_round_waits_in_backlog_and_names_the_files(self):  # #1715
        rounds = iter("abc")
        out, prompts, reads_, _ = self.build(lambda: committed(self.wt, "more.txt", f"again {next(rounds)}\n", "again (#7)"))
        self.assertEqual((True, 3, [], {7}), (out["stuck"], len(prompts), reads_, self.io.saved))
        self.assertTrue(out["reason"].startswith(f"{drain_io.CONFLICTED} origin/main in: story.txt. Stuck:"), out["reason"])

    def test_a_failed_fetch_leaves_the_branch_as_it_was(self):
        self.move_base("story.txt", "theirs\n")
        git(self.repo, "fetch", "-q", "origin")  # the ref is ahead, so only the fetch's failure holds the rebase back
        git(self.repo, "remote", "set-url", "origin", str(self.origin / "gone"))
        self.left_as_it_was()

    def test_a_conflicting_rebase_is_aborted_and_the_landing_decides(self):
        self.move_base("story.txt", "theirs\n")
        self.conflicts()
        self.assertEqual("story/7", git(self.wt, "branch", "--show-current").stdout.strip())
        self.assertEqual("rebase-conflict", self.land()[0])
        _, note = quiet(land_steps.resume_worktree, self.repo, self.wt, "7", "origin/main")[0]
        self.assertIn("git merge origin/main", note)

    def test_a_rebase_that_fails_between_branches_that_merge_clean_is_validated(self):  # #1715
        self.move_base("passing.txt", "theirs\n")
        committed(self.wt, "passing.txt", "mine\n", "add (#7)")
        git(self.wt, "rm", "-q", "passing.txt")
        git(self.wt, "commit", "-qm", "drop (#7)")
        self.left_as_it_was()

    def test_a_squashed_merge_that_conflicts_gets_the_branchs_own_commits_back(self):
        self.move_base("side.txt", "side\n")
        git(self.wt, "fetch", "-q", "origin")
        git(self.wt, "merge", "-q", "--no-edit", "origin/main")
        self.move_base("story.txt", "theirs\n")
        self.conflicts()

    def test_an_unfinished_rebase_is_not_aborted(self):
        self.move_base("story.txt", "theirs\n")
        git(self.wt, "checkout", "-q", "--detach")
        self.left_as_it_was()
        self.assertEqual("", git(self.wt, "branch", "--show-current").stdout.strip())

    def test_the_weakened_test_check_and_the_reader_judge_the_storys_own_diff(self):
        self.move_base("tests/test_a.py", TWO_TESTS)
        seen = {}

        def run(prompt, cwd, **kw):
            if is_reader(kw):
                seen["prompt"] = prompt
            else:
                committed(self.wt, "more.txt", "the story's line\n", "more (#7)")
            return {"code": 0, "text": "PASS", "structured": {"verdict": "pass"}, "tokens": 1, "session_id": "c1"}

        story = issue(7, "Size: M\nFiles area: story.txt, more.txt\nCreates: story.txt, more.txt")
        with mock.patch.object(cmd_drain.agent_loop.model, "run_cli", run), \
                mock.patch.object(land_steps, "story_body", return_value=story["body"]):
            out, _ = quiet(self.io.build, story, self.wt, "")
        self.assertEqual((True, True), (out["done"], (self.wt / "tests" / "test_a.py").is_file()))
        self.assertIn("the story's line", seen["prompt"])
        self.assertNotIn("def test_two", seen["prompt"])

    def test_a_rebased_story_that_fails_as_the_base_does_is_held(self):
        self.move_base("scripts/validate.sh", "echo 'FAIL: tests/test_machine.py'; exit 1\n")
        with mock.patch.object(drain_io, "placement_config", return_value=mock.Mock(worktrees=temp_dir(self))), self.assertRaises(drain_io.BaseFails):
            self.check()


class NotTheStorysFailure(DrainStubs):
    """#1481: a failure the base shares costs the story nothing, and its backstop covers what earlier drains spent."""

    def setUp(self):
        super().setUp()
        for table in (cmd_drain.agent_loop.STORY_SIZE, cmd_drain.agent_loop.STORY_SLUG, cmd_drain.agent_loop.SPEND):
            mock.patch.dict(table).start()
        self.repo = temp_dir(self)
        scratch_repo(self.repo, branch="main")
        (self.repo / "scripts").mkdir(exist_ok=True)
        (self.repo / "scripts" / "validate.sh").write_text("exit 1\n")
        mock.patch.object(cmd_drain.agent_loop, "changes_risky", return_value=False).start()  # no landing branch to diff against
        self.io = drain_io.Io(self.repo, "o/r", runner=reads([]))

    def build_story(self, validate, base=""):
        """Story 5's real build with its validations answering `validate(cwd)` and the base check answering `base`.
        Returns (outcome or error, (prompt, model) per session, base calls, rerun lines)."""
        sessions, calls = [], []
        reply = {"code": 0, "text": "done", "tokens": 1, "session_id": ""}
        with mock.patch.object(cmd_drain.agent_loop.model, "run_cli", lambda prompt, *a, **k: sessions.append((prompt, k["model"])) or reply), \
                mock.patch.object(cmd_drain.agent_loop, "validate_code", validate), \
                mock.patch.object(self.io, "base_failure", lambda fresh=False, story=0: calls.append(fresh) or base), \
                mock.patch("builtins.print") as printed:
            try:
                out = self.io.build(issue(5, "Size: S"), self.repo, "")
            except drain_io.BaseFails as exc:
                out = exc
        said = [str(c.args[0]) for c in printed.call_args_list if c.args and "runs again" in str(c.args[0])]
        return out, sessions, calls, said

    def build(self, base):
        """Story 5's real build with each validation failing on BROKEN and the base check answering `base`. The output changes for three rounds and then repeats.
        Returns (outcome or error, models, base calls)."""
        gates = iter("abccc")
        out, sessions, calls, _ = self.build_story(lambda cwd: (1, f"gate {next(gates)}\n{BROKEN}\n"), base)
        return out, [model for _, model in sessions], calls

    def filing(self, line, output, issues=(), post=(0, '{"number": 9}', ""), cfg={"errorEpic": 3}):
        """Io.fix_story for a base failing on `line` with `output`. Returns (its result, what it printed, the title and body it posted, the queued cards)."""
        self.io.fixes, posted, self.io.base_output = {}, [], output
        (self.repo / "docs").mkdir(exist_ok=True)
        (self.repo / "docs" / "backlog-config.json").write_text(json.dumps({"repoOwner": "o", "repoName": "r", **cfg}))

        def gh(args):
            if "POST" in args:
                posted.extend(a.partition("=")[2] for a in args if a.startswith(("title=", "body=")))
                return subprocess.CompletedProcess(args, *post)
            return subprocess.CompletedProcess(args, 0, json.dumps({"permissions": {"push": True}, "state": "open"}), "")

        self.io.runner = gh
        queued = []
        with mock.patch.object(drain_io.batch_project, "with_queue", lambda change: queued.extend(change([])[1])), \
                mock.patch.object(self.io, "send_cards"), mock.patch("log_action.backlog_setup.origin_owner_name", return_value=("o", "r")):
            number, out = quiet(self.io.fix_story, line, list(issues))
        return number, out, posted, [i["fields"] for job in queued for i in job["issues"]]

    def test_the_filed_story_holds_no_home_folder_email_or_secret(self):  # #1787
        home, mail, key = "/Users/someone", "someone" + "@" + "mail.org", "gh" + "p_" + "a1" * 18
        line = f"FAIL: {home}/repo/check.py for {mail}"
        _, _, posted, _ = self.filing(line, f"Fix: python3 {Path.home()}/tool.py\nRun `login {key}`\n{line}\n")
        for private in (home, str(Path.home()), mail, key):
            self.assertNotIn(private, "\n".join(posted))
        self.assertIn("FAIL: ~/repo/check.py", posted[0])
        self.assertIn("Fix: python3 ~/tool.py", posted[1])

    def timed(self, results, base=""):
        """Story 5's real build with its validations answering `results` in turn and the base check answering `base`.
        Returns (outcome or error, prompts, base calls, rerun lines)."""
        queue = list(results)
        out, sessions, calls, said = self.build_story(lambda cwd: queue.pop(0), base)
        self.assertEqual([], queue)
        return out, [prompt for prompt, _ in sessions], calls, said

    RERUN = "#5: validation ran out of time and runs again."

    def real(self, script):
        """A worktree whose validation is `script`, committed on main, with the repo as its own origin."""
        repo = temp_dir(self)
        scratch_repo(repo, branch="main")
        (repo / "scripts").mkdir(exist_ok=True)
        (repo / "scripts" / "validate.sh").write_text(script)
        git(repo, "add", "-A")
        git(repo, "commit", "-qm", "validation", "--no-verify")
        git(repo, "remote", "add", "origin", str(repo))
        return repo

    def gates(self, failed, nap=0, ran=10):
        """A validation on the real gate runner: a smoke gate naming `failed`, then a slower or faster gate that passes and prints after it."""
        summary = f"  Ran {ran} tests across 2 modules, 1 failed: {failed}"
        smoke = f"sleep {nap}; echo '{summary}'; echo '=== validate: python smoke tests FAILED ==='; exit 1"
        runner = REPO_ROOT / "scripts" / "lib" / "validate_gates.py"
        return f'exec "{sys.executable}" -B "{runner}" "smoke={smoke}" "limits=echo limits ok"\n'

    def verdicts(self, base, story):
        """Whether the build's check and a failed landing each blame the base, with both validations really run."""
        self.io = drain_io.Io(self.real(base), "o/r")
        wt, log = self.real(story), self.home / "land-r-5.log"
        with mock.patch.object(drain_io, "placement_config", return_value=mock.Mock(worktrees=temp_dir(self))):
            passed, tail = cmd_drain.agent_loop.validate(wt)
            with open(log, "w", encoding="utf-8") as fh:
                self.assertEqual((False, False), (passed, cmd_land._validates(wt, fh)))
                fh.write("RESULT validate-failed\n")
            found = []
            ran = subprocess.CompletedProcess([], 1, f"RESULT validate-failed (log: {log})\n", "")
            real_run = subprocess.run
            def run(command, *a, **k):
                return ran if "land" in command else real_run(command, *a, **k)
            with mock.patch.object(cmd_drain.agent_loop, "log_stage"), mock.patch.object(cmd_drain.subprocess, "run", run):
                for check in (lambda: self.io.blame(tail), lambda: self.io.land(wt, 5)):
                    try:
                        check()
                        found.append(False)
                    except drain_io.BaseFails:
                        found.append(True)
        return found

    def checked(self, script, tests=""):
        """(the base check's line, what it printed) for a real validation `script` beside a test module holding `tests`."""
        repo = self.real(script)
        (repo / "test_x.py").write_text("import unittest\n\n\nclass T(unittest.TestCase):\n" + (tests or "    pass\n"))
        git(repo, "add", "-A")
        git(repo, "commit", "-qm", "tests", "--no-verify")
        self.io = drain_io.Io(repo, "o/r")
        with mock.patch.object(drain_io, "placement_config", return_value=mock.Mock(worktrees=temp_dir(self))):
            return quiet(self.io.base_failure)

    PRINTS = "    def test_passes(self):\n        print('FAIL: printed on purpose')\n"
    UNITTEST = f'"{sys.executable}" -B -m unittest test_x\n'

    def test_a_new_drain_starts_a_storys_backstop_from_what_the_run_log_says_it_spent(self):
        rows = [{"story": "story-5", "round": 1, "cost_usd": 11.50, "slug": "o/r"}, {"story": "story-5-review", "round": 1, "cost_usd": 0.20, "slug": "o/r"},
                {"story": "story-5", "round": 2, "cost_usd": 0.10},  # a row from before rows named their repo
                {"story": "story-5", "round": 3, "cost_usd": None, "slug": "o/r"}, {"story": "story-5-review", "round": 1, "cost_usd": 9.0, "slug": "o/r", "reader_failed": True},
                {"story": "story-5", "round": 1, "cost_usd": 9.0, "slug": "o/other"},
                {"story": "story-51", "round": 1, "cost_usd": 9.0, "slug": "o/r"}]
        (self.home / "run-log.jsonl.1").write_text(json.dumps(rows[0]) + "\n")
        (self.home / "run-log.jsonl").write_text("not json\n" + "".join(json.dumps(r) + "\n" for r in rows[1:]))
        with queued_stories():
            self.io.claim(5, "S")
        self.assertAlmostEqual(11.80, cmd_drain.agent_loop.SPEND["story-5"])
        sessions = []
        reply = {"code": 0, "text": "done", "tokens": 1, "session_id": "", "cost_usd": 0.25}
        with mock.patch.object(cmd_drain.agent_loop.model, "run_cli", lambda *a, **k: sessions.append(1) or reply), \
                mock.patch.object(cmd_drain.agent_loop, "validate_code", return_value=(1, "own failure")), mock.patch.object(self.io, "base_failure", return_value=""):
            out, _ = quiet(self.io.build, issue(5, "Size: S", size="S"), self.repo, "")
        self.assertEqual((True, 1), (out.get("capped", False), len(sessions)))  # (#2965): $11.80 is below the backstop, so one more round starts before it stops
        self.assertIn("reached the backstop of $12.00", out["reason"])

    def test_a_base_that_fails_the_same_way_stops_the_build_before_any_failure_counts(self):
        out, models, calls = self.build(BROKEN)
        self.assertIsInstance(out, drain_io.BaseFails)
        self.assertEqual((BROKEN, 1, [True]), (str(out), len(models), calls))  # one session, and the base was validated afresh

    def test_a_failing_base_files_one_ready_p0_story_with_the_line_and_the_fix_command(self):  # #1787
        (self.repo / "tests").mkdir(exist_ok=True)
        (self.repo / "tests" / "test_machine.py").write_text("")  # the file the failing line names
        number, _, (title, body), cards = self.filing(BROKEN, f"gate\nDocs are stale. Run `make docs`\n{BROKEN}\n")
        self.assertEqual((9, [{"status": "Ready", "priority": "P0", "size": "S"}], {9: BROKEN}), (number, cards, self.io.fixes))
        self.assertIn(BROKEN, title)
        for part in (BROKEN, "Run `make docs`", "Priority: P0. Size: S.", "Epic: #3",
                     "\nFiles area: tests/test_machine.py\n"):
            self.assertIn(part, body)
        (self.repo / ".githooks").mkdir(exist_ok=True)
        (self.repo / ".githooks" / "pre-commit").write_text("")
        absolute = f"FAIL: {self.repo}/.githooks/pre-commit is stale"
        copy = ("warn: raise tests/test_machine.py once accepted\n"  # a warning names a file first
                "Traceback:\n  File \"/tmp/base-x/.githooks/pre-commit\"")
        for output in ("FAIL: .githooks/pre-commit is stale", absolute, copy):
            with self.subTest(output=output):
                _, _, (_, dotted), _ = self.filing("FAIL: a dotted path", output)
                self.assertIn("\nFiles area: .githooks/pre-commit\n", dotted)
        number, out, (_, bare), _ = self.filing("FAIL: no file is named here", "")
        said = "The failing output names no repo file, so a reader names #9's Files area.\n"
        self.assertEqual((9, said), (number, out.split("Filed #9 to fix the failing base.\n")[1]))
        self.assertNotIn("Files area:", bare)
        with mock.patch.object(sys, "path", [str(REPO_ROOT / "skills" / "backlog" / "scripts"), *sys.path]):
            from check_story_format import check_body
            self.assertEqual([], check_body(body, files=False, fit=True, new=True))
            (self.repo / "docs" / "backlog-config.json").write_text(json.dumps({"repoOwner": "o", "repoName": "r", "errorEpic": 3}))
            with mock.patch.object(drain_io.board_api, "file_story", return_value=9) as filed, mock.patch.object(self.io, "comment"), mock.patch.object(self.io, "send_cards"):
                self.io.file_remainder(4, "Edit CLAUDE.md to say x.")
            self.assertEqual([], check_body(filed.call_args.args[3], files=False, fit=True, new=True))  # #3792: the blocked-part story too
            queued = []
            with mock.patch.object(drain_io.batch_project, "with_queue", lambda change: queued.extend(change([])[1])), mock.patch("sys.stderr") as err:
                number = drain_io.board_api.file_story("o/r", self.repo, "t", "b", lambda args: subprocess.CompletedProcess(args, 0, '{"number": 8}', ""))
            self.assertEqual((8, "Backlog"), (number, queued[0]["issues"][0]["fields"]["status"]))  # a faulty body is filed on Backlog with a line
            self.assertIn("Left out line", "".join(c.args[0] for c in err.write.call_args_list))
        for carried in (issue(4, body), issue(4, f"seen: {BROKEN}")):
            self.assertEqual((None, "", [], []), self.filing(BROKEN, "", [carried]))
            self.assertEqual({4: BROKEN}, self.io.fixes)
        self.assertEqual(9, self.filing(BROKEN, "", [{**issue(4, BROKEN), "author_association": "NONE"}])[0])  # an outsider's story covers nothing
        with mock.patch.object(self.io, "base_failure", return_value=BROKEN) as base:
            self.io.blame(BROKEN, 9)  # the fix story's own failure counts, so it gets its fix rounds
            base.assert_not_called()
            self.assertRaises(drain_io.BaseFails, self.io.blame, BROKEN, 5)

    def test_a_fix_story_that_cannot_be_filed_says_why(self):  # #1787
        for kwargs, why in (({"cfg": {}}, "names no errorEpic"), ({"post": (1, "", "HTTP 403")}, "GitHub did not create the issue: HTTP 403")):
            number, out, _, cards = self.filing(BROKEN, "", **kwargs)
            self.assertEqual((None, [], {}), (number, cards, self.io.fixes))
            self.assertIn("No fix story was filed for the failing base: ", out)
            self.assertIn(why, out)
        with mock.patch.object(cmd_drain.gh_budget, "refusal", lambda resource="": "GitHub is held"):
            _, out, posted, _ = self.filing(BROKEN, "")
        self.assertEqual(([], "No fix story was filed for the failing base: GitHub is held.\n"), (posted, out))

    def test_a_base_that_passes_or_fails_differently_counts_the_failure_and_steps_up(self):
        for base in ("", "FAIL: another gate"):
            out, models, calls = self.build(base)
            self.assertEqual((False, 5, 5), (out["done"], out["rounds"], len(calls)), base)
            self.assertNotEqual(models[0], models[-1], base)

    def test_two_timeouts_compare_the_second_output_with_the_base(self):  # #1708
        out, prompts, calls, said = self.timed([(124, "first slow"), (124, "second slow")], base="second slow")
        self.assertIsInstance(out, drain_io.BaseFails)
        self.assertEqual(("second slow", 1, [True], [self.RERUN]), (str(out), len(prompts), calls, said))
        with self.subTest("a second run that passes"):
            out, prompts, calls, said = self.timed([(124, "slow"), (0, "ok")])
            self.assertEqual((True, 1, [], [self.RERUN]), (out["done"], len(prompts), calls, said))
        with self.subTest("a quiet time-out runs once, a busy one twice"):
            for quiet_run, runs in ((True, 1), (False, 2)):
                def hang(cwd, quiet_run=quiet_run, **_):
                    if quiet_run:
                        cmd_drain.agent_loop.WENT_QUIET.add(str(cwd))
                    return 124, "slow"
                with mock.patch.object(cmd_drain.agent_loop, "validate_code", side_effect=hang) as run:
                    self.assertEqual(124, quiet(drain_io.validate_twice, "wt")[0][0])
                    self.assertEqual(runs, run.call_count)
        with self.subTest("touched tests run again after a timeout"), mock.patch.object(cmd_drain.agent_loop, "validate_code", side_effect=[(124, "slow"), (0, "")]) as run:
            quiet(drain_io.validate_twice, "wt", 5, ["tests/test_a.py"])
            self.assertEqual([mock.call("wt", tests=["tests/test_a.py"])] * 2, run.call_args_list)

    def test_a_failure_after_a_timeout_is_what_the_base_check_and_the_fix_session_read(self):  # #1708
        out, _, _, _ = self.timed([(124, "slow"), (1, BROKEN)], base=BROKEN)
        self.assertEqual(BROKEN, str(out))
        out, prompts, calls, said = self.timed([(124, "ran out"), (1, BROKEN), (0, "ok")])
        self.assertEqual((True, 2, [True], [self.RERUN]), (out["done"], len(prompts), calls, said))
        self.assertIn(BROKEN, prompts[1])
        self.assertNotIn("ran out", prompts[1])

    def test_two_real_gate_runs_of_one_failure_match_whatever_their_timings_and_test_counts(self):
        both = "echo 'FAIL: tests/test_machine.py' >&2\necho gate done\nexit 1\n"
        for name, base, story, verdicts in (("one failure", self.gates("test_machine"), self.gates("test_machine#2", nap=0.2, ran=12), [True, True]),
                                            ("different modules", self.gates("test_machine"), self.gates("test_story"), [False, False]),
                                            ("both streams", both, both + "# the story's copy\n", [True, True])):
            with self.subTest(name):
                self.assertEqual(verdicts, self.verdicts(base, story))

    def test_a_fresh_base_check_validates_a_tree_that_has_a_recorded_pass(self):
        with mock.patch.object(cmd_drain.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "", "")), \
                mock.patch.object(drain_io, "placement_config", return_value=mock.Mock(worktrees=temp_dir(self))), \
                mock.patch.object(land_steps, "prepare_worktree"), \
                mock.patch.object(drain_io.validated, "is_validated", return_value=True), mock.patch.object(drain_io.validated, "working_tree", return_value="t"), \
                mock.patch.object(cmd_drain.agent_loop, "validation_command", return_value=["true"]), \
                mock.patch.object(cmd_drain.agent_loop, "validate_code", return_value=(1, f"gate\n{BROKEN}")):
            self.assertEqual(("", BROKEN), (self.io.base_failure(), self.io.base_failure(fresh=True)))

    def test_the_base_check_names_the_failing_test_or_step_and_no_passing_tests_printed_fail_line(self):
        """#1602: stdout is flushed after unittest's summary, so a printed line is the output's last one that says FAIL."""
        errors = "    def test_errors(self):\n        raise ValueError\n"
        for name, script, tests, named in (
                ("an errored and a failed test", self.UNITTEST, self.PRINTS + errors + "    def test_wrong(self):\n        self.fail()\n",
                 r"^ERROR: test_errors \(test_x\.T[\w.]*\), FAIL: test_wrong \(test_x\.T[\w.]*\)$"),
                ("a tail that lost its heading", self.UNITTEST.strip() + "; seq 200; echo 'FAIL: printed on purpose'; exit 1\n", errors, r"ERROR: test_errors"),
                ("a step without unittest", self.UNITTEST + "echo 'docs check FAILED'\nexit 1\n", self.PRINTS, r"^docs check FAILED$")):
            with self.subTest(name):
                self.assertRegex(self.checked(script, tests)[0], named)

    def test_a_landing_log_is_compared_by_the_tests_its_last_run_names(self):
        heading = "=" * 70 + "\nERROR: {} (test_x.T)\n"
        log = f"{heading.format('test_first')}--- validate failed, rerun\n{heading.format('test_last')}--- validate failed, rerun\nRESULT validate-failed\n"
        self.assertEqual("ERROR: test_last (test_x.T)", drain_io.failing_line(cmd_drain.agent_loop.gate_tail(log)))
        def node(*names):  # node --test ends in an error block, so the last line is a brace
            return drain_io.failing_line(cmd_drain.agent_loop.gate_tail("".join(f"✖ {n} (3ms)\n" for n in names) + "  error: boom\n}\n"))
        self.assertEqual("adds up (), saves fast ()", node("saves fast", "adds up"))
        self.assertNotEqual(node("saves fast"), node("adds up"))
        line = lambda out: drain_io.failing_line(cmd_drain.agent_loop.gate_tail(out))
        self.assertEqual(["test_a.py::test_one", "one"], [line("FAILED test_a.py::test_one - boom\n1 failed in 2s\n"), line("not ok 1 - one\n  ---\n  ...\n# fail 1\n")])

class DrainCase(Patched):
    def test_text_that_names_no_story_here_holds_nothing_and_links_still_apply(self):  # #1580
        linked = {"issue_dependencies_summary": {"blocked_by": 1}}
        for line in ("Blocked by: none.", "Blocked by: None, since #2 only shares a file.", "Blocked by: other/repo#2", "Blocked by: #1",
                     "Given a Blocked by: #2 line", "Blocked by:\n#2 is open"):
            io = self.with_real_blockers(FakeIo([]), linked=[7])
            self.assertEqual([], io.blockers(issue(1, line), {1, 2}), line)
            self.assertEqual([7], io.blockers({**issue(1, line), **linked}, {1, 2}), line)

    def test_add_files_area_edits_the_body_comments_and_refuses_an_untracked_file(self):
        repo = temp_dir(self)
        git(repo, "init", "-q")
        (repo / "a.py").write_text("x")
        git(repo, "add", "a.py")
        calls = []
        io = drain_io.Io(repo, "o/r", runner=lambda args: calls.append(args) or subprocess.CompletedProcess(args, 0, "", ""))
        for text, ok in (("Files area: a.py", True), ("Files area: b.py", False), ("Files area:", False), ("Files area: b.py\nCreates: b.py", True)):
            calls.clear()
            story = {**OWN, "number": 7, "title": "t", "body": "Creates: b.py" if "Creates" in text else "As the owner"}
            with mock.patch.object(drain_io.model, "run_cli", return_value={"code": 0, "text": text}) as ran:
                self.assertEqual(ok, io.add_files_area(story), text)
            self.assertEqual("haiku", ran.call_args.kwargs["model"])
            self.assertEqual(2 if ok else 0, len(calls))  # the body edit, then the comment
            self.assertEqual(ok, "Files area:" in story["body"])
        with mock.patch.object(drain_io.model, "run_cli", side_effect=drain_io.model.ModelError("no")):
            self.assertFalse(io.add_files_area({**OWN, "number": 8, "body": ""}))

    def test_the_files_area_call_is_logged_as_drain_overhead_and_never_as_a_build(self):  # #1660
        repo = temp_dir(self)
        git(repo, "init", "-q")
        mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(temp_dir(self))}).start()
        mock.patch.dict(agent_loop.STORY_SLUG).start()
        mock.patch.dict(agent_loop.SPEND).start()
        self.addCleanup(mock.patch.stopall)
        io = drain_io.Io(repo, "o/r", runner=lambda args: subprocess.CompletedProcess(args, 0, "", ""))
        answered = {"code": 1, "text": "", "session_id": "f1", "stop": "max_turns", "cost_usd": 0.1, "usage": {"input": 5}}
        for ran in (answered, drain_io.model.ModelTimeout("too slow", "f2"), drain_io.model.ModelError("never started")):
            with mock.patch.object(drain_io.model, "run_cli", side_effect=[ran]):
                self.assertFalse(io.add_files_area({**OWN, "number": 7, "body": ""}))
        rows = [json.loads(line) for line in agent_loop.run_log_lines()]
        self.assertEqual([("story-7-files", "overhead", "f1", "o/r"), ("story-7-files", "overhead", "f2", "o/r")],
                         [tuple(r[k] for k in ("story", "kind", "session", "slug")) for r in rows])
        self.assertEqual((5, 0.1), (rows[0]["input"], rows[0]["cost_usd"]))
        self.assertEqual("haiku", agent_loop.restart_model("story-7", "haiku"))
        self.assertEqual([], cmd_status.building_block(0, {}, rows, True)[1])  # a stopped overhead call names no story to resume

    def test_a_staged_deletion_on_the_installs_own_branch_blocks_the_checkout_and_the_drain_starts_nothing(self):  # #2350
        tmp = temp_dir(self, resolve=True)
        origin = scratch_repo(tmp / "origin.git", bare=True, branch="staging")
        seed = scratch_repo(tmp / "seed", branch="staging")
        (seed / "a.py").write_text("x\n")
        git(seed, "add", "-A"); git(seed, "commit", "-q", "-m", "seed"); git(seed, "push", "-q", str(origin), "staging")
        git(tmp, "clone", "-q", str(origin), "oc")
        git(tmp / "oc", "rm", "-q", "a.py")  # a staged deletion: `olivercode update` changes nothing
        io = mock.Mock(agent="a", repo=Path("/repo"))
        with mock.patch.object(drain_io, "OC_ROOT", tmp / "oc"), mock.patch.object(drain_io.agent_loop, "is_engine_repo", return_value=True), \
                mock.patch.object(drain_io.owner_queue, "add") as add:
            blocker = drain_io.Io.checkout_blocker(io)
            drain_io.Io.checkout_blocker(io)
        self.assertIn("edited (a.py)", blocker)
        self.assertEqual(2, add.call_count)  # owner_queue.add dedupes by its key, so asking twice leaves one question
        self.assertEqual({"checkout-blocked"}, {c.kwargs["key"] for c in add.call_args_list})

    def test_board_cards_keeps_the_reason_the_board_read_stopped_with(self):  # #1310
        io = drain_io.Io.__new__(drain_io.Io)
        io.repo = Path("/repo")
        import check_board_hygiene
        with mock.patch.object(drain_io, "backlog_config", return_value={}), \
                mock.patch.object(check_board_hygiene, "load_items", side_effect=SystemExit("the board could not be read over REST")):
            self.assertIsNone(io.board_cards())
        self.assertEqual("the board could not be read over REST", io.unread)
        io.slug = "o/r"
        with mock.patch.object(drain_io, "fetch_open", return_value=None):  # a later REST failure leaves no earlier reason
            self.assertIsNone(io.list_open())
        self.assertEqual("", io.unread)

    def test_only_a_recheck_reads_the_board_past_the_shared_copy(self):  # #1583
        import check_board_hygiene
        io = drain_io.Io(Path("/repo"), "o/r")
        with mock.patch.object(drain_io, "backlog_config", return_value={}), mock.patch.object(check_board_hygiene, "load_items", return_value=[]) as load:
            io.board_cards()
            io.reread = True
            io.board_cards()
        self.assertEqual([True, False], [c.kwargs["use_cache"] for c in load.call_args_list])

    def test_a_story_waits_for_every_open_story_its_dependency_link_or_its_line_names(self):  # #1580
        story = {**issue(1, "Blocked by: #2, #7"), "issue_dependencies_summary": {"blocked_by": 2}}
        io = self.with_real_blockers(FakeIo([]), linked=[7, 8])
        self.assertEqual([2, 7, 8], io.blockers(story, {1, 2, 7}))

    def test_the_real_ci_read_names_a_failed_run_on_the_default_branch_in_one_call(self):  # #1482
        red = "CI run https://ci.test/9 failed"
        for newest_first, expected in ((("failure", "failure"), red), (("failure", "success"), ""), (("success", "failure"), ""), (("failure",), "")):  # #1492
            calls = []
            reply = json.dumps({"workflow_runs": [{"id": 9 - n, "conclusion": c, "html_url": f"https://ci.test/{9 - n}"} for n, c in enumerate(newest_first)]})
            io = drain_io.Io(Path("/repo"), "o/r", runner=lambda args: calls.append(args) or subprocess.CompletedProcess(args, 0, reply, ""))
            with mock.patch.object(io, "branch", return_value="staging"):
                self.assertEqual(expected, io.ci_failure())
            self.assertEqual([["api", "repos/o/r/actions/runs?branch=staging&status=completed&per_page=20"]], calls)

    def test_the_default_blockers_read_only_open_ones_and_skip_the_call_when_none_are_open(self):
        calls = []

        def gh(args):
            calls.append(args)
            rows = [{"number": 7, "state": "open"}, {"number": 8, "state": "closed"}]
            return subprocess.CompletedProcess(args, 0, stdout=json.dumps(rows), stderr="")

        io = drain_io.Io(Path("/repo"), "o/r", runner=gh)
        self.assertEqual([], io.blockers({**OWN, "number": 1}, set()))
        self.assertEqual([], io.blockers({**OWN, "number": 1, "issue_dependencies_summary": {"blocked_by": 0, "total_blocked_by": 2}}, set()))
        self.assertEqual([], calls)
        self.assertEqual([7], io.blockers({**OWN, "number": 1, "issue_dependencies_summary": {"blocked_by": 1}}, set()))
        self.assertEqual(["api", "repos/o/r/issues/1/dependencies/blocked_by"], calls[0])

    def test_a_stop_with_no_policy_ask_in_the_run_is_not_a_stop(self):
        log_home = temp_dir(self)
        log = log_home / "failures.log"
        log.write_text("2026-11-23T16:12:00Z\tOliverCode-1012\tOwner identifiers\tscripts/lib/owner.py:9 found\n", encoding="utf-8")
        with mock.patch.dict(os.environ, {"OLIVERCODE_FAILURE_LOG": str(log)}):
            self.assertIsNone(drain_io.policy_stop_in("OliverCode-1012", "2026-11-23T16:00:00Z"))

    def test_the_owner_line_names_the_gate_or_the_reason_and_leaves_one_open_permission_line(self):  # #1531, #3491
        gate = {"rule": "triggers.deleteFiles", "gate": "Owner identifiers", "finding": "", "file": ""}
        for n, stop, fragments in (
            (1012, gate, ["Story #1012 waits on you", "at the Owner identifiers gate"]),
            (7, {"why": "its builder's rounds changed nothing."}, ["Story #7 waits on you: its builder's rounds changed nothing."]),
            (8, {"why": "stories 1901 2008 2009 1902 failed"}, ["Story #8 waits on you: read it in the story"]),  # digits that pass the card check
        ):
            with self.subTest(n):
                io = drain_io.Io(Path("/repo"), "o/r", runner=reads([]))
                with mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(temp_dir(self))}):
                    io.queue_owner(n, stop)
                    (line,) = [i for i in owner_queue.items() if i["status"] == "open"]
                self.assertEqual("permission", line["decision"])
                for fragment in fragments:
                    self.assertIn(fragment, line["step"])

    def test_checkout_blocker_updates_a_clean_checkout_that_is_behind_and_asks_the_owner_about_edits(self):  # #2026
        io = mock.Mock(agent="a")
        for lag, update_ok, asks, want, closes in [((0, "clean"), True, 0, "", 1), ((3, "clean"), True, 0, "", 1), ((3, "clean"), False, 0, "failed", 0),
                                                   ((0, "edited"), True, 1, "edited (a.py)", 0), ((3, "off main"), True, 1, "off main", 0),
                                                   ((0, "unknown"), True, 0, "", 0), (None, True, 0, "", 0)]:
            with self.subTest(lag=lag, update_ok=update_ok), mock.patch.object(drain_io.repo_state, "main_checkout_lag", return_value=lag or (3, "off main")), \
                    mock.patch.object(drain_io.agent_loop, "is_engine_repo", return_value=lag is not None), \
                    mock.patch.object(drain_io.gitfiles, "out", return_value="a.py\n"), mock.patch.object(drain_io.owner_queue, "add") as add, \
                    mock.patch.object(drain_io.owner_queue, "close_key") as close:
                io.update_checkout.reset_mock(return_value=True)
                io.update_checkout.return_value = update_ok
                self.assertIn(want, drain_io.Io.checkout_blocker(io))
                self.assertEqual(asks, add.call_count)
                self.assertTrue(all(c.kwargs["key"] == "checkout-blocked" for c in add.call_args_list))
                self.assertEqual(closes, close.call_count)  # the line closes once the check passes, and stays open while it fails or cannot read
                self.assertEqual(int(bool(lag) and lag[0] > 0 and lag[1] == "clean"), io.update_checkout.call_count)  # lag None: a drain of another repo

    def test_a_card_missing_its_status_or_size_is_set_from_the_text(self):
        io = drain_io.Io.__new__(drain_io.Io)
        io.slug, io.set_card, io.restore_cards = "o/r", mock.Mock(), mock.Mock()
        body = "Priority: P0. Size: S."
        stories = [{"number": n, "body": body} for n in (1, 2, 3)] + [{"number": 4, "body": ""}]
        cards = {1: {"status": "Ready", "priority": "P0"}, 2: {"size": "S", "priority": "P0"}, 3: {"status": "Backlog", "size": "S", "priority": "P0"}}
        with mock.patch.object(drain_io, "fetch_open", return_value=stories), \
                mock.patch.object(io, "board_cards", return_value=cards), \
                mock.patch("builtins.print"):
            got = {i["number"]: (i["status"], i["size"]) for i in io.list_open()}
        want = {1: ("Ready", "S"), 2: ("Ready", "S"), 3: ("Backlog", "S"), 4: ("", "")}
        self.assertEqual(want, got)
        io.set_card.assert_has_calls([mock.call(1, {"size": "S"}),
                                      mock.call(2, {"status": "Ready"})])
        self.assertEqual(2, io.set_card.call_count)

    def test_a_reopened_story_whose_card_is_archived_gets_it_back_and_a_live_card_is_left(self):
        io = drain_io.Io.__new__(drain_io.Io)
        io.slug, io.repo, io.set_card = "o/r", Path("/repo"), mock.Mock()
        io.runner = mock.Mock(return_value=subprocess.CompletedProcess([], 0, "{}", ""))
        stories = [{"number": n, "body": "Priority: P0. Size: S."} for n in (1, 2)]
        cards = {2: {"status": "Ready", "size": "S", "priority": "P0"}}
        with mock.patch.object(drain_io, "fetch_open", return_value=stories), mock.patch.object(io, "board_cards", return_value=cards), \
                mock.patch.object(drain_io, "backlog_config", return_value={"projectId": "P"}), \
                mock.patch.object(drain_io.batch_project, "discovery", return_value=({1: "I1"}, {1}, {}, {})) as read, \
                mock.patch("builtins.print") as said:
            io.list_open()
        self.assertEqual([1], [i["number"] for i in read.call_args.args[1]])  # the story with a live card is not read
        self.assertIn("unarchiveProjectV2Item", io.runner.call_args.args[0][-1])
        self.assertIn('itemId:"I1"', io.runner.call_args.args[0][-1])
        io.set_card.assert_has_calls([mock.call(1, {"status": "Ready", "size": "S"}), mock.call(1, {"priority": "P0"})])
        self.assertEqual(2, io.set_card.call_count)
        self.assertEqual(2, said.call_count)

    def test_the_cards_priority_follows_the_storys_priority_line_only_when_they_disagree(self):  # #3287
        story = {"number": 1, "body": "Priority: P0. Size: S."}
        for card_priority, wrote in (("P1", True), ("P0", False)):
            with self.subTest(card_priority):
                io = drain_io.Io.__new__(drain_io.Io)
                io.slug, io.set_card, io.restore_cards = "o/r", mock.Mock(), mock.Mock()
                cards = {1: {"status": "Ready", "size": "S", "priority": card_priority}}
                with mock.patch.object(drain_io, "fetch_open", return_value=[story]), \
                        mock.patch.object(io, "board_cards", return_value=cards), \
                        mock.patch("builtins.print") as said:
                    got = io.list_open()
                self.assertEqual("P0", got[0]["priority"])
                if wrote:
                    io.set_card.assert_called_once_with(1, {"priority": "P0"})
                    said.assert_called_once_with("#1: its card had no priority, so it is set from its text.")
                else:
                    io.set_card.assert_not_called()
                    said.assert_not_called()

class BuilderCount(FakeMachine):
    def allowed(self, held, since=10_000, parallel=None):
        """What a drain that holds `held` builders and last started one `since` seconds ago may hold."""
        io = drain_io.Io(Path("/nonexistent"), "o/r", parallel=parallel)
        io.last_start = self.clock - since
        with mock.patch.object(agent_loop, "_tune"):  # the starting rules alone
            return io.capacity(held)

    def test_a_number_given_by_hand_is_a_limit_under_the_same_rules(self):
        self.assertEqual([1, 2, 3, 3], [self.allowed(held, parallel=3) for held in (0, 1, 2, 3)])
        self.assertEqual(1, self.allowed(1, since=119, parallel=3))
        self.load = 8.1
        self.assertEqual(1, self.allowed(1, parallel=3))

    def test_capacity_grows_the_limit_back_with_no_validation_waiting(self):
        """A limit a builder wait dropped hours ago steps back up with no validation waiting."""
        self.level = 2
        with mock.patch.object(limits, "setting", side_effect={"maxBuilders": 2}.get), \
                mock.patch.object(drain_io.run_lock, "building_elsewhere", return_value=1):
            agent_loop._tune(None)  # memory pressure takes the pinned 2 to 1
            self.assertEqual(1, agent_loop.builders())
            io = drain_io.Io(Path("/nonexistent"), "o/r")
            self.assertEqual(0, io.capacity(0))  # another repo's run holds the one builder
            with mock.patch.object(drain_io.run_lock, "building_elsewhere", return_value=0), \
                    mock.patch.object(drain_io.run_lock, "finisher",
                                      return_value={"building": [7]}):
                self.assertEqual(0, io.capacity(0))  # so does a run that handed this repo over
            self.level = 1  # the pressure ends
            self.assertEqual(0, io.capacity(0))  # room just began, not yet GROW_AFTER
            self.clock += agent_loop.GROW_AFTER
            self.assertEqual(1, io.capacity(0))  # room grew the limit with no validation waiting
            self.assertEqual(2, agent_loop.builders())
            with mock.patch.object(drain_io.local_config, "default_builders", return_value=12):
                self.assertEqual(12, io.limit())  # the pool has room for every rise

    def test_a_load_above_the_cores_or_low_memory_adds_none_and_stops_none_until_both_recover(self):
        for load, level, more in ((8.0, 1, 1), (8.1, 1, 0), (0.0, 2, 0), (0.0, 4, 0)):
            self.load, self.level = load, level
            self.assertEqual([1 + more, 2 + more], [self.allowed(held) for held in (1, 2)], (load, level))

    def test_pressure_that_cannot_be_read_counts_as_normal(self):
        for failure in (FileNotFoundError("sysctl"), subprocess.CalledProcessError(1, "sysctl")):
            with mock.patch("lib.health_machine._sysctl_text", side_effect=failure):
                self.assertEqual(2, self.allowed(1))
        with mock.patch("lib.health_machine._sysctl_text", return_value=""):
            self.assertEqual(2, self.allowed(1))

    def test_a_run_holding_builders_leaves_the_next_free_one_to_a_waiting_run(self):
        """With a run elsewhere waiting, a run with builders held grows no further; with none waiting it grows by one."""
        io = drain_io.Io(Path("/nonexistent"), "o/r")
        io.last_start = -1e9
        with mock.patch.object(limits, "setting", side_effect={"maxBuilders": 4}.get), \
                mock.patch.object(drain_io.run_lock, "building_elsewhere", return_value=0), \
                mock.patch.object(drain_io.run_lock, "wait"), \
                mock.patch.object(agent_loop, "outside_load", return_value=0), \
                mock.patch("lib.health_machine.memory_pressure", return_value=(0, "")):
            for waiting, want in ((True, 1), (False, 2)):
                with mock.patch.object(drain_io.run_lock, "waiting_elsewhere", return_value=waiting):
                    self.assertEqual(want, io.capacity(1))

class DroughtLine(DrainStubs):
    """The 30-minute drought line names the wait a Ready story is in."""

    def beat(self, **attrs):
        io = drain_io.Io(Path("/x/r"), "o/r")
        io.dry, io.ready = float("-inf"), [1]
        for k, v in attrs.items():
            setattr(io, k, v)
        with mock.patch.object(drain_io.run_lock, "beat"), mock.patch.object(agent_loop, "processes", return_value=[]):
            return quiet(io.beat, [])[1].strip()

    def line(self, why):
        return f"No story has landed for 30 minutes while Ready stories wait: #1 {why}."

    def test_it_names_the_failing_staging_that_leaves_only_p0_stories_building(self):
        out = self.beat(base_red="FAIL: tests/test_x.py::test_y")
        self.assertEqual(self.line("staging fails validation: FAIL: tests/test_x.py::test_y"), out)

    def real_io(self):
        repo = temp_dir(self)
        scratch_repo(repo, branch="main")
        return drain_io.Io(repo, "o/r", runner=reads([])), repo

    def test_it_names_a_builder_held_by_another_repos_run(self):
        out = self.beat(slot_since=time.monotonic(), slot_who="o/other")
        self.assertEqual(self.line("the drain waits on a builder held by o/other"), out)
        self.assertNotIn("no hold found", out)


class DiskAndLeftovers(DrainStubs):
    def test_the_real_removals_are_the_daily_ones_and_clear_no_tool_cache(self):
        calls = []

        def removal(name):
            return lambda *args: calls.append((name, *args)) or [name]

        trees = self.home / "_worktrees"
        with mock.patch.object(maintain_state, "sweep_test_leftovers", removal("tests")), \
                mock.patch.object(maintain_state, "check_run_folders", removal("runs")), mock.patch.object(storage, "prune", removal("prune")), \
                mock.patch.object(storage.placement, "config", return_value=mock.Mock(worktrees=trees)), \
                mock.patch.object(storage.run_scope, "user_temp", return_value="/user-temp"), mock.patch.object(storage, "clear_tool_caches") as caches:
            self.assertEqual(["tests", "runs", "prune"], drain_io.Io(Path("/nonexistent"), "o/r").clear_leftovers())
        base = storage.run_scope.BASE
        self.assertEqual([("tests", True, ["/user-temp", base]), ("runs", True), ("prune", True, self.home / "land", trees)], calls)
        caches.assert_not_called()


class StaleCode(DrainStubs):
    def real_io(self):
        repo = temp_dir(self)
        scratch_repo(repo, branch="main")
        return drain_io.Io(repo, "o/r", runner=reads([])), repo

    def test_a_gone_command_in_the_builders_validation_ends_the_loop_after_one_session(self):
        io, repo = self.real_io()
        sessions = []
        reply = {"code": 0, "text": "done", "tokens": 1, "session_id": "s"}
        with mock.patch.object(cmd_drain.agent_loop.model, "run_cli", lambda *a, **k: sessions.append(k["model"]) or reply), \
                mock.patch.object(cmd_drain.agent_loop, "validation_command", return_value=["true"]), \
                mock.patch.object(cmd_drain.agent_loop, "validate_code", return_value=(1, f"gate\n{GONE_LINE}")):
            with self.assertRaisesRegex(drain_io.CommandGone, "'queue' is not a valid command"):
                quiet(io.build, issue(5), repo, "")
        self.assertEqual(1, len(sessions))

    def test_a_pushed_landing_whose_deploy_check_failed_stays_open_with_no_refusal(self):
        io, _ = self.real_io()
        out = "RESULT pushed abc (log: /l)\nDeploy check failed: o/r abc12345 check Pages. Story #5 stays open, and the fix is not live.\nMain checkout fast-forwarded 1 commit(s).\n"
        with mock.patch.object(cmd_drain.agent_loop, "log_stage") as log_stage, mock.patch.object(cmd_drain.subprocess, "run", return_value=subprocess.CompletedProcess([], 1, out, "")):
            ok, why = io.land(Path("/wt/5"), 5)
        self.assertFalse(ok)
        self.assertTrue(why.startswith("Deploy check failed: o/r abc12345 check Pages"), why)
        self.assertNotIn("stopped", [c.args[2] for c in log_stage.call_args_list])

    def test_a_failed_landing_reads_the_gone_command_from_the_land_log(self):
        io, _ = self.real_io()
        log = self.home / "land-r-5.log"
        for text, gone in ((f"{GONE_LINE}\nRESULT validate-failed", True), (f"FAIL: test_x\n{'=' * 70}\nRESULT validate-failed", False)):
            log.write_text(text)
            ran = subprocess.CompletedProcess([], 1, f"RESULT validate-failed (log: {log})\n", "")
            with mock.patch.object(cmd_drain.agent_loop, "log_stage") as log_stage, mock.patch.object(cmd_drain.subprocess, "run", return_value=ran):
                if gone:
                    self.assertRaises(drain_io.CommandGone, io.land, Path("/wt/5"), 5)
                    self.assertNotIn("stopped", [c.args[2] for c in log_stage.call_args_list])  # blame raised first, so no refusal is logged
                else:
                    self.assertEqual((False, "RESULT validate-failed: FAIL: test_x"), io.land(Path("/wt/5"), 5))  # the check, never a rule line
                    self.assertIn("stopped", [c.args[2] for c in log_stage.call_args_list])
