"""`olivercode land` pushes a worktree to main and keeps the main checkout level with it (#608)."""

import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from _support import REPO_ROOT, access, git, git_env, load_script, quiet, recorded_writes, scratch_repo, temp_dir

load_script("scripts/olivercode", "olivercode_launcher")
session_check = load_script("scripts/hooks/session_check.py", "session_check_land")
from lib import agent_loop, cmd_dispatch, cmd_drain, cmd_land, cmd_owner, cmd_status, intake, maintain, usage_sessions, validated  # noqa: E402

REAL_STORY_BODY, REAL_STORY_COMMENT, REAL_STORY_SLUG = cmd_land.story_body, cmd_land._story_comment, cmd_land._story_slug  # the Base class patches these, so keep the real ones (#1073)

REAL_RUN = subprocess.run


def setUpModule():
    """One origin, main checkout and story worktree for the whole file; each test copies them and repoints their absolute paths."""
    Base._template = Path(tempfile.mkdtemp(prefix="olivercode-land-template-")).resolve()
    unittest.addModuleCleanup(shutil.rmtree, Base._template, ignore_errors=True)
    root = Base._template
    origin = root / "origin.git"
    scratch_repo(origin, bare=True, branch="main")
    seed = scratch_repo(root / "seed", branch="main")
    git(seed, "remote", "add", "origin", str(origin))
    (seed / "scripts").mkdir()
    (seed / "scripts" / "validate.sh").write_text("exit 0\n")
    (seed / "a.txt").write_text("a")
    git(seed, "add", "."); git(seed, "commit", "-q", "-m", "one"); git(seed, "push", "-q", "origin", "main")
    git(root, "clone", "-q", "-c", "maintenance.auto=false", "-c", "gc.auto=0", str(origin), str(root / "main"))  # a clone skips scratch_repo's maintenance settings, so a copy could meet its lock half-gone
    git(root / "main", "config", "user.email", "t@example.invalid"); git(root / "main", "config", "user.name", "T")
    git(root / "main", "worktree", "add", "-q", "-b", "story/9", str(root / "wt"), "origin/main")
    (root / "wt" / "b.txt").write_text("b")
    git(root / "wt", "add", "."); git(root / "wt", "commit", "-q", "-m", "Add b (#9)")


def validation_rows():
    return [row for row in map(json.loads, agent_loop.run_log_lines()) if row.get("check") == "validation"]


class Base(unittest.TestCase):
    def setUp(self):
        self.root = temp_dir(self, resolve=True)
        p = mock.patch.dict(os.environ, git_env(OLIVERCODE_HOME=str(self.root / "home")), clear=True); p.start(); self.addCleanup(p.stop)
        for name in ("origin.git", "seed", "main", "wt"):
            shutil.copytree(self._template / name, self.root / name, symlinks=True)
        self.main, self.wt = self.root / "main", self.root / "wt"
        git(self.main, "remote", "set-url", "origin", str(self.root / "origin.git"))
        git(self.main, "worktree", "repair", str(self.wt))
        p = mock.patch.object(cmd_land, "OC_ROOT", self.main); p.start(); self.addCleanup(p.stop)
        self.body = ""  # the story's body, read over REST: no Files area, so the scope check stays out of these landing tests (#1073)
        p = mock.patch.object(cmd_land, "story_body", side_effect=lambda wt, story: self.body); p.start(); self.addCleanup(p.stop)
        p = mock.patch.object(cmd_land, "_story_comment"); self.comment = p.start(); self.addCleanup(p.stop)

    def land(self):
        return quiet(cmd_land.command_land, [str(self.wt), "9"])


class TestLandResumes(Base):
    """A land resumes after an interruption, keeps retrying while main moves, and runs once per story and repo (#784)."""

    def test_a_land_retries_past_four_attempts_and_names_the_reason_when_the_budget_ends(self):
        calls = []
        real = cmd_land._run
        def moving(wt, log, *cmd, env=None):
            if cmd[:2] == ("git", "push"):
                calls.append(cmd)
                (self.main / f"m{len(calls)}.txt").write_text("m")
                git(self.main, "add", "."); git(self.main, "commit", "-q", "-m", "Main moves (#1)"); git(self.main, "push", "-q", "origin", "HEAD:main")
                return False
            return real(wt, log, *cmd, env=env)
        with mock.patch.object(cmd_land, "_run", moving), mock.patch.object(cmd_land, "PAUSE", 0), mock.patch.object(cmd_land, "BUDGET", 12), \
                mock.patch.object(cmd_land.time, "monotonic", side_effect=iter(range(100)).__next__):
            code, out = self.land()
        self.assertEqual(1, code)
        self.assertGreater(len(calls), cmd_land.TRIES)
        self.assertIn("RESULT main-kept-moving", out)
        self.assertNotIn("gave-up", out)

    def test_a_push_that_fails_while_main_stands_still_reports_the_push_error_at_once(self):
        calls = []
        real = cmd_land._run
        def refuse(wt, log, *cmd, env=None):
            if cmd[:2] == ("git", "push"):
                calls.append(cmd)
                log.write("remote: Permission to push denied\n")
                return False
            return real(wt, log, *cmd, env=env)
        with mock.patch.object(cmd_land, "_run", refuse), mock.patch.object(cmd_land, "PAUSE", 0):
            code, out = self.land()
        self.assertEqual(1, code)
        self.assertEqual(1, len(calls))
        self.assertIn("RESULT push-failed", out)
        self.assertIn("Permission to push denied", (self.root / "home" / "land" / "land-main-9.log").read_text())

    def test_a_second_land_for_a_running_story_refuses_and_names_the_log(self):
        logs = self.root / "home" / "land"
        logs.mkdir(parents=True)
        with cmd_land._claim(logs / "land-main-9.lock"):
            code, out = self.land()
        self.assertEqual(1, code)
        self.assertIn(f"already running (pid {os.getpid()})", out)
        self.assertIn("land-main-9.log", out)

    def test_only_one_of_two_simultaneous_claims_wins(self):
        lock = self.root / "race.lock"
        code = ("import sys; sys.path.insert(0, %r); from pathlib import Path; from lib import cmd_land\n"
                "with cmd_land._claim(Path(%r)) as held: print(held or 'won', flush=True); sys.stdin.read()" % (str(REPO_ROOT / "scripts"), str(lock)))
        procs = [subprocess.Popen([sys.executable, "-c", code], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) for _ in range(6)]
        results = [p.stdout.readline().strip() for p in procs]  # each claimer holds until its stdin closes
        for p in procs:
            p.communicate()
        self.assertEqual(1, results.count("won"), results)

    def test_a_lock_file_no_process_holds_does_not_block_a_land(self):
        logs = self.root / "home" / "land"
        logs.mkdir(parents=True)
        (logs / "land-main-9.lock").write_text("999999999")
        code, out = self.land()
        self.assertEqual(0, code, out)

    def test_a_land_waits_for_a_running_version_cut_then_continues(self):
        logs = self.root / "home" / "land"
        logs.mkdir(parents=True)
        lock = logs / cmd_land.CUT_LOCK
        lock.write_text(str(os.getppid()))
        sleeps = []
        def sleep(_):
            sleeps.append(1)
            # the cut finishes during the first wait; the patch is the global time.sleep, so a slow
            # subprocess poll can call it again after the lock is gone
            lock.unlink(missing_ok=True)
        with mock.patch.object(cmd_land.time, "sleep", sleep):
            code, out = self.land()
        self.assertEqual(0, code, out)
        self.assertGreaterEqual(len(sleeps), 1)
        self.assertEqual(1, sleeps[0])

    def test_a_cut_that_is_this_process_does_not_block_its_own_land(self):
        logs = self.root / "home" / "land"
        logs.mkdir(parents=True)
        (logs / cmd_land.CUT_LOCK).write_text(str(os.getpid()))
        self.assertIsNone(cmd_land.cut_running(logs))

    def test_the_log_name_carries_the_repo_so_two_repos_do_not_share_one(self):
        self.land()
        self.assertTrue((self.root / "home" / "land" / "land-main-9.log").is_file())


class TestLandLimits(Base):
    """The size ceiling only warns, so a large growth diff lands and land never commits to docs/LIMITS.json (#879, #882)."""

    def add_big_growth(self):
        (self.wt / "docs").mkdir(exist_ok=True)
        (self.wt / "docs" / "LIMITS.json").write_text('{"limit": 5}\n')
        (self.wt / "scripts" / "lib").mkdir(parents=True)
        (self.wt / "scripts" / "lib" / "grown.py").write_text("x = 1\n" * 300)
        git(self.wt, "add", "."); git(self.wt, "commit", "-q", "-m", "Grow a lot (#9)")

    def test_a_large_growth_diff_lands_with_exit_0_and_no_limits_only_commit(self):
        self.add_big_growth()
        code, out = self.land()
        self.assertEqual(0, code, out)
        subjects = git(self.main, "log", "--format=%s", "origin/main").stdout.splitlines()
        self.assertEqual(["Add b (#9)", "one"], subjects)
        only_limits = [c for c in git(self.main, "rev-list", "origin/main").stdout.split()
                       if git(self.main, "show", "--format=", "--name-only", c).stdout.split() == ["docs/LIMITS.json"]]
        self.assertEqual([], only_limits)
        self.assertEqual('{"limit": 5}\n', git(self.main, "show", "origin/main:docs/LIMITS.json").stdout)

    def test_a_land_that_does_not_grow_the_repo_leaves_the_limits_file_unchanged(self):
        (self.main / "docs").mkdir()
        (self.main / "docs" / "LIMITS.json").write_text('{"limit": 5}\n')
        git(self.main, "add", "."); git(self.main, "commit", "-q", "-m", "Seed limits (#1)"); git(self.main, "push", "-q", "origin", "HEAD:main")
        code, out = self.land()
        self.assertEqual(0, code, out)
        self.assertEqual('{"limit": 5}\n', git(self.main, "show", "origin/main:docs/LIMITS.json").stdout)
        self.assertEqual(["b.txt"], git(self.main, "show", "--format=", "--name-only", "origin/main").stdout.split(), "the landed commit holds the story's change only")


class TestLandSquash(Base):
    """A story with several commits lands as one commit named by the story title and number (#898)."""

    def test_several_commits_land_as_one_with_the_title_and_number(self):
        for name in ("c", "d"):
            (self.wt / f"{name}.txt").write_text(name)
            git(self.wt, "add", "."); git(self.wt, "commit", "-q", "-m", f"fix up {name} (#9)")
        code, out = self.land()
        self.assertEqual(0, code, out)
        self.assertEqual(["Add b (#9)", "one"], git(self.main, "log", "--format=%s", "origin/main").stdout.splitlines())
        for name in ("b", "c", "d"):
            self.assertEqual(name, git(self.main, "show", f"origin/main:{name}.txt").stdout)

    def conflicting_commits(self):
        """The story's first commit and main both rewrite a.txt."""
        (self.wt / "a.txt").write_text("story")
        git(self.wt, "add", "."); git(self.wt, "commit", "-q", "-m", "Change a (#9)")
        (self.main / "a.txt").write_text("main")
        git(self.main, "add", "."); git(self.main, "commit", "-q", "-m", "Main moves (#1)"); git(self.main, "push", "-q", "origin", "HEAD:main")
        git(self.wt, "fetch", "-q", "origin")

    def test_a_conflict_resolved_by_a_merge_commit_lands_as_one_commit(self):  # #1585
        self.conflicting_commits()
        self.assertNotEqual(0, subprocess.run(["git", "-C", str(self.wt), "merge", "-q", "origin/main"], capture_output=True).returncode)
        (self.wt / "a.txt").write_text("resolved")
        git(self.wt, "add", "a.txt"); git(self.wt, "commit", "-q", "-m", "Merge main (#9)")
        tree = git(self.wt, "rev-parse", "HEAD^{tree}").stdout
        code, out = self.land()
        self.assertEqual(0, code, out)
        self.assertIn("RESULT pushed", out)
        self.assertEqual(["Add b (#9)", "Main moves (#1)", "one"], git(self.main, "log", "--format=%s", "origin/main").stdout.splitlines())
        self.assertEqual(tree, git(self.main, "rev-parse", "origin/main^{tree}").stdout)
        self.assertEqual("resolved", git(self.main, "show", "origin/main:a.txt").stdout)

    def test_a_branch_that_still_conflicts_pushes_nothing_and_keeps_its_commits(self):  # #1585
        self.conflicting_commits()
        head, pushed = git(self.wt, "rev-parse", "HEAD").stdout, git(self.main, "rev-parse", "origin/main").stdout
        code, out = self.land()
        self.assertEqual(1, code, out)
        self.assertIn("RESULT rebase-conflict", out)
        self.assertEqual(pushed, git(self.root / "origin.git", "rev-parse", "main").stdout)
        self.assertEqual(head, git(self.wt, "rev-parse", "HEAD").stdout)
        self.assertEqual("story/9", git(self.wt, "branch", "--show-current").stdout.strip())
        self.assertEqual("", git(self.wt, "status", "--porcelain").stdout)

    def test_a_conflict_after_main_moved_during_a_land_restores_the_branchs_commits(self):  # #1585
        (self.wt / "a.txt").write_text("story")
        git(self.wt, "add", "."); git(self.wt, "commit", "-q", "-m", "Change a (#9)")
        head, real = git(self.wt, "rev-parse", "HEAD").stdout, cmd_land._validates
        def moving(wt, log, **kw):
            passed = real(wt, log, **kw)
            (self.main / "a.txt").write_text("main")
            git(self.main, "add", "."); git(self.main, "commit", "-q", "-m", "Main moves (#1)"); git(self.main, "push", "-q", "origin", "HEAD:main")
            return passed
        with mock.patch.object(cmd_land, "_validates", moving):
            code, out = self.land()
        self.assertIn("RESULT rebase-conflict", out)
        self.assertEqual(head, git(self.wt, "rev-parse", "HEAD").stdout)
        self.assertEqual("", git(self.wt, "status", "--porcelain").stdout)

    def test_a_lone_commit_gains_the_story_number_only_when_it_names_none(self):  # #1819
        for n, (message, landed) in enumerate((("Add c\n\nWhy it is so.", "Add c (#9)\n\nWhy it is so."), ("Add d (#90)", "Add d (#9)"),
                                               ("Add e\n\nRefs #9.", "Add e\n\nRefs #9."))):
            with self.subTest(message):
                wt = self.root / f"lone{n}"
                git(self.main, "fetch", "-q", "origin")
                git(self.main, "worktree", "add", "-q", "-b", f"story/lone{n}", str(wt), "origin/main")
                git(wt, "commit", "-q", "--allow-empty", "-m", message)
                code, out = quiet(cmd_land.command_land, [str(wt), "9"])
                self.assertEqual(0, code, out)
                self.assertEqual(landed, git(self.root / "origin.git", "log", "-1", "--format=%B", "main").stdout.strip())


