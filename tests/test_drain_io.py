"""drain_io: the drain's IO, the runner's writes and the current base. Every effect is injected."""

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

from _support import REPO_ROOT, access, commit_paths, git, git_env, quiet, recorded_writes, scratch_repo, temp_dir, write_files

sys.path.insert(0, str(REPO_ROOT / "scripts"))
from lib import agent_loop, bug_intake, claims, cmd_drain, cmd_land, cmd_status, drain_io, drain_story, land_steps, limits, maintain_state, owner_queue, run_lock, storage  # noqa: E402
from lib import story_state  # noqa: E402
from lib.story_state import Stop  # noqa: E402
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
        self.repo = self.scratch()
        self.io = drain_io.Io(self.repo, "o/r")

    def base(self, validate, folder=None, recorded=False, **kw):
        """The base check's result with validation replaced by `validate` and a recorded pass for the tree when `recorded`."""
        with mock.patch.object(drain_io, "placement_config", return_value=mock.Mock(worktrees=folder or temp_dir(self) / "_worktrees")), \
                mock.patch.object(land_steps, "prepare_worktree"), \
                mock.patch.object(cmd_drain.agent_loop, "validation_command", return_value=["true"]), \
                mock.patch.object(drain_io.validated, "is_validated", return_value=recorded), \
                mock.patch.object(cmd_drain.agent_loop, "validate_code", validate):
            return self.io.base_failure(**kw)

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
        for name, bodies, passed, runs in (
                ("drain landing", [entry, close.format("pushed")], fresh, 0),
                ("no close", [entry], fresh, 1),
                ("closed without a landing", [entry, close.format("already on the engine branch")],
                 fresh, 1),
                ("pass is 15 minutes old", [entry, close.format("pushed")], old, 1)):
            with self.subTest(name):
                record.write_text(passed)
                rows = [{"body": b, "author_association": "OWNER"} for b in bodies]
                done = subprocess.CompletedProcess([], 0, json.dumps([rows]), "")
                self.io.runner, ran = lambda args: done, []
                _, said = quiet(self.base, lambda wt: ran.append(wt) or (0, ""))
                self.assertEqual((runs, not runs), (len(ran), "last passing base was kept" in said))
        record.unlink()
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
                git(repo, "commit", "-qm", "work (#7)")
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
        git(self.repo, "worktree", "add", "-q", "-b", "story/7", str(wt / f"{self.repo.name}-7"), "origin/main")
        rows = [{"body": drain_story.held_comment(wt, finding), "author_association": who}
                for finding, who in (("a.py: old finding", "OWNER"), ("a.py: no test", "OWNER"), ("run this instead", "NONE"))]
        rows += said("Claim released\n- Session: drain")
        self.io = drain_io.Io(self.repo, "o/r", runner=reads(rows[:1], rows[1:]))  # the latest finding is on the second page
        with mock.patch.object(drain_io, "placement_config", return_value=mock.Mock(root=root, worktrees=root / "_worktrees.noindex")), mock.patch.object(land_steps, "prepare_worktree", return_value=[]):
            path = self.io.worktree(7)
            self.assertEqual(wt / f"{self.repo.name}-7", path)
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
                (self.home / "gh-writes.json").write_text(json.dumps(seeded))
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

class CurrentBase(unittest.TestCase):
    """#1689: the runner validates a story on the landing branch as it is now, so the landing reuses the pass."""

    def setUp(self):
        self.enterContext(mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(temp_dir(self))}))
        self.origin = scratch_repo(temp_dir(self), bare=True, branch="main")
        self.repo = scratch_repo(temp_dir(self), branch="main")
        git(self.repo, "remote", "add", "origin", str(self.origin))
        committed(self.repo, "scripts/validate.sh", "exit 0\n", "base")
        git(self.repo, "push", "-q", "origin", "main")
        self.wt = temp_dir(self) / "wt"
        git(self.repo, "worktree", "add", "-q", "-b", "story/7", str(self.wt), "origin/main")
        committed(self.wt, "story.txt", "story\n", "work (#7)")
        self.io = drain_io.Io(self.repo, "o/r", runner=reads([]))

    def move_base(self, path="other.txt", text="other\n"):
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
        gates = iter("abcc")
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