class TestLandStack(Base):
    """Committed stories stack in a scratch worktree and validate once (#1317)."""

    def second(self, name="c.txt", text="c"):
        wt = self.root / f"wt-{name}"
        git(self.main, "worktree", "add", "-q", "-b", f"story/{name}", str(wt), "origin/main")
        (wt / name).write_text(text)
        git(wt, "add", "."); git(wt, "commit", "-q", "-m", f"Add {name} (#{len(name)})")
        return wt

    def stacked(self, items, passed=True):
        with mock.patch.object(cmd_land.agent_loop, "validate", return_value=(passed, "tail")) as ran, mock.patch.object(cmd_land.validated, "record") as record:
            result = quiet(cmd_land.stack, items)
        return result, ran, record

    def test_two_stories_stack_validate_once_and_record_the_tree_after_the_first(self):
        other = self.second()
        heads = [git(w, "rev-parse", "HEAD").stdout.strip() for w in (self.wt, other)]
        (ok, _), ran, record = self.stacked([(self.wt, "9"), (other, "1")])
        self.assertTrue(ok)
        ran.assert_called_once()
        self.assertEqual(1, record.call_count)
        self.assertEqual(heads, [git(w, "rev-parse", "HEAD").stdout.strip() for w in (self.wt, other)])  # the stories' worktrees are untouched
        self.assertNotIn("land-stack", git(self.main, "worktree", "list").stdout)

    def test_a_failed_stack_records_nothing(self):
        other = self.second()
        (ok, _), ran, record = self.stacked([(self.wt, "9"), (other, "1")], passed=False)
        self.assertFalse(ok)
        record.assert_not_called()

    def test_a_story_that_conflicts_with_the_stack_lands_alone(self):
        other = self.second("b.txt", "different")
        (ok, out), ran, _ = self.stacked([(self.wt, "9"), (other, "5")])
        self.assertFalse(ok)  # one story stacked, so nothing is shared
        ran.assert_not_called()
        self.assertIn("Story #5 does not stack", out)


class TestLand(Base):
    def test_a_fresh_worktree_gets_the_main_checkouts_venv_before_validation(self):
        (self.main / ".venv").mkdir()
        (self.wt / "scripts" / "validate.sh").write_text('test -d .venv || exit 1\n')
        git(self.wt, "commit", "-qam", "validate needs the venv")
        code, out = self.land()
        self.assertEqual(0, code, out)
        self.assertIn("RESULT pushed", out)

    def _repo_with_gitignore(self, name, text=None):
        repo = scratch_repo(self.root / name, branch="main")
        (repo / ".gitignore").write_text(text if text is not None else (Path(__file__).resolve().parent.parent / ".gitignore").read_text())
        git(repo, "add", ".gitignore"); git(repo, "commit", "-q", "-m", "ignore")
        return repo

    def test_a_linked_venv_symlink_is_ignored_by_git(self):
        main, wt = self.root / "vmain", self._repo_with_gitignore("vwt")
        (main / ".venv").mkdir(parents=True)
        self.assertTrue(cmd_land.link_venv(main, wt))
        self.assertTrue((wt / ".venv").is_symlink())
        self.assertNotIn(".venv", git(wt, "status", "--porcelain").stdout)
        git(wt, "add", "-A")
        self.assertNotIn(".venv", git(wt, "diff", "--cached", "--name-only").stdout)

    def test_a_linked_venv_is_ignored_even_with_only_the_directory_pattern(self):
        main, wt = self.root / "omain", self._repo_with_gitignore("owt", ".venv/\n")
        (main / ".venv").mkdir(parents=True)
        cmd_land.link_venv(main, wt)
        self.assertNotIn(".venv", git(wt, "status", "--porcelain").stdout)

    def test_a_node_repo_gets_node_modules_linked_and_an_existing_one_is_left_alone(self):
        main, wt = self.root / "nmain", self.root / "nwt"
        (main / "node_modules").mkdir(parents=True); wt.mkdir()
        self.assertTrue(cmd_land.link_venv(main, wt))
        self.assertTrue((wt / "node_modules").is_symlink())
        own = self.root / "nwt2"
        (own / "node_modules").mkdir(parents=True)
        self.assertFalse(cmd_land.link_venv(main, own))
        self.assertFalse((own / "node_modules").is_symlink())

    def test_a_linked_node_modules_symlink_is_ignored_with_either_gitignore_pattern(self):
        for i, pattern in enumerate(("node_modules/\n", "node_modules\n", "\n")):
            main, wt = self.root / f"gmain{i}", self._repo_with_gitignore(f"gwt{i}", pattern)
            (main / "node_modules").mkdir(parents=True)
            self.assertTrue(cmd_land.link_venv(main, wt))
            self.assertNotIn("node_modules", git(wt, "status", "--porcelain").stdout, pattern)
            git(wt, "add", "-A")
            self.assertNotIn("node_modules", git(wt, "diff", "--cached", "--name-only").stdout, pattern)

    def test_a_repo_without_a_venv_links_nothing_and_raises_nothing(self):
        self.assertFalse(cmd_land.link_venv(self.main, self.wt))
        self.assertFalse((self.wt / ".venv").exists())
        code, out = self.land()
        self.assertEqual(0, code, out)

    def test_the_landing_push_is_allowed_past_the_default_branch_gate(self):
        """#1293: land pushes only its own landing branch, which may be the owner's engineBranch, so the pre-push gate lets it through."""
        real, pushes = cmd_land._run, []
        def spy(wt, log, *cmd, env=None):
            if cmd[:2] == ("git", "push"):
                pushes.append((env or {}).get("ALLOW_BRANCH_PUSH"))
            return real(wt, log, *cmd, env=env)
        with mock.patch.object(cmd_land, "_run", spy):
            code, _ = self.land()
        self.assertEqual(0, code)
        self.assertEqual(["1"], pushes[:1])

    def test_a_landing_pushes_and_fast_forwards_a_clean_main_checkout(self):
        code, out = self.land()
        self.assertEqual(0, code)
        self.assertIn("RESULT pushed", out)
        self.assertIn("fast-forwarded", out)
        self.assertEqual(git(self.main, "rev-parse", "origin/main").stdout, git(self.main, "rev-parse", "HEAD").stdout)
        self.assertTrue((self.main / "b.txt").exists())
        self.assertIn("RESULT pushed", (self.root / "home" / "land" / "land-main-9.log").read_text().splitlines()[-1])

    def test_an_edited_main_checkout_is_left_alone_and_its_lag_is_printed(self):
        (self.main / "a.txt").write_text("local edit")
        code, out = self.land()
        self.assertEqual(0, code)
        self.assertIn("left alone: 1 commit(s) behind origin/main and edited", out)
        self.assertEqual("local edit", (self.main / "a.txt").read_text())

    def test_gate_progress_prints_on_the_terminal_while_the_full_output_goes_to_the_log(self):
        (self.wt / "scripts" / "validate.sh").write_text("echo \"=== validate: gate 'smoke' started ===\"\necho noisy-detail\nexit 1\n")
        git(self.wt, "commit", "-qam", "talkative validation")
        with mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(self.root / "home")}):
            code, out = self.land()
            rows = validation_rows()
        self.assertEqual([("story-9", 0, 1, "noisy-detail")] * 2, [(r["story"], r["waited"], r["exit"], r["failing_line"]) for r in rows])
        self.assertEqual(1, code)
        self.assertEqual(2, out.count("=== validate: gate 'smoke' started ==="))  # once per validation try
        self.assertNotIn("noisy-detail", out)
        log = (self.root / "home" / "land" / "land-main-9.log").read_text()
        self.assertIn("noisy-detail", log)
        self.assertIn("gate 'smoke' started", log)

    def test_the_launcher_refuses_a_bad_argument_list(self):
        self.assertEqual(2, quiet(cmd_land.command_land, ["only-one"])[0])
        self.assertEqual(2, quiet(cmd_land.command_land, [str(self.wt), "x"])[0])


class TestLandChatTelemetry(Base):
    """A chat landing writes run-log rows from the session's transcripts (#1533)."""

    def setUp(self):
        super().setUp()
        self.home = self.root / "home"
        p = mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(self.home)}); p.start(); self.addCleanup(p.stop)
        self.body = "Size: S"
        projects = self.root / "projects" / "p"
        (projects / "sess" / "subagents").mkdir(parents=True)
        def line(mid, model, n):
            at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 5))
            usage = {"input_tokens": n, "output_tokens": 2, "cache_read_input_tokens": 3, "cache_creation_input_tokens": 4}
            return json.dumps({"type": "assistant", "timestamp": at, "message": {"id": mid, "model": model, "usage": usage}})
        (projects / "sess.jsonl").write_text(line("a", "lead-model", 10) + "\n" + line("a", "lead-model", 10) + "\n")
        (projects / "sess" / "subagents" / "workflows" / "wf_1").mkdir(parents=True)
        (projects / "sess" / "subagents" / "workflows" / "wf_1" / "agent-1.jsonl").write_text(line("b", "sub-model", 7) + "\n")
        p = mock.patch.object(usage_sessions, "transcript", return_value=projects / "sess.jsonl"); p.start(); self.addCleanup(p.stop)
        self.projects = projects

    def say(self, name: str, *messages):
        """Write the transcript NAME with one assistant line per (id, epoch second, input tokens)."""
        lines = [json.dumps({"type": "assistant", "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(at)),
                             "message": {"id": mid, "model": "m", "usage": {"input_tokens": n}}}) for mid, at, n in messages]
        (self.projects / name).write_text("\n".join(lines) + "\n")

    def chat(self, story: str, began: int, end: int):
        with mock.patch.object(cmd_land.time, "time", return_value=end):
            cmd_land.log_chat_build(self.wt, story, "sess", "S", began)

    def counted(self, story: str) -> int:
        return sum(r["input"] for r in self.rows() if r["story"] == f"story-{story}" and "round" in r)

    def rows(self):
        """The build's own rows, without the one the landing's validation adds."""
        lines = (self.home / "run-log.jsonl").read_text().splitlines() if (self.home / "run-log.jsonl").exists() else []
        return [row for row in map(json.loads, lines) if "check" not in row]

    def test_a_session_landing_writes_claimed_thread_subagent_and_landed_rows_with_no_cost(self):
        began = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(cmd_land._began(self.wt)))  # read before landing removes the worktree
        with mock.patch.object(cmd_land.time, "time", side_effect=lambda r=time.time: r() + 10):
            code, _ = quiet(cmd_land.command_land, [str(self.wt), "9", "--session", "sess"])
        self.assertEqual(0, code)
        rows = self.rows()
        self.assertEqual(["claimed", None, None, "landed"], [r.get("stage") for r in rows])
        self.assertEqual(["thread", "thread", "subagent", "thread"], [intake.runner(r) for r in rows])
        self.assertEqual("S", rows[0]["size"])
        self.assertEqual(began, rows[0]["at"])
        self.assertLess(rows[0]["at"], rows[-1]["at"])
        thread, sub = rows[1], rows[2]
        self.assertEqual((10, 2, 3, 4, "lead-model"), tuple(thread[k] for k in ("input", "output", "cache_read", "cache_write", "model")))
        self.assertEqual((7, "sub-model"), (sub["input"], sub["model"]))
        self.assertTrue(all("round" in r and "cost_usd" not in r and r["session"] == "sess" for r in (thread, sub)))
        self.assertFalse([r for r in rows if "slug" in r])  # the origin here is a local folder, not GitHub

    def test_a_repo_with_a_github_origin_names_it_on_every_row(self):
        git(self.main, "remote", "set-url", "origin", "git@github.com:acme/widgets.git")
        with mock.patch.object(cmd_land.time, "time", side_effect=lambda r=time.time: r() + 10):
            cmd_land.log_chat_build(self.wt, "9", "sess", "S", time.time() - 60)
        self.assertEqual(["acme/widgets"] * 4, [r.get("slug") for r in self.rows()])

    def test_two_stories_of_one_session_with_overlapping_time_count_each_message_once(self):
        """#1621: story 2 began first and story 1 landed first. Message "split" has a line on each side of the first landing."""
        t = 1_800_000_000
        self.say("sess.jsonl", ("early", t + 5, 1), ("both", t + 20, 10), ("split", t + 29, 100), ("split", t + 31, 100), ("late", t + 40, 1000))
        self.say("sess/subagents/workflows/wf_1/agent-1.jsonl", ("both", t + 20, 10), ("sub", t + 25, 10000), ("sub-late", t + 45, 100000))
        self.chat("1", t + 10, t + 30)
        self.chat("2", t, t + 50)
        self.assertEqual((10110, 101001), (self.counted("1"), self.counted("2")))

    def test_a_headless_round_of_the_same_session_covers_no_span(self):  # #1660
        cmd_land.agent_loop.log_round("story-8", 1, "m", {"session_id": "sess"}, kind="build")
        self.chat("9", int(time.time()) - 60, int(time.time()) + 10)
        self.assertEqual(17, self.counted("9"))

    def test_a_later_story_counts_from_the_earlier_landing_even_when_its_branch_is_newer(self):
        t = 1_800_000_000
        self.say("sess.jsonl", ("a", t + 5, 1), ("between", t + 35, 10), ("b", t + 45, 100))
        self.say("sess/subagents/workflows/wf_1/agent-1.jsonl")
        self.chat("1", t, t + 30)
        self.chat("2", t + 40, t + 50)
        self.chat("3", t, t + 60)
        self.assertEqual((1, 110, 0), (self.counted("1"), self.counted("2"), self.counted("3")))

    def test_two_landings_that_finish_together_count_no_message_twice(self):
        read = cmd_status.kept_rows

        def slow():
            found = read()
            time.sleep(0.3)  # without the lock both landings have read the log before either writes
            return found

        with mock.patch.object(cmd_status, "kept_rows", slow):
            both = [threading.Thread(target=cmd_land.log_chat_build, args=(self.wt, n, "sess", "S", time.time() - 60)) for n in ("1", "2")]
            with mock.patch.object(cmd_land.time, "time", side_effect=lambda r=time.time: r() + 10):
                for thread in both:
                    thread.start()
                for thread in both:
                    thread.join()
        self.assertEqual(17, self.counted("1") + self.counted("2"))
        self.assertEqual(2, sum(1 for r in self.rows() if "round" in r))

    def test_a_run_log_that_cannot_be_read_writes_no_token_row_and_still_logs_the_landing(self):
        with mock.patch.object(cmd_status, "kept_rows", side_effect=OSError("no")):
            _, said = quiet(cmd_land.log_chat_build, self.wt, "9", "sess", "S", time.time() - 60)
        self.assertEqual(["claimed", "landed"], [r.get("stage") for r in self.rows()])
        self.assertIn("No token row was written for story #9", said)

    def test_the_window_starts_at_the_first_reflog_entry_and_not_at_its_commits_date(self):
        with mock.patch.dict(os.environ, {"GIT_COMMITTER_DATE": "2020-01-01T00:00:00Z"}):
            git(self.wt, "commit", "-q", "--allow-empty", "-m", "an old base (#9)")
        old = self.root / "later"
        before = int(time.time())
        git(self.wt, "worktree", "add", "-q", "--detach", str(old), "HEAD")
        self.assertGreaterEqual(cmd_land._began(old), before)

    def test_a_landing_with_no_session_writes_no_token_rows(self):
        self.assertEqual(0, self.land()[0])
        self.assertEqual([], self.rows())


class TestLandReusesAPass(Base):
    """A tree the runner validated and recorded is pushed without a second validation, and a tree the rebase changed is validated again (#910)."""

    def record_pass(self):
        p = mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(self.root / "home")}); p.start(); self.addCleanup(p.stop)
        validated.record(self.wt)

    def move_main(self):
        (self.main / "m.txt").write_text("m")
        git(self.main, "add", "."); git(self.main, "commit", "-q", "-m", "Main moves (#1)"); git(self.main, "push", "-q", "origin", "HEAD:main")

    def test_a_recorded_pass_for_the_same_tree_is_pushed_without_a_second_validation(self):
        self.record_pass()
        with mock.patch.object(cmd_land, "_validates", wraps=cmd_land._validates) as validates:
            code, out = self.land()
        self.assertEqual(0, code, out)
        self.assertIn("RESULT pushed", out)
        validates.assert_not_called()
        self.assertEqual([], validation_rows())
        log = (self.root / "home" / "land" / "land-main-9.log").read_text()
        self.assertIn("passed validation at", log, "the log names the record land used")

    def test_a_tree_the_rebase_changed_is_validated_again_before_the_push(self):
        self.record_pass()
        self.move_main()
        with mock.patch.object(cmd_land, "_validates", wraps=cmd_land._validates) as validates:
            code, out = self.land()
        self.assertEqual(0, code, out)
        validates.assert_called_once()
        self.assertIn("RESULT pushed", out)
        [row] = validation_rows()
        self.assertEqual((0, False), (row["exit"], "failing_line" in row))
        self.assertIsInstance(row["seconds"], int)


class TestLandWaitsForATurn(Base):
    """#1714: a landing's validation takes the computer's turn, and after a wait it lands on what the base holds then."""

    def setUp(self):
        super().setUp()
        self.now = 0.0
        for p in (mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(self.root / "home")}), mock.patch.object(agent_loop, "turns", return_value=1)):
            p.start(); self.addCleanup(p.stop)
        os.environ.pop(agent_loop.TURN_MARK, None)  # this suite itself may run inside a validation that holds a turn
        self.held = agent_loop.turn(self.fail)
        self.held.__enter__()
        self.release = lambda: self.held.__exit__(None, None, None)
        self.addCleanup(self.release)
        (self.wt / "scripts" / "validate.sh").write_text('ls m.txt >> "$OLIVERCODE_HOME/saw" 2>&1; echo "=== validate: gate ran ==="\n')
        git(self.wt, "commit", "-q", "-am", "Record what is validated (#9)")

    def waiting(self, on_sleep=lambda: None):
        """The landing's clocks, which a pause for the turn moves on 100 seconds before `on_sleep` runs and the turn comes free."""
        def sleep(_):
            self.now += 100
            on_sleep()
            self.release()

        fake = mock.Mock(monotonic=lambda: self.now, sleep=sleep, time=time.time)
        return mock.patch.object(agent_loop, "time", fake)

    def move_main(self, name="m.txt"):
        (self.main / name).write_text("m")
        git(self.main, "add", "."); git(self.main, "commit", "-q", "-m", "Main moves (#1)"); git(self.main, "push", "-q", "origin", "HEAD:main")

    def test_a_waiting_run_says_so_in_the_log_and_the_terminal_and_then_runs(self):
        log = (self.root / "log").open("w+")
        with log, self.waiting():
            with contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertTrue(cmd_land._validates(self.wt, log))
            said = out.getvalue().splitlines()
            log.seek(0)
            text = log.read()
        self.assertEqual(["Validation is waiting: every validation turn on this computer is held.", "=== validate: gate ran ==="], [line.split(" The load")[0] for line in said])
        self.assertEqual(1, text.count("is waiting"))
        [row] = validation_rows()
        self.assertEqual(100, row["waited"])
        self.assertLess(row["seconds"], 100)  # the run's own time, with the wait left out

    def test_a_land_that_waited_fetches_and_rebases_before_it_validates(self):
        with self.waiting(self.move_main):
            code, out = self.land()
        self.assertEqual(0, code, out)
        self.assertEqual("m.txt\n", (self.root / "home" / "saw").read_text())  # one run, on a tree that holds main's new file

    def test_the_wait_is_left_out_of_the_retry_budget(self):
        real, pushes = cmd_land._run, []

        def moving(wt, log, *cmd, env=None):
            if cmd[:2] == ("git", "push") and not pushes:
                pushes.append(cmd)
                self.move_main("n.txt")
                return False
            return real(wt, log, *cmd, env=env)

        with self.waiting(), mock.patch.object(cmd_land, "_run", moving), mock.patch.object(cmd_land, "TRIES", 1), \
                mock.patch.object(cmd_land, "BUDGET", 50), mock.patch.object(cmd_land, "PAUSE", 0), \
                mock.patch.object(cmd_land.time, "monotonic", lambda: self.now):
            code, out = self.land()
        self.assertEqual(0, code, out)
        self.assertIn("RESULT pushed", out)

    def test_a_conflict_met_after_the_wait_ends_the_land_and_frees_the_turn(self):
        with self.waiting(lambda: self.move_main("b.txt")):
            code, out = self.land()
        self.assertEqual(1, code)
        self.assertIn("RESULT rebase-conflict", out)
        self.assertFalse((self.root / "home" / "saw").exists())
        with agent_loop.turn(self.fail):
            pass


class TestCleanup(Base):
    def setUp(self):
        super().setUp()
        git(self.wt, "push", "-q", "origin", "HEAD:refs/heads/story/9")  # a branch left on origin by an earlier push

    def branches(self, repo, *args):
        return git(repo, "branch", *args, "--list", "story/9").stdout.strip()

    def test_a_landed_story_loses_its_worktree_and_both_branches(self):
        code, out = self.land()
        self.assertEqual(0, code)
        self.assertFalse(self.wt.exists())
        self.assertEqual("", self.branches(self.main))
        git(self.main, "fetch", "-q", "--prune", "origin")
        self.assertEqual("", self.branches(self.main, "-r"))
        self.assertIn("Removed worktree", out)
        self.assertIn("Deleted remote branch story/9", out)

    def test_a_landing_whose_branch_was_never_pushed_still_cleans_up(self):
        git(self.main, "push", "-q", "origin", "--delete", "story/9")
        code, out = self.land()
        self.assertEqual(0, code)
        self.assertFalse(self.wt.exists())
        self.assertNotIn("remote branch", out)

    def test_a_worktree_with_uncommitted_files_is_refused_before_anything_lands_and_names_them(self):
        with mock.patch.object(cmd_land, "_validates", return_value=True):
            (self.wt / "c.txt").write_text("c")
            code, out = self.land()
        self.assertEqual(1, code)
        self.assertTrue(self.wt.exists())
        self.assertIn("RESULT dirty-worktree", out)
        self.assertIn("c.txt", out)
        origin = self.root / "origin.git"
        self.assertNotEqual(git(origin, "rev-parse", "main").stdout, git(self.wt, "rev-parse", "HEAD").stdout)

    def test_a_worktree_with_no_validate_script_is_refused_not_read_as_done(self):
        git(self.wt, "rm", "-q", "scripts/validate.sh")
        git(self.wt, "commit", "-qm", "Drop validate (#9)")
        code, out = self.land()
        self.assertEqual(1, code)
        self.assertIn("RESULT no-validate", out)
        self.assertIn("scripts/validate.sh", out)


class TestLandsOnAnyDefaultBranch(Base):
    """#1012: land reads the repo's default branch and validation, and fast-forwards the story's own repo."""

    def test_a_master_repo_with_an_npm_check_script_lands_on_master_and_leaves_engine_alone(self):
        origin, engine = self.root / "origin.git", self.root / "engine"
        git(self.main, "branch", "-m", "master"); git(self.main, "push", "-q", "origin", "master")
        git(origin, "symbolic-ref", "HEAD", "refs/heads/master"); git(self.main, "remote", "set-head", "origin", "master")
        git(self.main, "push", "-q", "origin", "--delete", "main")
        git(self.wt, "fetch", "-q", "--prune", "origin"); git(self.main, "fetch", "-q", "--prune", "origin")
        git(self.wt, "rm", "-q", "scripts/validate.sh")
        (self.wt / "package.json").write_text('{"scripts": {"check": "exit 0"}}')
        git(self.wt, "add", "."); git(self.wt, "commit", "-qm", "Use npm (#9)")
        shutil.copytree(self.main, engine, symlinks=True, ignore=shutil.ignore_patterns("*.lock"))
        engine_head = git(engine, "rev-parse", "HEAD").stdout
        with mock.patch.object(cmd_land, "OC_ROOT", engine), mock.patch.object(cmd_land, "_validates", return_value=True) as ran:
            code, out = self.land()
        self.assertEqual(0, code, out)
        self.assertIn("RESULT pushed", out)
        self.assertEqual(git(origin, "rev-parse", "master").stdout, git(self.main, "rev-parse", "HEAD").stdout, out)
        ran.assert_called()
        self.assertEqual(engine_head, git(engine, "rev-parse", "HEAD").stdout, "the OliverCode checkout was moved")


class TestUnfinishedWork(Base):
    def test_work_that_fails_validation_keeps_its_worktree_and_pushes_no_branch(self):
        (self.wt / "scripts" / "validate.sh").write_text("exit 1\n")
        git(self.wt, "commit", "-qam", "break validation")
        head = git(self.wt, "rev-parse", "HEAD").stdout
        code, out = self.land()
        self.assertEqual(1, code)
        self.assertIn("RESULT validate-failed", out)
        self.assertIn("No branch was pushed", out)
        self.assertTrue(self.wt.exists())
        self.assertEqual(head, git(self.wt, "rev-parse", "HEAD").stdout, "the branch keeps its own commits (#1901)")
        self.assertEqual(git(self.main, "rev-parse", "origin/main").stdout, git(self.main, "rev-parse", "HEAD").stdout)
        remote = git(self.main, "ls-remote", "--heads", "origin").stdout
        self.assertNotIn("story/9", remote)
        self.assertNotIn("wip-", remote)
        self.assertNotIn("spent-", remote)


class TestCleanRebasesOntoTheLandingBranch(Base):
    def test_clean_rebases_a_stale_worktree_onto_the_engine_branch_stories_land_on(self):  # #1862
        from lib import cmd_repo, health_checks, placement
        git(self.main, "checkout", "-q", "-B", "staging", "origin/main")
        (self.main / "c.txt").write_text("c"); git(self.main, "add", "."); git(self.main, "commit", "-q", "-m", "Stage c (#2)")
        git(self.main, "push", "-q", "origin", "staging")  # staging holds a commit main does not, so a rebase onto main would not match
        stale = placement.Worktree(self.wt, "story/9", False, False, self.main)
        with mock.patch.object(agent_loop, "setting", return_value="staging"), mock.patch.object(agent_loop, "is_engine_repo", return_value=True), \
                mock.patch.object(placement, "worktrees", return_value=[stale]), mock.patch.object(placement, "clean", return_value=[]), \
                mock.patch.object(health_checks, "stale_hook", return_value="stale"), mock.patch.object(cmd_land, "prepare_worktree", return_value=[]):
            code, out = quiet(cmd_repo.command_clean, True)
        self.assertEqual(0, code, out)
        self.assertIn("rebased onto origin/staging", out)
        self.assertEqual(git(self.main, "rev-parse", "origin/staging").stdout, git(self.wt, "rev-parse", "HEAD^").stdout, "the worktree sits on the landing branch")
        self.assertEqual(["Add b (#9)"], git(self.wt, "log", "--format=%s", "origin/staging..HEAD").stdout.splitlines())


class TestWorktreeAddOutsideARepo(unittest.TestCase):
    def test_worktree_add_outside_a_repo_refuses_and_builds_no_path(self):  # #2075
        from lib import cmd_repo
        outside = temp_dir(self)
        cwd = os.getcwd()
        os.chdir(outside)
        self.addCleanup(os.chdir, cwd)
        with mock.patch.object(cmd_land, "add_worktree") as add:
            code, out = quiet(cmd_repo.command_worktree, ["add", "9"])
        self.assertEqual((1, "not in a git repo" in out), (code, True), out)
        add.assert_not_called()


class TestResumeWorktree(unittest.TestCase):
    """#877: a story whose first headless session stopped is restarted on the same branch."""

    def setUp(self):
        self.root = temp_dir(self, resolve=True) / "Repos"
        self.repo = scratch_repo(self.root / "app", branch="main")
        git(self.repo, "commit", "--allow-empty", "-q", "-m", "start")
        git(self.repo, "update-ref", "refs/remotes/origin/main", "HEAD")
        self.wt = self.root / "_worktrees" / "app-5"

    def test_a_fresh_story_gets_a_new_branch_and_no_resume_note(self):
        self.assertEqual(([], ""), cmd_land.resume_worktree(self.repo, self.wt, "5", "origin/main"))
        self.assertEqual("story/5", git(self.wt, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip())

    def test_an_existing_branch_with_its_worktree_keeps_commits_and_uncommitted_work(self):
        cmd_land.add_worktree(self.repo, self.wt, "5")
        (self.wt / "done.txt").write_text("partial\n")
        git(self.wt, "add", "done.txt")
        git(self.wt, "commit", "-q", "-m", "Partial (#5)")
        (self.wt / "wip.txt").write_text("unsaved\n")
        git(self.repo, "commit", "--allow-empty", "-q", "-m", "main moves")
        git(self.repo, "update-ref", "refs/remotes/origin/main", "HEAD")
        problems, note = cmd_land.resume_worktree(self.repo, self.wt, "5", "origin/main")
        self.assertEqual([], problems)
        self.assertIn("git status", note)
        self.assertIn("git log", note)
        self.assertIn("rebased onto origin/main", note)
        self.assertTrue((self.wt / "wip.txt").exists())
        self.assertIn("Partial (#5)", git(self.wt, "log", "--format=%s").stdout)
        self.assertIn("main moves", git(self.wt, "log", "--format=%s").stdout)

    def test_an_existing_branch_without_its_worktree_is_attached_with_its_commits(self):
        cmd_land.add_worktree(self.repo, self.wt, "5")
        (self.wt / "done.txt").write_text("partial\n")
        git(self.wt, "add", "done.txt")
        git(self.wt, "commit", "-q", "-m", "Partial (#5)")
        git(self.repo, "worktree", "remove", "--force", str(self.wt))
        problems, note = cmd_land.resume_worktree(self.repo, self.wt, "5", "origin/main")
        self.assertEqual([], problems)
        self.assertIn("git status", note)
        self.assertTrue((self.wt / "done.txt").exists())
        self.assertEqual(".githooks", git(self.wt, "config", "--get", "core.hooksPath").stdout.strip())

    def test_a_branch_that_conflicts_with_the_default_branch_is_left_alone_and_says_so(self):
        cmd_land.add_worktree(self.repo, self.wt, "5")
        (self.wt / "f.txt").write_text("mine\n")
        git(self.wt, "add", "f.txt")
        git(self.wt, "commit", "-q", "-m", "Mine (#5)")
        (self.repo / "f.txt").write_text("theirs\n")
        git(self.repo, "add", "f.txt")
        git(self.repo, "commit", "-q", "-m", "Theirs")
        git(self.repo, "update-ref", "refs/remotes/origin/main", "HEAD")
        before = git(self.wt, "rev-parse", "HEAD").stdout
        problems, note = cmd_land.resume_worktree(self.repo, self.wt, "5", "origin/main")
        self.assertEqual([], problems)
        self.assertIn("conflicts with origin/main", note)
        self.assertEqual(before, git(self.wt, "rev-parse", "HEAD").stdout)
        self.assertEqual("", git(self.wt, "status", "--porcelain").stdout.strip())


class TestWorktreeRunsTheReposHooks(unittest.TestCase):
    """A prepared worktree runs the hooks folder its repo names, and .githooks when it names none (#1576)."""

    def setUp(self):
        self.root = temp_dir(self, resolve=True)
        p = mock.patch.dict(os.environ, git_env(), clear=True); p.start(); self.addCleanup(p.stop)
        self.repo, self.wt = scratch_repo(self.root / "app", branch="main"), self.root / "wt"

    def hooks(self, folder):
        """Commit a pre-commit hook in `folder` that refuses every commit with the folder's name."""
        hook = self.repo / folder / "pre-commit"
        hook.parent.mkdir()
        hook.write_text(f"#!/bin/sh\necho ran {folder} >&2\nexit 1\n")
        hook.chmod(0o755)
        git(self.repo, "add", "-A"); git(self.repo, "commit", "-q", "--no-verify", "-m", folder)

    def prepared(self, add=True):
        """Prepare the worktree, then return its core.hooksPath and what a commit there printed."""
        if add:
            git(self.repo, "worktree", "add", "-q", "-b", "story/1", str(self.wt))
        self.assertEqual([], cmd_land.prepare_worktree(self.wt))
        done = REAL_RUN(["git", "-C", str(self.wt), "commit", "--allow-empty", "-m", "x (#1)"], capture_output=True, text=True)
        return git(self.wt, "config", "--get", "core.hooksPath").stdout.strip(), done.stderr.strip()

    def test_the_folder_the_repo_names_runs_on_a_commit(self):
        self.hooks("hooks")
        git(self.repo, "config", "core.hooksPath", "hooks")
        self.assertEqual(("hooks", "ran hooks"), self.prepared())

    def test_an_absolute_path_inside_the_repo_becomes_the_worktrees_own_folder(self):
        self.hooks("hooks")
        git(self.repo, "config", "core.hooksPath", str(self.repo / "hooks"))
        self.assertEqual(("hooks", "ran hooks"), self.prepared())

    def test_a_repo_that_names_none_uses_githooks(self):
        self.hooks(".githooks")
        self.assertEqual((".githooks", "ran .githooks"), self.prepared())

    def test_a_folder_the_branch_does_not_hold_leaves_githooks_running(self):
        self.hooks(".githooks")
        git(self.repo, "config", "core.hooksPath", "elsewhere")
        self.assertEqual((".githooks", "ran .githooks"), self.prepared())

    def test_a_kept_worktree_follows_the_hooks_that_moved(self):
        self.hooks(".githooks")
        self.assertEqual(".githooks", self.prepared()[0])
        git(self.repo, "mv", ".githooks", "hooks"); git(self.repo, "commit", "-q", "--no-verify", "-m", "move")
        git(self.repo, "config", "core.hooksPath", "hooks")
        git(self.wt, "reset", "-q", "--hard", "main")
        self.assertFalse((self.wt / ".githooks").exists())
        self.assertEqual(("hooks", "ran .githooks"), self.prepared(add=False))


class TestSessionStart(Base):
    def push_commit(self):
        with open(os.devnull, "w") as log:
            cmd_land.land(self.wt, "9", log)
        git(self.main, "fetch", "-q", "origin")

    def test_a_clean_lagging_checkout_is_left_alone_at_session_start(self):
        self.push_commit()
        before = git(self.main, "rev-parse", "HEAD").stdout
        with mock.patch.object(cmd_land.local_config, "OC_ROOT", self.main), mock.patch.object(maintain, "fast_forward") as ff:
            session_check.checkout_notes()
        ff.assert_not_called()
        self.assertEqual(before, git(self.main, "rev-parse", "HEAD").stdout)

    def test_an_edited_checkout_stays_as_it_is_and_is_named_at_session_start(self):
        self.push_commit()
        (self.main / "a.txt").write_text("edit")
        with mock.patch.object(cmd_land.local_config, "OC_ROOT", self.main):
            notes = session_check.checkout_notes()
        self.assertIn("trails origin/main by 1", notes[0])  # a merged fix that cannot reach the checkout is named (#823)
        self.assertEqual("edit", (self.main / "a.txt").read_text())


# Built from pieces so this file never holds the literal the check looks for: the check reads this file's own added lines (#1073).
SKIP_LINE = "@" + "unittest.skip" + "('later')"
OR_TRUE_LINE = "make " + "|" + "| true"


class TestLandStaysInStory(Base):
    """A landing refuses a commit that changes a file outside its story's Files area, or that weakens a test (#1073)."""

    def test_every_test_file_is_inside_the_area_and_an_unlisted_code_file_is_not(self):
        """The rules ask for a test with every change, and a module's test often has another name (cmd_status.py is tested in
        test_status.py) or covers a neighbour, so a test file never counts as scope creep. The weakened-test check still guards it."""
        area = ["scripts/lib/cmd_status.py", "skills/audit/scripts/check_report.py", "scripts/hooks/early-stop-guard.py"]
        for path in ("tests/test_status.py", "tests/test_limits.py", "skills/audit/scripts/test_check_report.py",
                     "skills/backlog/scripts/test_board_hygiene.py", "tests/test_early_stop_guard.py", "scripts/lib/cmd_status.py"):
            self.assertTrue(intake.in_area(path, area), path)
        for path in ("scripts/lib/cmd_health.py", "tests/maintain.py", "skills/backlog/SKILL.md"):
            self.assertFalse(intake.in_area(path, area), path)

    def test_a_commit_that_adds_a_test_of_another_name_lands(self):
        self.body = "Files area: b.txt"
        (self.wt / "tests").mkdir()
        (self.wt / "tests" / "test_other.py").write_text("import unittest\n")
        git(self.wt, "add", "."); git(self.wt, "commit", "-q", "-m", "Test b (#9)")
        code, out = self.land()
        self.assertEqual(0, code, out)
        self.assertIn("RESULT pushed", out)
        self.comment.assert_not_called()

    def test_a_commit_outside_the_files_area_lands_and_is_named_on_the_story(self):
        """A refusal made each restart repeat the same edit and burned the story's restarts, so validation and the reader judge the change and
        the story records the extra files."""
        self.body = "Files area: a.txt"
        code, out = self.land()
        self.assertEqual(0, code, out)
        self.assertIn("RESULT pushed", out)
        self.assertIn("b.txt", (self.root / "home" / "land" / "land-main-9.log").read_text())
        self.comment.assert_called_once()
        text = self.comment.call_args.args[2]
        self.assertIn("b.txt", text)
        self.assertIn("outside the Files area", text)
        self.assertEqual("b", git(self.root / "origin.git", "show", "main:b.txt").stdout, "the commit reached main")

    def test_a_commit_that_adds_a_skip_to_a_test_is_refused_and_names_the_line(self):
        self.body = "Files area: b.txt, tests/"
        git(self.wt, "config", "diff.noprefix", "true")  # a git setting must not hide the skip (#1853)
        (self.wt / "tests").mkdir()
        (self.wt / "tests" / "test_b.py").write_text("import unittest\n" + SKIP_LINE + "\n")
        git(self.wt, "add", "."); git(self.wt, "commit", "-q", "-m", "Skip b (#9)")
        code, out = self.land()
        self.assertEqual(1, code)
        self.assertIn("RESULT weakened-test", out)
        self.assertIn("tests/test_b.py:2 adds a skip", (self.root / "home" / "land" / "land-main-9.log").read_text())

    def test_a_story_that_cannot_be_read_is_refused_rather_than_checked_against_nothing(self):
        self.body = None
        code, out = self.land()
        self.assertEqual(1, code)
        self.assertIn("RESULT scope-unchecked", out)


GUIDE = "tests/test_guide.py"
NAMED = GUIDE + "::test_the_guide_names_every_command"
GUIDE_TESTS = """import unittest


class TestGuide(unittest.TestCase):
    def test_the_guide_names_every_command(self):
        self.assertTrue(True)
        self.assertEqual(1, 1)

    def test_the_guide_opens(self):
        self.assertTrue(True)
        self.assertIsNone(None)
"""
NAMED_TEST = GUIDE_TESTS[GUIDE_TESTS.index("    def test_the_guide_names"):GUIDE_TESTS.index("    def test_the_guide_opens")]
OPENS_ASSERTS = "        self.assertTrue(True)\n        self.assertIsNone(None)\n"


class TestLandKeepsItsCheck(Base):
    def test_the_landing_refuses_with_the_check_the_loop_runs_against_the_base_it_rebased_on(self):  # #1551
        with mock.patch.object(cmd_land, "weakening", return_value=("Refused: weak.", [])) as check:
            code, out = self.land()
        self.assertEqual(1, code, out)
        self.assertIn("RESULT weakened-test", out)
        check.assert_called_once_with(self.wt, "origin/main", self.body)
        self.assertIn("Refused: weak.", (self.root / "home" / "land" / "land-main-9.log").read_text())


class TestAfterLandingStep(Base):
    """A landed story that still has an after-landing step is put in front of the owner (#1566)."""

    BODY = "Intro.\r\n\r\n## After landing\r\n\r\nA lead converts the live data\r\nwith convert.py.\r\n\r\n## Notes\r\nNot part of it."

    def setUp(self):
        super().setUp()
        p = mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(self.root / "home")}); p.start(); self.addCleanup(p.stop)

    def lines(self):
        return [i for i in cmd_owner.open_items() if str(i.get("key", "")).startswith("after-landing:")]

    def test_a_drain_landing_names_the_step_in_the_owner_queue_one_notification_and_one_log_line(self):
        self.body = self.BODY

        def run(args, *rest, **kwargs):
            if "land" in args[1:3] and str(args[1]).endswith("olivercode"):
                code, out = quiet(cmd_land.command_land, args[3:])
                return subprocess.CompletedProcess(args, code, out, "")
            return REAL_RUN(args, *rest, **kwargs)
        io = cmd_drain.Io(self.main, "o/r")
        with mock.patch.object(cmd_drain.subprocess, "run", run), mock.patch.object(cmd_drain, "notify") as notify:
            (landed, _), out = quiet(io.land, self.wt, 9)
        self.assertTrue(landed)
        [item] = self.lines()
        self.assertIn("#9", item["step"])
        self.assertIn("A lead converts the live data with convert.py.", item["step"])
        self.assertNotIn("Not part of it", item["step"])
        notify.assert_called_once()
        self.assertIn("#9", notify.call_args.args[0])
        self.assertEqual([item["step"]], [line for line in out.splitlines() if "convert.py" in line])

    def test_a_chat_landing_prints_that_the_step_is_pending_and_queues_the_same_line(self):
        self.body = "**Machine step:** run convert.py on the server."
        code, out = self.land()
        self.assertEqual(0, code, out)
        [item] = self.lines()
        self.assertEqual("After-landing step pending for story #9: run convert.py on the server.", item["step"])
        self.assertIn(item["step"], out.splitlines())
        self.assertIn(item["step"], (self.root / "home" / "land" / "land-main-9.log").read_text().splitlines())

    def test_a_story_with_neither_section_adds_no_owner_line(self):
        self.body = "Scenario: After landing, the page is level.\nThe machine step is automatic."
        code, out = self.land()
        self.assertEqual(0, code, out)
        self.assertEqual([], cmd_owner.items())
        self.assertNotIn(cmd_land.PENDING, out)

    def test_a_section_that_says_there_is_nothing_to_run_queues_no_line(self):  # #1796
        for body in ("**After landing**\n- Nothing to run on an install\n\nEpic: #1\nBlocked by: none.\n\nPriority: P1. Size: XS.",
                     "## Machine step\r\n\r\nNothing.\r\n", "**Machine step:** nothing to do.", "**After landing**: Nothing"):
            with self.subTest(body=body), open(os.devnull, "w") as log:
                _, out = quiet(cmd_land.pending_step, self.wt, "9", body, log)
                self.assertEqual([], cmd_owner.items())
                self.assertEqual("", out)

    def test_the_step_holds_only_its_own_sections_text(self):  # #1796
        ends = ("## Notes\nmore", "**Check before landing**\nmore", "**Notes:**\r\nmore", "Epic: #1", "Blocked by: none.", "**Priority:** P1.",
                "Existing coverage checked: none.", "Fit: more", "Files area: a.py", "Removes tests: a.py::t")
        rows = [(f"## After landing\r\n\r\nRun x.\r\n{end}", "Run x.") for end in ends]
        rows += [("**After landing, on each install**\nRun x.", "Run x."), ("### Machine step (each server)\nRun x.", "Run x."),
                 ("## After landing\nRun x.\n**Machine step:** run y.", "Run x. run y."),
                 ("## After landing\nNothing.\n## Machine step\nRun x.", "Run x."),
                 ("## After landing\nRun x.\n**Note:** run y.", "Run x. **Note:** run y.")]
        with open(os.devnull, "w") as log:
            for number, (body, step) in enumerate(rows):
                with self.subTest(body=body):
                    quiet(cmd_land.pending_step, self.wt, str(number), body, log)
                    self.assertEqual(f"{cmd_land.PENDING} for story #{number}: {step}", self.lines()[-1]["step"])

    def test_a_refused_landing_adds_no_owner_line(self):
        self.body = self.BODY
        (self.wt / "dirty.txt").write_text("d")
        self.assertEqual(1, self.land()[0])
        self.assertEqual([], cmd_owner.items())

    def test_an_open_line_is_not_added_twice_and_leaves_the_stop_line_alone(self):
        cmd_owner.add("drain", "Story #9 waits on you", extra={"key": "policy-stop:#9", "story": 9})
        with open(os.devnull, "w") as log:
            for _ in range(2):
                quiet(cmd_land.pending_step, self.wt, "9", self.BODY, log)
        self.assertEqual(1, len(self.lines()))
        self.assertEqual(2, len(cmd_owner.open_items()))

    def test_a_step_the_queue_refuses_as_a_secret_is_still_queued_without_its_text(self):
        self.body = "### Machine step\nSet token=abc123 on the server."
        code, out = self.land()
        self.assertEqual(0, code, out)
        [item] = self.lines()
        self.assertIn("#9", item["step"])
        self.assertNotIn("abc123", item["step"] + out)

    def test_a_queue_that_cannot_be_written_still_lands_and_says_the_step_is_pending(self):
        self.body = self.BODY
        with mock.patch.object(cmd_owner, "add", side_effect=OSError("disk full")):
            code, out = self.land()
        self.assertEqual(0, code, out)
        self.assertIn(cmd_land.PENDING, out)
        self.assertIn("no owner line was written: disk full", out)


class TestDeclaredRemovals(Base):
    """A story's `Removes tests:` line lets the tests it names go whole, and nothing else (#1484)."""

    def setUp(self):
        super().setUp()
        self.body = f"Removes tests: {NAMED}\n\nFiles area: {GUIDE}, b.txt"
        (self.wt / "tests").mkdir()
        self.commit(GUIDE_TESTS)
        git(self.wt, "push", "-q", "origin", "HEAD:main")

    def commit(self, text):
        (self.wt / GUIDE).write_text(text)
        git(self.wt, "add", "."); git(self.wt, "commit", "-q", "-m", "Trim the guide tests (#9)")

    def refused(self, *named):
        code, out = self.land()
        self.assertEqual(1, code, out)
        self.assertIn("RESULT weakened-test", out)
        log = (self.root / "home" / "land" / "land-main-9.log").read_text()
        for text in named:
            self.assertIn(text, log)
        return log

    def test_a_named_test_deleted_whole_lands_and_is_named_in_the_log_and_on_the_story(self):
        self.commit(GUIDE_TESTS.replace(NAMED_TEST, ""))
        with mock.patch.object(cmd_land, "_validates", return_value=True) as validates:
            code, out = self.land()
        self.assertEqual(0, code, out)
        self.assertIn("RESULT pushed", out)
        validates.assert_called_once()
        self.assertIn(NAMED, (self.root / "home" / "land" / "land-main-9.log").read_text())
        self.comment.assert_called_once()
        self.assertIn(NAMED, self.comment.call_args.args[2])

    def test_an_assertion_removed_from_a_named_test_that_stays_is_refused(self):
        self.commit(GUIDE_TESTS.replace("        self.assertEqual(1, 1)\n", ""))
        self.refused(f"{GUIDE}:6 removes 1 assertion(s)", f"`Removes assertions: {GUIDE}::TestGuide::{NAMED.partition('::')[2]}`", "a renamed test excuses nothing")  # #2095

    def test_a_declared_assertion_cut_from_a_test_that_stays_lands_and_a_second_cut_is_refused(self):  # #1955
        self.body = f"Removes assertions: {NAMED}\n\nFiles area: {GUIDE}"
        self.commit(GUIDE_TESTS.replace("        self.assertEqual(1, 1)\n", "").replace("        self.assertIsNone(None)\n", ""))
        self.refused(f"{GUIDE}:")
        self.commit(GUIDE_TESTS.replace("        self.assertEqual(1, 1)\n", ""))
        with mock.patch.object(cmd_land, "_validates", return_value=True):
            code, out = self.land()
        self.assertEqual(0, code, out)

    def test_a_declared_assertion_cut_in_a_file_the_files_area_does_not_list_is_refused_and_named(self):  # #1955
        self.body = f"Removes assertions: {NAMED}\n\nFiles area: b.txt"
        self.commit(GUIDE_TESTS.replace("        self.assertEqual(1, 1)\n", ""))
        self.assertIn(f"{GUIDE} is on the Removes assertions line and the Files area does not list it", self.refused())

    def test_a_named_file_the_files_area_does_not_list_is_refused_and_named(self):
        self.body = f"Removes tests: {NAMED}\n\nFiles area: b.txt"
        self.commit(GUIDE_TESTS.replace(NAMED_TEST, ""))
        self.refused(f"{GUIDE} is on the Removes tests line and the Files area does not list it")

    def test_an_unnamed_removal_beside_a_named_one_is_refused_at_its_own_line(self):
        self.commit(GUIDE_TESTS.replace(NAMED_TEST, "").replace("        self.assertIsNone(None)\n", ""))
        self.refused(f"{GUIDE}:6 removes 1 assertion(s)")
        self.comment.assert_not_called()

    def test_a_declared_story_still_cannot_add_a_skip_or_a_trailing_true(self):
        trimmed = GUIDE_TESTS.replace(NAMED_TEST, "")
        self.commit(trimmed.replace("    def test_the_guide_opens", f"    {SKIP_LINE}\n    def test_the_guide_opens") + f"# {OR_TRUE_LINE}\n")
        self.refused("adds a skip", "to a test command")

    def test_a_story_with_no_declaration_is_refused_as_before(self):
        self.body = f"Files area: {GUIDE}"
        self.commit(GUIDE_TESTS.replace(NAMED_TEST, ""))
        self.refused(f"{GUIDE}:4 removes 2 assertion(s)")

    def test_a_name_two_tests_share_excuses_neither_until_the_class_is_named(self):
        twin = GUIDE_TESTS + "\n\nclass TestOther(unittest.TestCase):\n" + NAMED_TEST
        self.commit(twin)
        git(self.wt, "push", "-q", "origin", "HEAD:main")
        self.commit(GUIDE_TESTS)
        self.assertEqual(([], {}), cmd_land._removed_whole(self.wt, "origin/main", [NAMED]))
        by_class = NAMED.replace("::", "::TestOther::")
        self.assertEqual([by_class], cmd_land._removed_whole(self.wt, "origin/main", [by_class])[0])

    def test_a_named_test_that_is_renamed_excuses_no_assertion_removed_elsewhere(self):
        self.commit(GUIDE_TESTS.replace("names_every_command", "names_commands").replace(OPENS_ASSERTS, "        pass\n"))
        self.refused(f"{GUIDE}:10 removes 2 assertion(s)")
        self.comment.assert_not_called()

    def test_a_named_test_moved_to_another_class_excuses_nothing(self):
        self.body = f"Removes tests: {GUIDE}::TestGuide::test_the_guide_names_every_command\nFiles area: {GUIDE}"
        moved = GUIDE_TESTS.replace(NAMED_TEST, "").replace(OPENS_ASSERTS, "        pass\n") + "\n\nclass TestOther(unittest.TestCase):\n" + NAMED_TEST
        self.commit(moved)
        self.refused(f"{GUIDE}:13 removes 2 assertion(s)")

    def test_a_named_assertion_that_reappears_elsewhere_makes_up_for_no_other_removal(self):
        other = GUIDE.replace("guide", "other")
        (self.wt / other).write_text(GUIDE_TESTS.replace("(1, 1)", "(2, 2)"))
        self.commit(GUIDE_TESTS)
        git(self.wt, "push", "-q", "origin", "HEAD:main")
        (self.wt / other).write_text(GUIDE_TESTS.replace("(1, 1)", "(2, 2)").replace(OPENS_ASSERTS, NAMED_TEST.partition("\n")[2]))
        self.commit(GUIDE_TESTS.replace(NAMED_TEST, ""))
        self.refused(f"{other}:11 removes 1 assertion(s)")

    def test_a_deleted_file_excuses_only_the_tests_it_names(self):
        git(self.wt, "rm", "-q", GUIDE); git(self.wt, "commit", "-q", "-m", "Drop the guide tests (#9)")
        self.refused(f"{GUIDE}:1 removes 2 assertion(s)")
        self.body = f"Removes tests: {NAMED}, {GUIDE}::test_the_guide_opens\nFiles area: {GUIDE}"
        code, out = self.land()
        self.assertEqual(0, code, out)

    def test_a_file_deleted_whole_with_every_test_named_takes_its_helpers_assertion_and_one_unnamed_test_refuses(self):  # #1956
        self.commit(GUIDE_TESTS + "\n\ndef helper(case):\n    case.assertTrue(True)\n")
        git(self.wt, "push", "-q", "origin", "HEAD:main")
        git(self.wt, "rm", "-q", GUIDE); git(self.wt, "commit", "-q", "-m", "Drop the guide tests (#9)")
        self.body = f"Removes tests: {NAMED}\nFiles area: {GUIDE}"
        self.refused(f"{GUIDE}:")
        self.body = f"Removes tests: {NAMED}, {NAMED}\nFiles area: {GUIDE}"  # a repeated name is not a second test
        self.refused(f"{GUIDE}:")
        self.body = f"Removes tests: {NAMED}, {GUIDE}::test_the_guide_opens\nFiles area: {GUIDE}"
        code, out = self.land()
        self.assertEqual(0, code, out)


MOVE_FROM, MOVE_TO = "lane/tests/test_lane.py", "extra/tests/test_lane.py"
MOVE_TESTS = """import unittest


class TestLane(unittest.TestCase):
    def test_the_lane_opens(self):
        self.assertTrue(True)
        self.assertEqual(
            1,
            1)

    def test_the_lane_closes(self):
        with self.assertRaises(ValueError):
            int("x")
        self.assertIsNone(None)
"""


class TestMovedTests(Base):
    """A test file that moves with its code lands when each assertion's whole statement is in a new test file (#1577)."""

    def setUp(self):
        super().setUp()
        self.body = "Files area: lane/, extra/"
        self.put(MOVE_FROM, MOVE_TESTS)
        self.put("lane/lane.py", "def lane():\n    return 1\n")
        self.push()

    def put(self, path, text):
        (self.wt / path).parent.mkdir(parents=True, exist_ok=True)
        (self.wt / path).write_text(text)

    def push(self):
        git(self.wt, "add", "."); git(self.wt, "commit", "-q", "-m", "Add the lane (#9)"); git(self.wt, "push", "-q", "origin", "HEAD:main")

    def move(self, files, body=None):
        """The refusal of a commit that moves the lane's code, deletes its test file and writes `files`."""
        (self.wt / "extra").mkdir(exist_ok=True)
        git(self.wt, "mv", "lane/lane.py", "extra/lane.py"); git(self.wt, "rm", "-q", MOVE_FROM)
        for path, text in files.items():
            self.put(path, text)
        git(self.wt, "add", "."); git(self.wt, "commit", "-q", "-m", "Move the lane (#9)")
        return cmd_land.weakening(self.wt, "origin/main", body or self.body)[0]

    def test_a_test_file_moved_with_its_code_lands(self):
        self.assertEqual("", self.move({MOVE_TO: MOVE_TESTS}))
        with mock.patch.object(cmd_land, "_validates", return_value=True):
            code, out = self.land()
        self.assertEqual(0, code, out)
        self.assertIn("RESULT pushed", out)

    def test_a_skip_moves_with_its_deleted_file_and_an_extra_copy_is_refused(self):  # #1819
        skipped = MOVE_TESTS.replace("    def test_the_lane_closes", f"    {SKIP_LINE}\n    def test_the_lane_closes")
        self.put(MOVE_FROM, skipped)
        self.push()
        self.assertEqual("", self.move({MOVE_TO: skipped}))
        self.put(MOVE_TO, skipped + f"\n{SKIP_LINE}\ndef test_more():\n    pass\n")
        git(self.wt, "add", "."); git(self.wt, "commit", "-q", "-m", "Skip more (#9)")
        refused = cmd_land.weakening(self.wt, "origin/main", self.body)[0]
        self.assertEqual(1, refused.count("adds a skip"), refused)

    def test_a_split_into_collected_files_at_another_indentation_lands(self):
        head, tail = MOVE_TESTS.split("    def test_the_lane_closes(self):\n")
        flat = "def test_closes(self):\n" + textwrap.indent(textwrap.dedent(tail), "    ")
        self.assertEqual("", self.move({MOVE_TO: head, "extra/tests/test_lane_closes.py": flat}))

    def test_a_dropped_assertion_is_refused_and_named(self):
        refused = self.move({MOVE_TO: MOVE_TESTS.replace("        self.assertIsNone(None)\n", "")})
        self.assertIn(f"{MOVE_FROM}:1 removes 1 assertion(s)", refused)
        self.assertIn("unmatched in the new test files: self.assertIsNone(None)", refused)

    def test_a_changed_continuation_line_leaves_the_statement_unmatched(self):
        refused = self.move({MOVE_TO: MOVE_TESTS.replace("            1)\n", "            2)\n")})
        self.assertIn("removes 1 assertion(s)", refused)
        self.assertIn("unmatched in the new test files: self.assertEqual( 1, 1)", refused)

    def test_a_changed_body_of_an_asserting_block_leaves_it_unmatched(self):
        self.assertIn("unmatched in the new test files: with self.assertRaises(ValueError): int(\"x\")", self.move({MOVE_TO: MOVE_TESTS.replace('int("x")', "pass")}))

    def test_one_added_copy_covers_only_one_of_two_removals(self):
        self.put(MOVE_FROM, MOVE_TESTS + "        self.assertIsNone(None)\n")
        self.push()
        refused = self.move({MOVE_TO: MOVE_TESTS})
        self.assertIn("removes 1 assertion(s)", refused)
        self.assertIn("unmatched in the new test files: self.assertIsNone(None)", refused)

    def test_a_file_the_runner_does_not_collect_covers_nothing(self):
        self.assertIn(f"{MOVE_FROM}:1 removes 4 assertion(s)", self.move({"extra/tests/lane.py": MOVE_TESTS}))

    def test_a_test_file_that_was_there_and_gains_the_assertions_covers_them(self):  # #1951
        for held in ("", MOVE_TESTS):  # the file held nothing, or the statements once already: each copy covers one removal
            with self.subTest(held=bool(held)):
                git(self.wt, "reset", "-q", "--hard", "origin/main")
                self.put(MOVE_TO, held)
                self.push()
                self.assertEqual("", self.move({MOVE_TO: held + MOVE_TESTS}))

    def test_a_statement_only_quoted_in_a_new_file_covers_nothing(self):
        self.assertIn("removes 4 assertion(s)", self.move({MOVE_TO: f"TEXT = '''\n{MOVE_TESTS}'''\n"}))

    def test_the_copy_of_a_declared_removal_covers_no_other_removal(self):
        self.put(MOVE_FROM, MOVE_TESTS + "\n    def test_the_lane_waits(self):\n        self.assertIsNone(None)\n")
        self.push()
        body = f"Removes tests: {MOVE_FROM}::test_the_lane_waits\nFiles area: {MOVE_FROM}, extra/"
        self.assertIn("removes 1 assertion(s)", self.move({MOVE_TO: MOVE_TESTS}, body))


RENAMED_TESTS = """import unittest

import lane


class TestLane(unittest.TestCase):
    def test_the_lane_opens(self):
        self.assertEqual(
            1,
            lane.lane())

    def test_the_lane_is_named(self):
        self.assertIn("lane", lane.__name__)
"""
RENAMED_TO = "extra/tests/test_track.py"
RENAMED_MOVED = RENAMED_TESTS.replace("import lane", "import track").replace("lane.lane()", "track.lane()").replace(
    '"lane", lane.__name__', '"track", track.__name__')
KEPT_TEST = "\n\nclass TestStays(unittest.TestCase):\n    def test_stays(self):\n        self.assertTrue(True)\n"


class TestMovedWithRenamedModule(Base):
    """A test that moves to a new file and calls its module by the new name lands (#1584)."""

    put, push = TestMovedTests.put, TestMovedTests.push

    def setUp(self):
        super().setUp()
        self.body = "Files area: lane/, extra/"
        self.put(MOVE_FROM, RENAMED_TESTS)
        self.put("lane/lane.py", "def lane():\n    return 1\n")
        self.push()

    def move(self, files, module="extra/track.py", keep=None):
        """The refusal of a commit that renames the lane's module to `module`, writes `files` and deletes the old test file, or leaves `keep` in it."""
        (self.wt / "extra").mkdir(exist_ok=True)
        git(self.wt, "mv", "lane/lane.py", module)
        if keep is None:
            git(self.wt, "rm", "-q", MOVE_FROM)
        else:
            self.put(MOVE_FROM, keep)
        for path, text in files.items():
            self.put(path, text)
        git(self.wt, "add", "."); git(self.wt, "commit", "-q", "-m", "Rename the lane (#9)")
        return cmd_land.weakening(self.wt, "origin/main", self.body)[0]

    def test_the_same_assertions_under_the_new_module_name_land(self):
        self.assertEqual("", self.move({RENAMED_TO: RENAMED_MOVED}))
        with mock.patch.object(cmd_land, "_validates", return_value=True):
            code, out = self.land()
        self.assertEqual(0, code, out)
        self.assertIn("RESULT pushed", out)

    def test_a_changed_expected_value_still_counts(self):
        refused = self.move({RENAMED_TO: RENAMED_MOVED.replace("            1,\n", "            2,\n")})
        self.assertIn(f"{MOVE_FROM}:1 removes 1 assertion(s)", refused)
        self.assertIn("unmatched in the new test files: self.assertEqual( 1, lane.lane())", refused)

    def test_a_name_the_commit_creates_no_module_for_still_counts(self):
        self.assertIn(f"{MOVE_FROM}:1 removes 2 assertion(s)", self.move({RENAMED_TO: RENAMED_MOVED.replace("track", "road")}))

    def test_a_word_that_named_no_module_still_counts(self):
        refused = self.move({RENAMED_TO: RENAMED_MOVED.replace("self.assertIn", "track.assertIn")})
        self.assertIn(f"{MOVE_FROM}:1 removes 1 assertion(s)", refused)

    def test_a_test_moved_out_of_a_file_that_stays_is_not_counted(self):
        self.put(MOVE_FROM, RENAMED_TESTS + KEPT_TEST)
        self.push()
        self.assertEqual("", self.move({RENAMED_TO: RENAMED_MOVED}, keep="import unittest\n" + KEPT_TEST))

    def test_an_identical_test_moved_out_of_a_file_that_stays_is_not_counted(self):
        self.put(MOVE_FROM, RENAMED_TESTS + KEPT_TEST)
        self.push()
        self.assertEqual("", self.move({RENAMED_TO: RENAMED_TESTS}, keep="import unittest\n" + KEPT_TEST))

    def test_one_added_statement_covers_one_removal_from_a_file_that_stays(self):
        twice = "        self.assertIn(\"lane\", lane.__name__)\n"
        self.put(MOVE_FROM, RENAMED_TESTS + twice + KEPT_TEST)
        self.push()
        refused = self.move({RENAMED_TO: RENAMED_MOVED}, keep="import unittest\n" + KEPT_TEST)
        self.assertIn("removes 1 assertion(s)", refused)
        self.assertIn("unmatched in the new test files: self.assertIn(\"lane\", lane.__name__)", refused)

    def test_a_copy_of_a_statement_that_only_changed_place_covers_no_removal(self):
        self.put(MOVE_FROM, RENAMED_TESTS + KEPT_TEST)
        self.push()
        opens = RENAMED_TESTS[:RENAMED_TESTS.index("    def test_the_lane_is_named")]
        refused = self.move({RENAMED_TO: RENAMED_MOVED.replace('self.assertIn("track", track.__name__)', "self.assertTrue(True)")},
                            keep=KEPT_TEST + opens)
        self.assertIn(f"{MOVE_FROM}:", refused)
        self.assertIn("removes 1 assertion(s)", refused)

    def test_a_statement_edited_in_place_takes_no_copy_from_a_moved_one(self):
        edited = "lane/tests/test_b.py"  # sorts before the file whose tests move
        self.put(edited, RENAMED_TESTS)
        self.push()
        self.assertEqual("", self.move({RENAMED_TO: RENAMED_TESTS, edited: RENAMED_TESTS.replace('"lane", lane', '"road", lane')}))

    def test_a_file_that_edits_one_test_and_moves_another_leaves_the_copy_to_the_file_that_moved_it(self):
        edited = "lane/tests/test_b.py"
        other = "        self.assertTrue(lane.lane())\n"
        self.put(edited, RENAMED_TESTS + other + KEPT_TEST)
        self.put(MOVE_FROM, RENAMED_TESTS + KEPT_TEST)
        self.push()
        keep = RENAMED_TESTS.replace('        self.assertIn("lane", lane.__name__)\n', "        pass\n") + KEPT_TEST
        self.assertEqual("", self.move({RENAMED_TO: RENAMED_TESTS + other,
                                        edited: RENAMED_TESTS.replace('"lane", lane', '"road", lane') + KEPT_TEST}, keep=keep))


def _gated(module, reason="'needs the tool'", indent="    "):
    return indent + "@" + "unittest.skip" + f"Unless({module}.have(), {reason})\n"


def _suite(imports="import old\n", gate=_gated("old"), second="", body="pass"):
    return (f"import unittest\n\n{imports}\n\nclass TestLane(unittest.TestCase):\n{gate}    def test_opens(self):\n        {body}\n\n"
            f"{second}    def test_closes(self):\n        pass\n")


NEW_SUITE = _suite("import new\n", _gated("new"))
SUITE = "tests/test_gate.py"
REPO = {SUITE: _suite(), "lib/old.py": "from new import have\n", "lib/new.py": "def have():\n    return True\n"}


class TestSkipFollowsAReExport(Base):
    """A skip decorator that only follows a removed re-export is not a new skip (#1625)."""

    put = TestMovedTests.put

    def check(self, after=None, before=None):
        """The refusal of a commit that writes `after` over a base holding REPO, changed by `before`."""
        git(self.wt, "reset", "-q", "--hard", "origin/main"); git(self.wt, "clean", "-qfd")
        for files, message in (({**REPO, **(before or {})}, "base"), ({SUITE: NEW_SUITE, "lib/old.py": "", **(after or {})}, "change")):
            for path, text in files.items():
                self.put(path, text)
            git(self.wt, "add", "."); git(self.wt, "commit", "-q", "-m", f"{message} (#9)")
        return cmd_land.weakening(self.wt, "HEAD~1", "")[0]

    def test_a_skip_that_follows_a_removed_re_export_lands(self):
        for path, text in REPO.items():
            self.put(path, text)
        git(self.wt, "add", "."); git(self.wt, "commit", "-q", "-m", "Gate the lane (#9)"); git(self.wt, "push", "-q", "origin", "HEAD:main")
        self.put(SUITE, NEW_SUITE); self.put("lib/old.py", "")
        git(self.wt, "add", "."); git(self.wt, "commit", "-q", "-m", "Drop the re-export (#9)")
        with mock.patch.object(cmd_land, "_validates", return_value=True):
            code, out = self.land()
        self.assertEqual(0, code, out)
        self.assertIn("RESULT pushed", out)

    def test_aliases_packages_and_a_kept_re_export_are_followed(self):
        aliased = {SUITE: _suite("import pkg.old as a\n", _gated("a")), "lib/pkg/old.py": "from pkg.new import have as have\n",
                   "lib/pkg/new/__init__.py": REPO["lib/new.py"]}
        self.assertEqual("", self.check({SUITE: _suite("import pkg.new as b\n", _gated("b"))}, aliased))
        self.assertEqual("", self.check({"lib/old.py": REPO["lib/old.py"]}))

    def test_one_removed_line_pays_for_one_added_line(self):
        refused = self.check({SUITE: _suite("import new\n", _gated("new") * 2)})
        self.assertIn(f"{SUITE}:8 adds a skip", refused)
        self.assertEqual(1, refused.count("adds a skip"), refused)
        self.assertEqual("", self.check({SUITE: _suite("import new\n", _gated("new") * 2)},
                                        {SUITE: _suite(gate=_gated("old") * 2)}))

    def test_an_unmet_condition_is_refused(self):
        imports = "import new\nimport old\n"
        cases = {
            "the reason also changes": ({SUITE: _suite("import new\n", _gated("new", "'later'"))}, {}),
            "the name also changes": ({SUITE: NEW_SUITE.replace("new.have()", "new.other()")}, {}),
            "it moves to another function": ({SUITE: _suite("import new\n", "", _gated("new"))}, {}),
            "it moves past a kept line": ({SUITE: _suite("import new\n", "    @staticmethod\n" + _gated("new"))},
                                          {SUITE: _suite(gate=_gated("old") + "    @staticmethod\n")}),
            "it is a call": ({SUITE: _suite("import new\n", "", body="self.skip" + "Test(new.have())")},
                             {SUITE: _suite(gate="", body="self.skip" + "Test(old.have())")}),
            "no removed line is left": ({SUITE: _suite("import new\n", _gated("new"))}, {SUITE: _suite(gate="")}),
            "the decorator spans lines": ({SUITE: _suite("import new\n", _gated("new", "\n        'x'"))},
                                          {SUITE: _suite(gate=_gated("old", "\n        'x'"))}),
            "the change is inside a string": ({SUITE: _suite(imports, _gated("old", "'new.have'"))},
                                              {SUITE: _suite(imports, _gated("old", "'old.have'"))}),
            "the change is inside an f-string": ({SUITE: _suite(imports, _gated("old", "f'{new.have}'"))},
                                                 {SUITE: _suite(imports, _gated("old", "f'{old.have}'"))}),
            "two names change": ({SUITE: _suite("import new\n", _gated("new", "new.have"))}, {SUITE: _suite(gate=_gated("old", "old.have"))}),
            "the test file did not parse": ({}, {SUITE: _suite() + "(\n"}),
            "the test file does not parse": ({SUITE: NEW_SUITE + "(\n"}, {}),
            "the test file had a star import": ({}, {SUITE: _suite("import old\nfrom os import *\n")}),
            "the test file has a star import": ({SUITE: _suite("import new\nfrom os import *\n", _gated("new"))}, {}),
            "a is bound again": ({}, {SUITE: _suite(body="old = 1")}),
            "b is bound again": ({SUITE: _suite("import new\n", _gated("new"), body="new = 1")}, {}),
            "b is imported conditionally": ({SUITE: _suite("if True:\n    import new\n", _gated("new"))}, {}),
            "b is a from import": ({SUITE: _suite("from lib import new\n", _gated("new"))}, {}),
            "A has a star import": ({}, {"lib/old.py": "from new import have\nfrom os import *\n"}),
            "A defines the name": ({}, {"lib/old.py": "def have():\n    return False\n"}),
            "A binds the name again": ({}, {"lib/old.py": "from new import have\nhave = None\n"}),
            "A imports it conditionally": ({}, {"lib/old.py": "try:\n    from new import have\nexcept ImportError:\n    pass\n"}),
            "A imports it from elsewhere": ({}, {"lib/old.py": "from other import have\n"}),
            "A imports another name as it": ({}, {"lib/old.py": "from new import other as have\n"}),
            "A imports it relatively": ({}, {"lib/old.py": "from .new import have\n"}),
            "two files are module A": ({}, {"extra/old.py": "from new import have\n"}),
            "two files are module B": ({}, {"extra/new.py": ""}),
            "the commit adds a second module B": ({"extra/new.py": "def have():\n    return False\n"}, {}),
        }
        for difference, (after, before) in cases.items():
            with self.subTest(difference):
                self.assertIn("adds a skip", self.check(after, before))


OR = "|" + "| true"
QUIET = f"2>/dev/null {OR}"
FREEZE = f'freeze() {{ local c; kill -STOP "$1" {QUIET}; for c in $(pgrep -P "$1" 2>/dev/null); do freeze "$c"; done; }}\n'
END = f'end_children() {{ local c; for c in $(pgrep -P "$1" 2>/dev/null); do kill -TERM "$c" {QUIET}; kill -CONT "$c" {QUIET}; done; }}\n'
STOP = f'stop_tree() {{ freeze "$1"; end_children "$1"; kill -KILL "$1" {QUIET}; }}\n'
SCRIPT = "scripts/validate.sh"
SHELL = "#!/usr/bin/env bash\n"
GUARDS = SHELL + FREEZE + END + STOP


def _stop(*body, opener="stop() {", closer="}"):
    return "\n".join([opener, *(f"  {line}" for line in body), closer]) + "\n"


class CommitCheck(Base):
    put = TestMovedTests.put

    def commits(self, before, after):
        """The refusal of a commit that writes the files of `after` over a base holding those of `before`."""
        git(self.wt, "reset", "-q", "--hard", "origin/main"); git(self.wt, "clean", "-qfd")
        for files, message in ((before, "base"), (after, "change")):
            for path, text in files.items():
                self.put(path, text)
            git(self.wt, "add", "."); git(self.wt, "commit", "-q", "--allow-empty", "-m", f"{message} (#9)")
        return cmd_land.weakening(self.wt, "HEAD~1", "")[0]


class TestStopGuards(CommitCheck):
    """A signal guard in a stop function of a shell validation script is no weakened test (#1665)."""

    def script(self, after, before="exit 0\n", path=SCRIPT):
        return self.commits({path: before}, {path: after})

    def test_three_stop_functions_land(self):
        (self.wt / SCRIPT).write_text(GUARDS)
        git(self.wt, "add", "."); git(self.wt, "commit", "-q", "-m", "Stop the children (#9)")
        with mock.patch.object(cmd_land, "_validates", return_value=True):
            code, out = self.land()
        self.assertEqual(0, code, out)
        self.assertIn("RESULT pushed", out)

    def test_each_allowed_form_passes(self):
        kill = f'kill -9 123 "$!" "$name" "${{name}}" "$9" "$@" >/dev/null 2>&1 {OR}'
        cases = {
            "every target and redirection": SHELL + _stop(kill),
            "every signal": SHELL + _stop(*(f'kill -{sig} "$1" {OR}' for sig in "TERM KILL INT HUP STOP CONT 15 9 2 1".split())),
            "a loop over lines, with comments": SHELL + _stop("# the children", "local a b", 'for b in "$@" $(pgrep -P "$!" 2>/dev/null)', "do",
                                                              f'kill -9 "$b" {QUIET}', "sleep 1", "done", closer="}  # done"),
            "a comment between the code and the opener": SHELL + "echo\n\n# stops\n" + _stop(kill),
            "a call to a stop function below": SHELL + _stop(kill, "later") + _stop(kill, opener="later() {"),
            "a shebang and no suffix": SHELL + _stop(kill),
        }
        for form, text in cases.items():
            with self.subTest(form):
                self.assertEqual("", self.script(text, path=".githooks/pre-commit" if "suffix" in form else SCRIPT))

    def test_anything_else_in_or_after_the_function_is_refused(self):
        guard = f'kill -9 "$1" {QUIET}'
        lines = [f'kill "$1" {OR}', f'kill -USR1 "$1" {OR}', f'kill -s TERM "$1" {OR}', f'kill -9 -KILL "$1" {OR}', f"kill -9 {OR}",
                 f"kill -9 $1 {OR}", f"kill -9 $! {OR}", f'kill -9 "$10" {OR}', f'kill -9 "$*" {OR}', f'kill -9 "${{1:-0}}" {OR}',
                 f"kill -9 -1 {OR}", f'kill -9 "a$b" {OR}', f'kill -9 "$1" 2> /dev/null {OR}', f'kill -9 "$1" &>/dev/null {OR}',
                 f'kill -9 "$1" >out {OR}', f'make "$1" {OR}']
        cases = {line: _stop(line) for line in lines}
        for line in ("echo", "local c=1", "local -r c", 'for c in "$1"; do sleep 1; done', 'local c; for c in *; do sleep 1; done',
                     'local c; for c in $(pgrep -f "$1" 2>/dev/null); do sleep 1; done', 'local c; for c in "$1"; do sleep 1; done 2>/dev/null',
                     "sleep 0.5", "sleep 1 &", "sleep 1 && sleep 1", "sleep 1 # wait", "stop 1", "other", "done", "# a \\", "sleep 1;;"):
            cases[line] = _stop(guard, line)
        for closer in ("} 2>/dev/null", "} &", "} && echo", "}; echo", "}#", f"}} {OR}", ""):
            cases[f"closed by {closer!r}"] = _stop(guard, closer=closer)
        cases["an indented opener"] = "  " + _stop(guard)
        cases["another opener"] = _stop(guard, opener="function stop {")
        cases["a call to a function that is none"] = _stop(guard, "other") + _stop(guard, "echo", opener="other() {")
        cases["a carriage return"] = _stop(guard) + "echo\r\n"
        for difference, text in cases.items():
            with self.subTest(difference):
                self.assertIn("adds " + "|" + "| true", self.script(SHELL + text))

    def test_only_a_shell_validation_script_outside_test_and_workflow_folders_counts(self):
        for path, text in (("tests/validate.sh", GUARDS), (".github/workflows/validate.sh", GUARDS), ("scripts/validate.py", "\n" + FREEZE),
                           (SCRIPT, "#!/usr/bin/env python3\n" + FREEZE)):
            with self.subTest(path):
                self.assertIn(f"{path}:2 adds", self.script(text, path=path))

    def test_a_line_with_another_swallowed_result_is_refused(self):
        refused = self.script(GUARDS.replace(STOP, STOP.rstrip() + f" # make {OR}\n") + f"make {OR}\n")
        self.assertIn(f"{SCRIPT}:4 adds", refused)
        self.assertIn(f"{SCRIPT}:5 adds", refused)
        self.assertEqual(2, refused.count("adds"), refused)

    def test_a_function_joined_to_the_line_before_is_refused(self):
        for above in ("echo \\", "echo |", "echo |&", "echo &&", f"echo {'|' * 2}", "echo # then", "echo |\n\n# why"):
            with self.subTest(above):
                self.assertIn("adds", self.script(f"{SHELL}{above}\n{FREEZE}"))

    def test_a_redefined_name_is_refused(self):
        extra = ["kill() { :; }", "function pgrep { :; }", "  sleep () { :; }", "alias true=false", "alias -g a=b 'local'=c", "freeze() { :; }",
                 "function freeze { :; }", "alias freeze=:", "if x; then kill\\\n() { :; }; fi"]
        for line in extra:
            with self.subTest(line):
                self.assertIn("adds", self.script(GUARDS + line + "\n"))

    def test_a_guard_that_stops_qualifying_is_refused_without_an_added_line(self):
        held = SHELL + _stop(f'kill -9 "$1" {QUIET}', "sleep 1")
        self.assertEqual("", self.script("echo\n" + held.replace("sleep 1", "sleep 2"), held))
        self.assertEqual("", self.script(SHELL + _stop("sleep 1"), held), "a removed guard")
        cases = {"a statement": held.replace("sleep 1", "echo"), "text after the brace": held.replace("\n}", "\n} 2>/dev/null"),
                 "an alias": held + "alias kill=:\n", "another shell": held.replace("bash", "fish"),
                 "a joined line": held.replace("stop()", "echo |\nstop()")}
        for difference, text in cases.items():
            with self.subTest(difference):
                refused = self.script(text, held)
                self.assertIn(f"{SCRIPT}:{text.split(chr(10)).index(f'  kill -9 \"$1\" {QUIET}') + 1} keeps", refused)
                self.assertNotIn("adds", refused)


GATE = "unittest.skip" + 'Unless(shutil.which("node"), "needs node")'
IMPORTS = "import shutil\nimport unittest\n\n"
GATED = f"{IMPORTS}\n@{GATE}\nclass TestA(unittest.TestCase):\n    def test_a(self):\n        pass\n\n\nclass TestB(unittest.TestCase):\n    @{GATE}\n    def test_b(self):\n        pass\n"


def _shared(name="needs_node", call=GATE):
    return GATED.replace(f"\n@{GATE}\nclass TestA", f"{name} = {call}\n@{name}\nclass TestA").replace(f"    @{GATE}", f"    @{name}")


class TestSharedSkip(CommitCheck):
    """Identical skips that become one name are no new skip (#1665)."""

    def gate(self, after=None, before=GATED, others=None):
        return self.commits({SUITE: before}, {SUITE: _shared() if after is None else after, **(others or {})})

    def test_identical_skips_that_become_one_name_pass(self):
        self.assertEqual("", self.gate())
        call = "unittest.skip" + 'Unless(all(shutil.which(c) for c in ("node",)) and (lambda x: len(x))("a"), "needs node")'
        self.assertEqual("", self.gate(_shared(call=call), GATED.replace(GATE, call)))

    def test_the_name_used_anywhere_else_is_refused(self):
        after = _shared()
        cases = {
            "a comment": (after + "# needs_node\n", {}),
            "a call": (after + "needs_node(print)\n", {}),
            "a use that held no skip": (after + "\n\n@needs_node\nclass TestC:\n    pass\n", {}),
            "two uses for one removed skip": (after.replace("    @needs_node\n", "    @needs_node\n    @needs_node\n"), {}),
            "a use that moved": (after.replace("def test_b", "def test_c"), {}),
            "a shared qualified name": (after + "\n    def test_b(self):\n        pass\n", {}),
            "a use with a comment": (after.replace("    @needs_node", "    @needs_node  # here"), {}),
            "one use": (after.replace("    @needs_node\n", ""), {}),
            "another Python file": (after, {"lib/gates.py": "from test_gate import needs_node\n"}),
        }
        for difference, (text, others) in cases.items():
            with self.subTest(difference):
                self.assertIn("adds a skip", self.gate(text, others=others))

    def test_a_name_with_a_meaning_is_refused(self):
        self.assertIn("adds a skip", self.gate(before=GATED + "# needs_node\n", after=_shared() + "# kept\n"))
        for name in ("any", "pytestmark", "load_tests", "__node__", "test_node", "setUpNode", "tearDownNode"):
            with self.subTest(name):
                self.assertIn("adds a skip", self.gate(_shared(name)))

    def test_anything_but_the_same_skip_is_refused(self):
        after, line = _shared(), f"needs_node = {GATE}\n"
        cases = {
            "another condition": (_shared(call=GATE.replace('"node")', '"git")')), GATED),
            "another reason": (_shared(call=GATE.replace("needs node", "later")), GATED),
            "a second target": (after.replace(line, "other = " + line), GATED),
            "a second statement": (after.replace(line, line.rstrip() + "; shutil = None\n"), GATED),
            "a comment on the line": (after.replace(line, line.rstrip() + "  # node\n"), GATED),
            "not at the top level": (after.replace(line, "if True:\n    " + line), GATED),
            "a blank line after it": (after.replace(line, line + "\n"), GATED),
            "a statement before the last use": (after.replace("class TestB", "shutil.which = bool\n\n\nclass TestB"), GATED),
        }
        for difference, call, imports in (
                ("an import below", GATE, "import unittest\n\n"),
                ("a name bound twice", GATE, "import shutil\nimport unittest\nshutil = None\n\n"),
                ("a name that is no import", GATE, "import unittest\nshutil = None\n\n"),
                ("a conditional import", GATE, "import unittest\nif True:\n    import shutil\n\n"),
                ("a builtin the file binds", GATE.replace('shutil.which("node")', "any([])"), IMPORTS + "any = all\n"),
                ("a walrus", GATE.replace('shutil.which("node")', '(n := shutil.which("node"))'), IMPORTS)):
            below = "\nimport shutil\n" if difference == "an import below" else ""
            cases[difference] = tuple(text.replace(IMPORTS, imports) + below for text in (_shared(call=call), GATED.replace(GATE, call)))
        for difference, (text, before) in cases.items():
            with self.subTest(difference):
                self.assertIn("adds a skip", self.gate(text, before))


class TestRemovalReader(unittest.TestCase):
    """The reader checks each test a story names for removal, on a routine story too (#1484)."""

    def test_every_line_is_read_and_a_mention_in_prose_is_not(self):
        body = "**Removes tests:** `t/a.py::test_a`, tests/b.py::B::test_b.\nRemoves tests: tests/c.py::test_c (wording only)\n"
        self.assertEqual(["t/a.py::test_a", "tests/b.py::B::test_b", "tests/c.py::test_c"], intake.removed_tests(body))
        self.assertEqual([], intake.removed_tests('    Given a story body with the line "Removes tests: tests/a.py::test_a"\n'))

    def test_a_routine_story_that_removes_tests_is_read_and_the_brief_asks_about_each(self):
        briefs = []

        def run(prompt, cwd, **kw):
            briefs.append(prompt)
            return {"code": 0, "text": "PASS", "tokens": 1, "session_id": "c1"}

        home = temp_dir(self)
        with mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(home)}), mock.patch.object(agent_loop, "validation_command", return_value=["true"]):
            for task in ("A routine story", f"A trim story\nRemoves tests: {NAMED}\n"):
                agent_loop.run_loop(task, home, "s1", run=run, check=lambda cwd: (True, ""), say=lambda *_: None, review_mode="none")
        self.assertEqual(3, len(briefs), "one build for the routine story, a build and a read for the other")
        self.assertIn("confirm for each test it names that the removed test only checked wording or that another test covers", briefs[2])
        self.assertIn("is a finding", briefs[2])
        self.assertIn(NAMED, briefs[2])

    def test_the_builder_brief_of_a_routine_story_that_removes_tests_names_the_reader(self):
        story = {"title": "Trim", "body": "Files area: docs/RULES.md", "labels": [{"name": "S"}, {"name": "P2"}]}
        with mock.patch.object(agent_loop, "review_mode", return_value="none"):
            self.assertIn("commit gates check the commit", cmd_dispatch.headless_brief(9, story, "a"))
            story["body"] += f"\nRemoves tests: {NAMED}"
            self.assertIn("reader reads the commit", cmd_dispatch.headless_brief(9, story, "a"))


class TestStoryReads(Base):
    """The REST read, the comment post and the repo slug run for real here; the landing tests above replace them (#1073)."""

    def test_the_slug_comes_from_the_origin_remote(self):
        git(self.main, "remote", "set-url", "origin", "https://github.com/acme/widgets.git")
        self.assertEqual("acme/widgets", REAL_STORY_SLUG(self.wt))

    def test_the_slug_falls_back_to_the_backlog_config_when_origin_names_no_repo(self):
        git(self.main, "remote", "remove", "origin")
        (self.main / "docs").mkdir(exist_ok=True)
        (self.main / "docs" / "backlog-config.json").write_text(json.dumps({"repoOwner": "acme", "repoName": "gadgets"}))
        self.assertEqual("acme/gadgets", REAL_STORY_SLUG(self.wt))

    def test_the_body_is_read_over_rest_with_a_null_body_read_as_empty(self):
        with mock.patch.object(cmd_land, "_story_slug", return_value="acme/widgets"), \
                mock.patch.object(cmd_land.subprocess, "run", return_value=mock.Mock(returncode=0, stdout="Files area: a.txt\n")) as run:
            self.assertEqual("Files area: a.txt\n", REAL_STORY_BODY(self.wt, "9"))
        args = run.call_args.args[0]
        self.assertEqual(["gh", "api", "repos/acme/widgets/issues/9", "--jq", '.body // ""'], args)

    def test_a_failed_rest_read_returns_none_so_the_landing_refuses(self):
        with mock.patch.object(cmd_land, "_story_slug", return_value="acme/widgets"), \
                mock.patch.object(cmd_land.subprocess, "run", return_value=mock.Mock(returncode=1, stdout="")):
            self.assertIsNone(REAL_STORY_BODY(self.wt, "9"))

    def test_no_slug_means_no_body_to_read(self):
        with mock.patch.object(cmd_land, "_story_slug", return_value=""):
            self.assertIsNone(REAL_STORY_BODY(self.wt, "9"))

    def test_the_comment_posts_to_the_story_over_rest(self):
        with mock.patch.object(cmd_land, "_story_slug", return_value="acme/widgets"), mock.patch("log_action.write_refusal", return_value=""), \
                mock.patch.object(cmd_land.subprocess, "run") as run:
            REAL_STORY_COMMENT(self.wt, "9", "Landing refused.", set(), io.StringIO())
        self.assertEqual(["gh", "api", "repos/acme/widgets/issues/9/comments", "-f", "body=Landing refused."], run.call_args.args[0])


class TestLandingCommentsOnlyInTheUsersRepo(Base):
    """A landing posts its story comment only in a repo the account can push to, and lands as before (#1744)."""

    def setUp(self):
        super().setUp()
        self.comment.side_effect = REAL_STORY_COMMENT
        self.body = "Files area: a.txt"  # b.txt is outside it, so the landing has a comment to post
        slug = "/".join(cmd_land.backlog_setup.origin_owner_name(self.main)).lower()
        self.read = f"repos/{slug}"
        p = mock.patch.object(cmd_land, "_gh"); self.sent = p.start(); self.addCleanup(p.stop)

    def land_with(self, push):
        with mock.patch.object(cmd_land.intake, "gh_api", side_effect=lambda args: access(args, push)) as gh:
            code, out = self.land()
        self.assertEqual((0, [mock.call([self.read])]), (code, gh.call_args_list), out)
        self.assertIn("Add b (#9)", git(self.root / "origin.git", "log", "main", "--format=%s").stdout)
        return out

    def test_a_repo_the_account_cannot_push_to_lands_with_one_line_and_no_comment(self):
        out = self.land_with(False)
        self.sent.assert_not_called()
        lines = [line for line in out.splitlines() if line.startswith("No comment is posted on story #9")]
        self.assertEqual(1, len(lines), out)
        self.assertIn("point origin at your own repo", lines[0])

    def test_the_users_own_repo_gets_the_comment_as_before(self):
        self.assertNotIn("No comment is posted", self.land_with(True))
        self.assertIn("outside the Files area: b.txt", self.sent.call_args.args[2])


class TestLandingWritesAreCounted(Base):
    """#1693: each write a landing or a promotion sends is recorded, even at the cap or the drain's share, and a read records nothing."""

    def setUp(self):
        super().setUp()
        self.home = temp_dir(self)
        for p in (mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(self.home), "OLIVERCODE_GH_LANE": ""}),
                  mock.patch.object(cmd_land, "_story_slug", return_value="o/r"), mock.patch.object(cmd_land, "_main_checkout", return_value=None),
                  mock.patch("log_action.write_refusal", return_value="")):
            p.start(); self.addCleanup(p.stop)
        p = mock.patch.object(cmd_land.subprocess, "run", return_value=mock.Mock(returncode=0, stdout=""))
        self.sent = p.start(); self.addCleanup(p.stop)

    def test_a_comment_and_a_label_each_record_one_write(self):
        REAL_STORY_COMMENT(self.wt, "9", "Landed.", set(), io.StringIO())
        self.assertEqual(1, len(recorded_writes(self.home)))
        cmd_land._gh("repos/o/r/issues/9/labels", "-f", "labels[]=on-main")
        self.assertEqual(2, len(recorded_writes(self.home)))

    def test_a_read_records_nothing(self):
        REAL_STORY_BODY(self.wt, "9")
        cmd_land._ci_refusal("o/r", "abc1234")
        self.assertEqual((2, []), (self.sent.call_count, recorded_writes(self.home)))

    def test_at_the_cap_or_the_drains_share_the_write_is_sent_and_recorded_in_its_lane(self):
        for lane, seeded, kind in (("", [time.time() - 120] * 250, float), ("drain", [int(time.time()) - 120] * 150, int)):
            with self.subTest(lane=lane), mock.patch.dict(os.environ, {"OLIVERCODE_GH_LANE": lane}):
                (self.home / "gh-writes.json").write_text(json.dumps(seeded))
                self.sent.reset_mock()
                REAL_STORY_COMMENT(self.wt, "9", "Landed.", set(), io.StringIO())
                self.assertEqual((1, len(seeded) + 1), (self.sent.call_count, len(recorded_writes(self.home))))
                self.assertEqual({kind}, {type(t) for t in recorded_writes(self.home)})


class TestWeakenedTests(unittest.TestCase):
    """The weakening check reads a zero-context diff: a skip, a trailing true and removed assertions (#1073)."""

    def diff(self, path, hunk, *lines):
        return f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n{hunk}\n" + "".join(f"{line}\n" for line in lines)

    def test_assertions_removed_from_a_test_with_no_code_removed_are_refused_at_the_first_one(self):
        rows = cmd_land._changed_lines(self.diff("tests/test_a.py", "@@ -5,2 +5,1 @@",
                                                 "-        self.assertEqual(1, f())", "-        self.assertTrue(g())", "+        pass"))
        self.assertEqual(["tests/test_a.py:5 removes 2 assertion(s) without removing the code they cover"], cmd_land.weakened(rows))

    def test_assertions_may_go_when_the_commit_also_removes_the_code_they_cover(self):
        diff = self.diff("tests/test_a.py", "@@ -5,2 +5,1 @@", "-        self.assertEqual(1, f())", "+        pass")
        diff += self.diff("scripts/lib/a.py", "@@ -9,1 +9,0 @@", "-def f(): return 1")
        self.assertEqual([], cmd_land.weakened(cmd_land._changed_lines(diff)))

    def test_a_one_line_code_edit_does_not_excuse_assertions_removed_from_a_test(self):
        diff = self.diff("tests/test_a.py", "@@ -5,2 +5,1 @@", "-        self.assertEqual(1, f())", "+        pass")
        diff += self.diff("scripts/lib/a.py", "@@ -9,1 +9,1 @@", "-def f(): return 1", "+def f(): return 2")
        self.assertEqual(["tests/test_a.py:5 removes 1 assertion(s) without removing the code they cover"],
                         cmd_land.weakened(cmd_land._changed_lines(diff)))

    def test_blank_lines_removed_from_product_code_do_not_excuse_assertions(self):
        diff = self.diff("tests/test_a.py", "@@ -5,1 +5,0 @@", "-        self.assertTrue(g())")
        diff += self.diff("scripts/lib/a.py", "@@ -9,2 +9,0 @@", "-", "-   ")
        self.assertEqual(["tests/test_a.py:5 removes 1 assertion(s) without removing the code they cover"],
                         cmd_land.weakened(cmd_land._changed_lines(diff)))

    def test_an_assertion_moved_to_another_line_is_not_a_loss(self):
        rows = cmd_land._changed_lines(self.diff("tests/test_a.py", "@@ -5,1 +5,1 @@", "-        self.assertEqual(1, f())", "+        self.assertEqual(1, g())"))
        self.assertEqual([], cmd_land.weakened(rows))

    def test_a_skip_added_to_a_test_names_its_line(self):
        rows = cmd_land._changed_lines(self.diff("tests/test_a.py", "@@ -0,0 +7,1 @@", "+    " + SKIP_LINE))
        self.assertEqual(["tests/test_a.py:7 adds a skip"], cmd_land.weakened(rows))

    def test_or_true_added_to_a_validation_script_is_refused_but_not_added_to_product_code(self):
        flagged = cmd_land._changed_lines(self.diff("scripts/validate.sh", "@@ -1,0 +2,1 @@", "+" + OR_TRUE_LINE))
        self.assertEqual(["scripts/validate.sh:2 adds " + "|" + "| true to a test command"], cmd_land.weakened(flagged))
        product = cmd_land._changed_lines(self.diff("scripts/lib/a.py", "@@ -1,0 +2,1 @@", "+" + OR_TRUE_LINE))
        self.assertEqual([], cmd_land.weakened(product))

    def test_a_deleted_test_file_counts_its_assertions_under_its_own_path(self):
        diff = ("diff --git a/tests/test_gone.py b/tests/test_gone.py\n--- a/tests/test_gone.py\n+++ /dev/null\n@@ -1,1 +0,0 @@\n"
                "-        self.assertEqual(1, f())\n")
        self.assertEqual(["tests/test_gone.py:1 removes 1 assertion(s) without removing the code they cover"], cmd_land.weakened(cmd_land._changed_lines(diff)))


class PromoteBase(Base):
    """The promote fixture: a staging branch with two stories ahead of main, and fake CI, validation and labels. Holds no tests."""

    def setUp(self):
        super().setUp()
        p = mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(self.root / "home")}); p.start(); self.addCleanup(p.stop)
        git(self.main, "push", "-q", "origin", "main:staging")
        git(self.main, "checkout", "-q", "-b", "stg", "origin/staging")
        for n in ("5", "6"):
            (self.main / f"s{n}.txt").write_text(n)
            git(self.main, "add", "."); git(self.main, "commit", "-q", "-m", f"Story {n} (#{n})")
        git(self.main, "push", "-q", "origin", "stg:staging")
        self.results, self.labels, self.runs, self.refused = [True], [], [], set()
        self.unread, self.goal = 0, None  # the audit ledger's unread count and the epic's size goal (#2089)

        def validate(wt, started=None):
            if started:
                started()
            self.runs.append(git(wt, "rev-parse", "HEAD").stdout.strip())  # the commit each validation run checks
            return self.results.pop(0), "gate 'tests' failed"

        self.ci = [{"name": "ci", "status": "completed", "conclusion": "success"}]

        def run(argv, *a, **kw):
            if argv[:2] == ["gh", "api"] and "check-runs" in argv[2]:
                return mock.Mock(returncode=0, stdout="\n".join(json.dumps(c) for c in self.ci), stderr="")
            if argv[:2] == ["gh", "api"]:
                self.labels.append(argv[2])
                return mock.Mock(returncode=int(argv[2] in self.refused), stdout="", stderr="")
            return REAL_RUN(argv, *a, **kw)

        for p in (mock.patch.object(cmd_land.local_config, "setting", return_value="staging"),
                  mock.patch.object(cmd_land.agent_loop, "is_engine_repo", return_value=True),
                  mock.patch.object(cmd_land.agent_loop, "validate", side_effect=validate),
                  mock.patch.object(cmd_land.run_lock, "active", return_value={}),
                  mock.patch.object(cmd_land, "_story_slug", return_value="o/r"),
                  mock.patch.object(cmd_land, "_unread", side_effect=lambda wt: self.unread),
                  mock.patch.object(cmd_land, "_size_goal", side_effect=lambda slug: self.goal),
                  mock.patch.object(cmd_land, "_rehearse_upgrade", side_effect=lambda *a: self.rehearsal(*a)),
                  mock.patch.object(cmd_land.subprocess, "run", side_effect=run)):
            p.start(); self.addCleanup(p.stop)

    def rehearsal(self, repo, wt, head):  # the rehearsal has its own tests (test_promote_upgrade.py), so a promote test passes it
        return True, ""

    def promote(self, seconds=10):
        ticks = iter([0, seconds])
        with mock.patch.object(cmd_land.time, "monotonic", side_effect=lambda: next(ticks)):
            return quiet(cmd_land.promote, self.main)

    def sha(self, ref):
        return git(self.main, "rev-parse", ref).stdout.strip()

    def queue(self):
        return Path(os.environ["OLIVERCODE_HOME"]) / cmd_land.gh_budget.QUEUE


class TestPromote(PromoteBase):
    """`olivercode promote` fast-forwards main to staging after CI and one validation, and labels the stories (#1305)."""

    def test_promote_fast_forwards_and_labels(self):
        stg = self.sha("origin/staging")
        code, out = self.promote(seconds=300)  # the limit itself passes
        git(self.main, "fetch", "-q", "origin")
        self.assertEqual(0, code, out)
        self.assertEqual((stg, stg), (self.sha("origin/main"), self.sha("origin/staging")))
        self.assertEqual(1, len(git(self.main, "rev-list", "--parents", "-n1", "origin/main").stdout.split()) - 1)  # no merge commit
        self.assertEqual(["Story 5 (#5)", "Story 6 (#6)"], git(self.main, "log", "--reverse", "--format=%s", "-2", "origin/main").stdout.splitlines())
        self.assertEqual(["repos/o/r/issues/5/labels", "repos/o/r/issues/6/labels"], self.labels)
        self.assertEqual([stg], self.runs)  # one validation, and none of main
        self.assertEqual(2, len(json.loads((Path(os.environ["OLIVERCODE_HOME"]) / "gh-writes.json").read_text())))  # the CI read records nothing (#1693)
        self.assertIn("2 stories carry on-main.", out)
        self.assertFalse(self.queue().exists())

    def test_refused_labels_are_queued_and_promote_succeeds(self):
        (self.main / "s7.txt").write_text("7")
        git(self.main, "add", "."); git(self.main, "commit", "-q", "-m", "Story 7 (#7)")
        git(self.main, "push", "-q", "origin", "stg:staging")
        self.refused = {"repos/o/r/issues/5/labels", "repos/o/r/issues/7/labels"}
        code, out = self.promote()
        self.assertEqual(0, code, out)
        rows = [json.loads(line) for line in self.queue().read_text().splitlines()]
        self.assertEqual([(["gh", "api", f"repos/o/r/issues/{n}/labels", "-f", "labels[]=on-main"], str(self.main)) for n in (5, 7)],
                         [(r["argv"], r["cwd"]) for r in rows])
        told = [line for line in out.splitlines() if "on-main" in line]
        self.assertEqual(1, len(told), out)
        self.assertIn("2 refused", told[0])
        self.assertIn("olivercode gh-limit replay", told[0])

    def test_a_queue_that_cannot_be_saved_names_the_stories_and_fails(self):
        self.refused = {"repos/o/r/issues/5/labels", "repos/o/r/issues/6/labels"}
        self.queue().mkdir(parents=True)  # a folder where the queue file belongs refuses the write
        code, out = self.promote()
        self.assertEqual(1, code, out)
        self.assertIn("These stories lack on-main", out)
        self.assertIn("#5, #6", out)

    def test_second_promote_has_nothing_to_do(self):
        self.assertEqual(0, self.promote()[0])
        self.assertEqual(0, self.promote()[0])
        self.assertEqual(2, len(self.labels))

    def test_a_promote_whose_day_tag_is_taken_pushes_a_distinct_tag_and_says_so(self):  # #1853
        old = self.sha("origin/main")
        day = f"archive/main-{time.strftime('%Y-%m-%d')}"
        git(self.main, "push", "-q", "origin", f"{self.sha('origin/staging')}:refs/tags/{day}")
        code, out = self.promote()
        self.assertEqual(0, code, out)
        self.assertIn(f"{day}-{old[:8]}", out)
        self.assertIn("could not be pushed", out)
        self.assertEqual(old, git(self.root / "origin.git", "rev-parse", f"{day}-{old[:8]}^{{commit}}").stdout.strip())

    def test_main_ahead_of_staging_pushes_nothing(self):
        git(self.main, "checkout", "-q", "-B", "m", "origin/main")
        (self.main / "m.txt").write_text("m")
        git(self.main, "add", "."); git(self.main, "commit", "-q", "-m", "Main only (#9)")
        git(self.main, "push", "-q", "origin", "m:main")
        main = self.sha("origin/main")
        code, out = self.promote()
        self.assertEqual(1, code)
        self.assertIn("Merge main into staging first", out)
        git(self.main, "fetch", "-q", "origin")
        self.assertEqual((main, [], []), (self.sha("origin/main"), self.runs, self.labels))

    def test_pending_ci_names_the_check_and_pushes_nothing(self):
        self.ci = [{"name": "unit", "status": "in_progress", "conclusion": None}]
        main = self.sha("origin/main")
        code, out = self.promote()
        self.assertEqual(1, code)
        self.assertIn("unit is in_progress", out)
        self.assertEqual((main, [], []), (self.sha("origin/main"), self.runs, self.labels))

    def test_failed_validation_changes_nothing(self):
        main, staging = self.sha("origin/main"), self.sha("origin/staging")
        self.results = [False]
        code, out = self.promote()
        git(self.main, "fetch", "-q", "origin")
        self.assertEqual(1, code)
        self.assertIn("gate 'tests' failed", out)
        self.assertEqual((main, staging, []), (self.sha("origin/main"), self.sha("origin/staging"), self.labels))

    def test_a_validation_over_the_limit_promotes_nothing_and_prints_the_time_and_limit(self):
        main, stg = self.sha("origin/main"), self.sha("origin/staging")
        code, out = self.promote(seconds=300.5)
        self.assertEqual(1, code)
        self.assertIn("took 301 seconds, over the 300-second limit", out)
        self.assertEqual(([stg], main, []), (self.runs, self.sha("origin/main"), self.labels))

    def test_promote_reports_audit_coverage_and_size_against_the_goal(self):  # #2089
        main = self.sha("origin/main")
        for unread, goal, code, said in ((3, None, 1, "3 files changed since the audit read them"), (0, 0, 1, "lines, over the epic's goal of 0"),
                                         (0, 10**6, 0, "within the epic's goal of 1000000")):  # the last row moves main, so it runs last
            with self.subTest(unread=unread, goal=goal):
                self.unread, self.goal, self.results = unread, goal, [True]
                got, out = self.promote()
                self.assertEqual(code, got, out)
                self.assertIn(said, out)
                if code:
                    self.assertEqual(main, self.sha("origin/main"))
                    self.assertIn("audit_ledger.py --pending" if unread else "lines", out)

    def test_a_wait_for_a_turn_is_not_timed(self):
        now = [0]

        def validate(wt, started=None):
            now[0] += 500  # the wait for a turn
            started()
            now[0] += 10
            return True, ""

        with mock.patch.object(cmd_land.agent_loop, "validate", side_effect=validate), mock.patch.object(cmd_land.time, "monotonic", lambda: now[0]):
            code, out = quiet(cmd_land.promote, self.main)
        self.assertEqual(0, code, out)

    def test_a_running_drain_refuses(self):
        with mock.patch.object(cmd_land.run_lock, "active", return_value={"pid": 1}):
            code, out = quiet(cmd_land.promote, self.main)
        self.assertEqual(1, code)
        self.assertIn("drain is running", out)
        self.assertEqual([], self.runs)


if __name__ == "__main__":
    unittest.main()
