"""`olivercode land` pushes a worktree to main and keeps the main checkout level with it (#608)."""

import contextlib
import fcntl
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from _support import REPO_ROOT, access, git, git_env, load_script, quiet, recorded_writes, scratch_repo, temp_dir

load_script("scripts/olivercode", "olivercode_launcher")
from lib import agent_loop, cmd_land, drain_io, intake, model, owner_queue  # noqa: E402
from lib import land_gate, land_steps, placement, repo_gates, run_scope, standard  # noqa: E402
from lib import usage_sessions, validated  # noqa: E402

REAL_STORY_BODY, REAL_STORY_COMMENT, REAL_STORY_SLUG = land_steps.story_body, cmd_land._story_comment, land_steps.story_slug  # the Base class patches these, so keep the real ones (#1073)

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


class Plain(unittest.TestCase):
    """The landing's patches and paths, with no repository, for decision tests."""
    def setUp(self):
        self.root = temp_dir(self, resolve=True)
        p = mock.patch.object(run_scope, "BASE", str(self.root)); p.start(); self.addCleanup(p.stop)  # keeps a validation's run folder under this test's own root
        p = mock.patch.dict(os.environ, git_env(OLIVERCODE_HOME=str(self.root / "home")), clear=True); p.start(); self.addCleanup(p.stop)
        p = mock.patch.object(model, "sealed", side_effect=lambda command, cwd, env=None: (list(command), dict(env) if env is not None else dict(os.environ))); p.start(); self.addCleanup(p.stop)  # these landing tests are not about sandboxing (#3684)
        self.main, self.wt = self.root / "main", self.root / "wt"
        self.body = ""  # the story's body, read over REST: no Files area, so the scope check stays out of these landing tests (#1073)
        p = mock.patch.object(land_steps, "story_body", side_effect=lambda wt, story: self.body); p.start(); self.addCleanup(p.stop)
        self.title = ""
        p = mock.patch.object(cmd_land, "story_title", side_effect=lambda wt, story: self.title); p.start(); self.addCleanup(p.stop)
        p = mock.patch.object(cmd_land, "_story_comment"); self.comment = p.start(); self.addCleanup(p.stop)


class Base(Plain):
    def setUp(self):
        super().setUp()
        for name in ("origin.git", "main", "wt"):  # no test reads seed
            shutil.copytree(self._template / name, self.root / name, symlinks=True)
        git(self.main, "remote", "set-url", "origin", str(self.root / "origin.git"))
        git(self.main, "worktree", "repair", str(self.wt))

    def land(self):
        return quiet(cmd_land.command_land, [str(self.wt), "9"])

    def landed(self):
        """Land, assert the landing pushed, and return its output."""
        code, out = self.land()
        self.assertEqual(0, code, out)
        self.assertIn("RESULT pushed", out)
        return out

    def blocked(self):
        """Land, assert the landing was refused, and return its output."""
        code, out = self.land()
        self.assertEqual(1, code, out)
        return out

    def put(self, path, text):
        (self.wt / path).parent.mkdir(parents=True, exist_ok=True)
        (self.wt / path).write_text(text)

    def push(self):
        git(self.wt, "add", "."); git(self.wt, "commit", "-q", "-m", "Add the lane (#9)"); git(self.wt, "push", "-q", "origin", "HEAD:main")

    def move_main(self, name="m.txt", text="m"):
        (self.main / name).parent.mkdir(exist_ok=True)
        (self.main / name).write_text(text)
        git(self.main, "add", "."); git(self.main, "commit", "-q", "-m", "Main moves (#1)"); git(self.main, "push", "-q", "origin", "HEAD:main")


class TestLandResumes(Base):
    """A land resumes after an interruption, keeps retrying while main moves, and runs once per story and repo (#784)."""

    def test_a_land_retries_past_four_attempts_and_names_the_reason_when_the_budget_ends(self):
        # Each push ends one second after the last, and the clock reads at every push.
        clock, readings, budget = [0], [], cmd_land.TRIES + 1
        real = cmd_land._run
        def moving(wt, log, *cmd, env=None):
            if cmd[:2] == ("git", "push"):
                clock[0] += 1
                readings.append(clock[0])
                self.move_main(f"m{len(readings)}.txt")
                return False
            return real(wt, log, *cmd, env=env)
        with mock.patch.object(cmd_land, "_run", moving), mock.patch.object(cmd_land, "PAUSE", 0), mock.patch.object(cmd_land, "BUDGET", budget), \
                mock.patch.object(cmd_land.time, "monotonic", lambda: clock[0]):
            code, out = self.land()
        self.assertEqual(1, code)
        self.assertGreater(len(readings), cmd_land.TRIES)
        self.assertEqual((budget - 1, budget), tuple(readings[-2:]), "the last push is the first at or past the deadline")
        self.assertIn("RESULT main-kept-moving", out)

    def test_a_push_that_fails_while_main_stands_still_reports_the_push_error_at_once(self):
        calls = []
        real = cmd_land._run
        def refuse(wt, log, *cmd, env=None):
            if cmd[:2] == ("git", "push"):
                calls.append(cmd)
                log.write("remote: Permission to push denied\n")
                return False
            return real(wt, log, *cmd, env=env)
        git(self.wt, "commit", "-q", "--allow-empty", "-m", "Second (#9)")
        head = git(self.wt, "rev-parse", "HEAD").stdout
        with mock.patch.object(cmd_land, "_run", refuse), mock.patch.object(cmd_land, "PAUSE", 0):
            out = self.blocked()
        self.assertEqual(head, git(self.wt, "rev-parse", "HEAD").stdout)
        self.assertEqual(1, len(calls))
        self.assertIn("RESULT push-failed", out)
        self.assertIn("Permission to push denied", (self.root / "home" / "land" / "land-main-9.log").read_text())


class TestLandSquash(Base):
    """A story with several commits lands as one commit named by the story title and number (#898)."""

    def conflicting_commits(self, moved=True, name="Change a (#9)"):
        """The story's first commit, named `name`, rewrites a.txt, and main does too when `moved`."""
        (self.wt / "a.txt").write_text("story")
        git(self.wt, "add", "."); git(self.wt, "commit", "-q", "-m", name)
        if moved:
            self.move_main("a.txt", "main")
            git(self.wt, "fetch", "-q", "origin")

    def test_a_conflict_resolved_by_a_merge_commit_lands_as_one_commit(self):
        git(self.wt, "reset", "-q", "--hard", "origin/main")  # only the merge carries the number
        self.conflicting_commits(name="Change a")
        self.assertNotEqual(0, subprocess.run(["git", "-C", str(self.wt), "merge", "-q", "origin/main"], capture_output=True).returncode)
        (self.wt / "a.txt").write_text("resolved")
        git(self.wt, "add", "a.txt"); git(self.wt, "commit", "-q", "-m", "Merge main (#9)")
        tree = git(self.wt, "rev-parse", "HEAD^{tree}").stdout
        self.landed()
        self.assertEqual(["Change a (#9)", "Main moves (#1)", "one"], git(self.main, "log", "--format=%s", "origin/main").stdout.splitlines())
        self.assertEqual(tree, git(self.main, "rev-parse", "origin/main^{tree}").stdout)
        self.assertEqual("resolved", git(self.main, "show", "origin/main:a.txt").stdout)

    def test_a_branch_that_conflicts_with_main_pushes_nothing_and_keeps_its_commits(self):
        for during in (False, True):  # main moved before the land, or during its validation
            with self.subTest(during=during):
                self.setUp()
                self.conflicting_commits(moved=not during)
                head, real = git(self.wt, "rev-parse", "HEAD").stdout, cmd_land._validates

                def moving(wt, log, **kw):
                    passed = real(wt, log, **kw)
                    if during:
                        self.move_main("a.txt", "main")
                    return passed
                with mock.patch.object(cmd_land, "_validates", moving):
                    out = self.blocked()
                self.assertIn("RESULT rebase-conflict", out)
                self.assertEqual(git(self.main, "rev-parse", "HEAD").stdout, git(self.root / "origin.git", "rev-parse", "main").stdout)
                self.assertEqual(head, git(self.wt, "rev-parse", "HEAD").stdout)
                self.assertEqual("story/9", git(self.wt, "branch", "--show-current").stdout.strip())
                self.assertEqual("", git(self.wt, "status", "--porcelain").stdout)

    def test_two_edits_to_one_map_row_both_land_and_two_to_one_sentence_are_refused(self):
        row = "| Goals | Adds a goal. Shows a date. Saves a sum. Closes it. |\n"
        for theirs, lands in ((row.replace("Closes it", "Closes it for good"), True), (row.replace("Adds a goal", "Adds a wish"), False)):
            with self.subTest(lands=lands):
                self.setUp()
                self.move_main("docs/SYSTEM-MAP.md", row)
                git(self.wt, "reset", "-q", "--hard", "main")
                (self.wt / "docs" / "SYSTEM-MAP.md").write_text(theirs)
                git(self.wt, "commit", "-qam", "one")
                self.move_main("docs/SYSTEM-MAP.md", row.replace("Adds a goal", "Adds a named goal"))
                if not lands:
                    self.assertIn("RESULT rebase-conflict", self.blocked())
                    continue
                self.landed()
                self.assertEqual(theirs.replace("Adds a goal", "Adds a named goal"), git(self.main, "show", "origin/main:docs/SYSTEM-MAP.md").stdout)

    def test_several_commits_land_as_one_with_the_title_and_number(self):  # another story's commit, left in the range by a history rewrite, names nothing
        for messages, landed in (
                (("Add c\n\nWhy it is so.",), "Add c (#9)\n\nWhy it is so."),
                (("Add d (#90)",), "Add d (#9)"),
                (("Story #9: add e\n\nWhy.",), "Story #9: add e (#9)\n\nWhy."),
                (("Add f (#9)\n\nWhy.",), "Add f (#9)\n\nWhy."),
                (("Add a (#9)", "Add b\n\nWhy b.", "Add c"), "Add a (#9)\n\nAdd b\nWhy b.\n\nAdd c"),
                (("Add a (#9)", f"{land_steps.PARTIAL}\n\nSaved note.", "Merge side"), "Add a (#9)\n\nSide work")):
            with self.subTest(messages):
                git(self.wt, "reset", "-q", "--hard", "origin/main")
                for message in messages:
                    if message == "Merge side":
                        git(self.wt, "checkout", "-q", "-B", "side", "origin/main")
                        git(self.wt, "commit", "-q", "--allow-empty", "-m", "Side work")
                        git(self.wt, "checkout", "-q", "story/9")
                        git(self.wt, "merge", "-q", "--no-ff", "-m", message, "side")
                    else:
                        git(self.wt, "commit", "-q", "--allow-empty", "-m", message)
                self.assertTrue(land_steps.squash(self.wt, "9", io.StringIO()))
                self.assertEqual(landed, git(self.wt, "log", "-1", "--format=%B").stdout.strip())
        self.setUp()
        git(self.wt, "commit", "-q", "--amend", "-m", "Other story (#907)")
        (self.wt / "c.txt").write_text("c")
        git(self.wt, "add", ".")
        git(self.wt, "commit", "-q", "-m", "fix up c")
        (self.wt / "d.txt").write_text("d")
        git(self.wt, "add", "."); git(self.wt, "commit", "-q", "-m", "Add d (#9)")
        self.landed()
        self.assertEqual(["Add d (#9)", "one"],
                          git(self.main, "log", "--format=%s", "origin/main").stdout.splitlines())
        for name in ("b", "c", "d"):
            self.assertEqual(name, git(self.main, "show", f"origin/main:{name}.txt").stdout)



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
            result = quiet(land_steps.stack, items)
        return result, ran, record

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

    def test_two_stories_validate_once_and_record_the_tree_the_storys_own_land_pushes(self):
        self.put("docs/LIMITS.json", json.dumps({"limit": 100}))
        self.push()
        self.body = "Adds: about 5 lines"
        self.put("d.txt", "d\n")
        git(self.wt, "add", "."); git(self.wt, "commit", "-q", "-m", "Add d (#9)")
        other = self.second()
        trees = (self.wt, other)
        heads = [git(w, "rev-parse", "HEAD").stdout.strip() for w in trees]
        (ok, _), ran, record = self.stacked([(self.wt, "9"), (other, "1")])
        self.assertTrue(ok)
        ran.assert_called_once()
        self.assertEqual(1, record.call_count)
        # the stories' worktrees are untouched and the scratch one is gone
        self.assertEqual(heads, [git(w, "rev-parse", "HEAD").stdout.strip() for w in trees])
        self.assertNotIn("land-stack", git(self.main, "worktree", "list").stdout)
        self.landed()
        self.assertEqual(record.call_args_list[0].args[1],
                         git(self.main, "rev-parse", "origin/main^{tree}").stdout.strip())
        pushed = git(self.main, "show", "origin/main:docs/LIMITS.json").stdout
        self.assertEqual(100, json.loads(pushed)["limit"])

class TestLand(Base):
    def test_a_second_land_for_a_story_in_flight_refuses_and_names_the_log(self):
        lock = cmd_land.saved_state.path(f"land/land-{cmd_land._repo_name(self.wt)}-9.lock")
        lock.parent.mkdir(parents=True, exist_ok=True)
        with open(lock, "a+") as held:
            fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
            held.write("4242"); held.flush()
            code, out = self.land()
        self.assertEqual(1, code)
        self.assertIn("A land for story #9 is already running (pid 4242)", out)
        self.assertIn("land-main-9.log", out)

    def _repo_with_gitignore(self, name, text=None):
        repo = scratch_repo(self.root / name, branch="main")
        (repo / ".gitignore").write_text(text if text is not None else (Path(__file__).resolve().parent.parent / ".gitignore").read_text())
        git(repo, "add", ".gitignore"); git(repo, "commit", "-q", "-m", "ignore")
        return repo

    def test_a_linked_venv_or_node_modules_is_ignored_by_git_under_each_gitignore(self):
        # None reads the repo's own .gitignore; True is a worktree that already has the folder, so nothing is linked.
        rows = ((".venv", None, False), (".venv", ".venv/\n", False), ("node_modules", "node_modules/\n", False),
                ("node_modules", "node_modules\n", False), ("node_modules", "\n", False), ("node_modules", "node_modules\n", True))
        for i, (folder, pattern, already) in enumerate(rows):
            with self.subTest(folder=folder, pattern=pattern, already=already):
                main, wt = self.root / f"lmain{i}", self._repo_with_gitignore(f"lwt{i}", pattern)
                (main / folder).mkdir(parents=True)
                if already:
                    (wt / folder).mkdir(parents=True)
                self.assertEqual(not already, land_steps.link_venv(main, wt))
                self.assertEqual(not already, (wt / folder).is_symlink())
                if not already:
                    self.assertNotIn(folder, git(wt, "status", "--porcelain").stdout)
                    git(wt, "add", "-A")
                    self.assertNotIn(folder, git(wt, "diff", "--cached", "--name-only").stdout)
        # a package folder one level down gets its node_modules linked and ignored
        main, wt = self.root / "pmain", self._repo_with_gitignore("pwt", "node_modules\n")
        (main / "sdr" / "node_modules").mkdir(parents=True)
        (wt / "sdr").mkdir(); (wt / "sdr" / "package.json").write_text("{}")
        (wt / "other").mkdir(); (main / "other" / "node_modules").mkdir(parents=True)  # no package.json there, so it stays unlinked
        (main / "own" / "node_modules").mkdir(parents=True)  # a folder the worktree already has its own node_modules in is left alone
        (wt / "own" / "node_modules").mkdir(parents=True); (wt / "own" / "package.json").write_text("{}")
        self.assertTrue(land_steps.link_venv(main, wt))
        self.assertTrue((wt / "sdr" / "node_modules").is_symlink())
        self.assertFalse((wt / "own" / "node_modules").is_symlink())
        self.assertFalse((wt / "other" / "node_modules").exists())
        self.assertNotIn("node_modules", git(wt, "status", "--porcelain").stdout)

    def test_a_landing_whose_checks_pass_reports_no_deploy_failure(self):
        with mock.patch.object(land_steps, "story_slug", return_value="o/r"), mock.patch.object(cmd_land, "_check_runs", return_value=[{"name": "Pages", "conclusion": "success"}]):
            out = self.landed()
        self.assertNotIn("Deploy check", out)

    def test_a_landing_that_cannot_find_the_main_checkout_skips_its_fast_forward(self):
        with mock.patch.object(land_steps, "main_checkout", return_value=None), mock.patch.object(cmd_land.maintain, "fast_forward") as ff, \
                mock.patch.object(land_steps, "story_slug", return_value="o/r"), mock.patch.object(cmd_land, "_check_runs", return_value=[{"name": "Pages", "conclusion": "failure"}]):
            code, out = self.land()
        self.assertEqual(1, code, out)  # the failed deploy check is named and the story stays open
        self.assertIn("Deploy check failed: o/r", out)
        self.assertIn("check Pages", out)
        self.assertIn("fast-forward is skipped", out)
        ff.assert_not_called()

    def test_a_repo_without_a_venv_links_nothing_and_raises_nothing(self):
        self.assertFalse(land_steps.link_venv(self.main, self.wt))
        self.assertFalse((self.wt / ".venv").exists())

    def test_a_landing_pushes_fast_forwards_a_clean_main_checkout_and_removes_the_worktree(self):
        """Also: a lock file no process holds does not block it, a branch never pushed to origin
        is no error, and the push is let past the default-branch gate."""
        logs = self.root / "home" / "land"
        logs.mkdir(parents=True)
        (logs / "land-main-9.lock").write_text("999999999")
        real, pushes = cmd_land._run, []

        def spy(wt, log, *cmd, env=None):
            if cmd[:2] == ("git", "push"):
                pushes.append((env or {}).get("ALLOW_BRANCH_PUSH"))
            return real(wt, log, *cmd, env=env)

        with mock.patch.object(cmd_land, "_run", spy):
            out = self.landed()
        self.assertEqual(["1"], pushes[:1])
        self.assertIn("fast-forwarded", out)
        self.assertEqual(git(self.main, "rev-parse", "origin/main").stdout,
                         git(self.main, "rev-parse", "HEAD").stdout)
        self.assertTrue((self.main / "b.txt").exists())
        self.assertFalse(self.wt.exists())
        self.assertNotIn("remote branch", out)
        self.assertIn("RESULT pushed", (logs / "land-main-9.log").read_text().splitlines()[-1])

    def test_an_edited_main_checkout_is_left_alone_and_its_lag_is_printed(self):
        (self.main / "a.txt").write_text("local edit")
        out = self.landed()
        self.assertIn("left alone: 1 commit(s) behind origin/main and edited", out)
        self.assertEqual("local edit", (self.main / "a.txt").read_text())

    def test_work_that_fails_validation_keeps_its_worktree_pushes_no_branch_and_is_never_dirtied_by_its_litter(self):  # #2931
        (self.wt / "scripts" / "validate.sh").write_text("mkdir -p debris-leftover && touch debris-leftover/f 'stray file.txt'\nexit 1\n")
        git(self.wt, "commit", "-qam", "a validation that litters and fails")
        head = git(self.wt, "rev-parse", "HEAD").stdout
        for _ in range(2):  # a stale dirty-worktree refusal would replace validate-failed on the second land
            out = self.blocked()
            self.assertIn("RESULT validate-failed", out)
            self.assertIn("No branch was pushed", out)
            self.assertTrue(self.wt.exists())
            self.assertEqual(head, git(self.wt, "rev-parse", "HEAD").stdout, "the branch keeps its own commits (#1901)")
            self.assertEqual(git(self.main, "rev-parse", "origin/main").stdout, git(self.main, "rev-parse", "HEAD").stdout)
            self.assertNotIn("story/9", git(self.main, "ls-remote", "--heads", "origin").stdout)
            self.assertEqual("", git(self.wt, "status", "--porcelain").stdout)
            self.assertFalse((self.wt / "debris-leftover").exists() or (self.wt / "stray file.txt").exists())

        # a landing reruns a failure once, unless smoke passed and a fixed check failed
        gate = "echo \"=== validate: gate '%s' %s in 1s ===\"\n"
        for name, script, runs in (("fixed check failed", gate % ("smoke", "passed") + gate % ("layers", "failed (exit 1)") + "exit 1\n", 1),
                                   ("smoke stalled", gate % ("layers", "failed (exit 1)") + "echo \"=== validate: stalled gate 'smoke': no result ===\"\nexit 1\n", 2),
                                   ("smoke failed", gate % ("smoke", "failed (exit 1)") + "exit 1\n", 2),
                                   ("no gate line", "exit 1\n", 2)):
            with self.subTest(name):
                self.setUp()
                (self.wt / "scripts" / "validate.sh").write_text(script)
                git(self.wt, "commit", "-qam", "a failing validation")
                before = len(validation_rows())
                self.assertIn("RESULT validate-failed", self.blocked())
                self.assertEqual(runs, len(validation_rows()) - before)

        for went_quiet, runs in ((True, 1), (False, 2)):  # a time-out that went quiet would hang the same way again
            started = []

            @contextlib.contextmanager
            def popen(*_, **__):
                started.append(1)
                if went_quiet:
                    agent_loop.WENT_QUIET.add(str(self.wt))
                yield mock.Mock(stdout=["test_b hangs\n"], wait=lambda: 1, timed_out=True)

            with self.subTest(went_quiet=went_quiet), (self.root / "log").open("w+") as log, mock.patch.object(cmd_land.run_scope, "popen", popen), \
                    mock.patch.object(agent_loop, "log_validation") as logged:
                self.assertFalse(cmd_land._validates(self.wt, log))
            self.assertEqual(runs, len(started))
            self.assertRegex(logged.call_args.args[4], r"(?s)was stopped\..*test_b hangs$")  # the landing's failure holds the last lines

    def test_a_fresh_worktree_gets_the_main_checkouts_venv_before_validation(self):
        (self.main / ".venv").mkdir()
        (self.wt / "scripts" / "validate.sh").write_text('test -d .venv || exit 1\n')
        git(self.wt, "commit", "-qam", "validate needs the venv")
        self.landed()




    def test_gate_progress_prints_on_the_terminal_while_the_full_output_goes_to_the_log(self):
        (self.wt / "scripts" / "validate.sh").write_text("echo \"=== validate: gate 'smoke' started ===\"\necho noisy-detail\nexit 1\n")
        git(self.wt, "commit", "-qam", "talkative validation")
        code, out = self.land()
        rows = validation_rows()
        self.assertEqual([("story-9", 0, 1, "noisy-detail")] * 2, [(r["story"], r["waited"], r["exit"], r["failing_line"]) for r in rows])
        self.assertEqual(1, code)
        self.assertEqual(2, out.count("=== validate: gate 'smoke' started ==="))  # once per validation try
        self.assertNotIn("noisy-detail", out)
        log = (self.root / "home" / "land" / "land-main-9.log").read_text()
        self.assertIn("noisy-detail", log)
        self.assertIn("gate 'smoke' started", log)

    def test_a_created_file_whose_name_git_quotes_lands_with_its_creates_line(self):  # git escapes an accented name unless -z is given, so it never matched its Creates line
        self.body = "Files area: lib/café.py\nCreates: lib/café.py, b.txt"  # b.txt is the fixture's own new file
        self.put("lib/café.py", "x = 1\n")
        git(self.wt, "add", "."); git(self.wt, "commit", "-q", "-m", "Add the module (#9)")
        self.landed()

    def test_a_python_test_whose_module_name_ends_in_it_or_test_letters_lands_with_its_module(self):
        self.body = "Files area: lib/split.py\nCreates: lib/split.py, b.txt"
        self.put("lib/split.py", "x = 1\n"); self.put("tests/test_split.py", "x = 1\n")
        git(self.wt, "add", "."); git(self.wt, "commit", "-q", "-m", "Add the module (#9)")
        self.landed()


class TestLandChatTelemetry(Base):
    """A chat landing writes run-log rows from the session's transcripts (#1533)."""

    def setUp(self):
        super().setUp()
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

    def chat(self, story: str, began: int, end: int):
        with mock.patch.object(cmd_land.time, "time", return_value=end):
            cmd_land.log_chat_build(self.wt, story, "sess", "S", began)

    def counted(self, story: str) -> int:
        return sum(r["input"] for r in self.rows() if r["story"] == f"story-{story}" and "round" in r)

    def rows(self):
        """The build's own rows, without the one the landing's validation adds."""
        return [row for row in map(json.loads, agent_loop.run_log_lines()) if "check" not in row]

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

    def test_a_run_log_that_cannot_be_read_writes_no_token_row_and_still_logs_the_landing(self):
        with mock.patch.object(cmd_land, "kept_rows", side_effect=OSError("no")):
            _, said = quiet(cmd_land.log_chat_build, self.wt, "9", "sess", "S", time.time() - 60)
        self.assertEqual(["claimed", "landed"], [r.get("stage") for r in self.rows()])
        self.assertIn("No token row was written for story #9", said)

    def test_a_landing_with_no_session_writes_no_token_rows(self):
        self.assertEqual(0, self.land()[0])
        self.assertEqual([], self.rows())

    def test_a_repo_with_a_github_origin_names_it_on_every_row(self):
        git(self.main, "remote", "set-url", "origin", "git@github.com:acme/widgets.git")
        with mock.patch.object(cmd_land.time, "time", side_effect=lambda r=time.time: r() + 10):
            cmd_land.log_chat_build(self.wt, "9", "sess", "S", time.time() - 60)
        self.assertEqual(["acme/widgets"] * 4, [r.get("slug") for r in self.rows()])




    def test_each_message_counts_once_across_the_stories_of_one_session(self):
        t = 1_800_000_000

        def say(name, *messages):
            """Write the transcript NAME with one assistant line per (id, epoch second, input tokens)."""
            lines = [json.dumps({"type": "assistant", "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t + at)),
                                 "message": {"id": mid, "model": "m", "usage": {"input_tokens": n}}}) for mid, at, n in messages]
            (usage_sessions.transcript().parent / name).write_text("\n".join(lines) + "\n")

        # (lead lines, subagent lines, (story, began, landed) per landing, tokens counted per landing)
        rows = ((  # story 2 began first and story 1 landed first, and "split" has a line on each side of the first landing
                (("early", 5, 1), ("both", 20, 10), ("split", 29, 100), ("split", 31, 100), ("late", 40, 1000)),
                (("both", 20, 10), ("sub", 25, 10000), ("sub-late", 45, 100000)),
                (("1", 10, 30), ("2", 0, 50)), (10110, 101001)),
                (  # a later story counts from the earlier landing even when its branch is newer
                (("a", 5, 1), ("between", 35, 10), ("b", 45, 100)), (),
                (("1", 0, 30), ("2", 40, 50), ("3", 0, 60)), (1, 110, 0)))
        for lead, sub, landings, expected in rows:
            with self.subTest(expected=expected):
                self.setUp()
                say("sess.jsonl", *lead)
                say("sess/subagents/workflows/wf_1/agent-1.jsonl", *sub)
                for story, began, end in landings:
                    self.chat(story, t + began, t + end)
                self.assertEqual(expected, tuple(self.counted(story) for story, _, _ in landings))

    def test_two_landings_that_finish_together_count_no_message_twice(self):
        read, barrier = cmd_land.kept_rows, threading.Barrier(2, timeout=5)

        def slow():
            found = read()
            try:  # without the lock both landings have read the log before either writes; with it the second waits, and the barrier gives up
                barrier.wait()
            except threading.BrokenBarrierError:
                pass
            return found

        with mock.patch.object(cmd_land, "kept_rows", slow):
            both = [threading.Thread(target=cmd_land.log_chat_build, args=(self.wt, n, "sess", "S", time.time() - 60)) for n in ("1", "2")]
            with mock.patch.object(cmd_land.time, "time", side_effect=lambda r=time.time: r() + 10):
                for thread in both:
                    thread.start()
                for thread in both:
                    thread.join()
        self.assertEqual(17, self.counted("1") + self.counted("2"))
        self.assertEqual(2, sum(1 for r in self.rows() if "round" in r))

    def test_the_window_starts_at_the_first_reflog_entry_and_not_at_its_commits_date(self):
        with mock.patch.dict(os.environ, {"GIT_COMMITTER_DATE": "2020-01-01T00:00:00Z"}):
            git(self.wt, "commit", "-q", "--allow-empty", "-m", "an old base (#9)")
        old = self.root / "later"
        before = int(time.time())
        git(self.wt, "worktree", "add", "-q", "--detach", str(old), "HEAD")
        self.assertGreaterEqual(cmd_land._began(old), before)

    def test_a_headless_round_of_the_same_session_covers_no_span(self):  # #1660
        cmd_land.agent_loop.log_round("story-8", 1, "m", {"session_id": "sess"}, kind="build")
        self.chat("9", int(time.time()) - 60, int(time.time()) + 10)
        self.assertEqual(17, self.counted("9"))


class TestLandReusesAPass(Base):
    """A recorded pass is pushed without a second validation, also after a rebase that picked up
    only unrelated commits. One that reaches the story is validated again."""

    def test_a_recorded_pass_for_the_same_tree_is_pushed_without_a_second_validation(self):
        validated.record(self.wt)
        with mock.patch.object(cmd_land, "_validates", wraps=cmd_land._validates) as validates:
            self.landed()
        validates.assert_not_called()
        self.assertEqual([], validation_rows())
        log = (self.root / "home" / "land" / "land-main-9.log").read_text()
        self.assertIn("passed validation at", log, "the log names the record land used")

    def test_a_rebase_validates_again_only_when_it_picked_up_something_of_the_storys(self):
        lines = "1\n2\n3\n4\n5\n6\n7\n"
        # what staging changed, its new text, and the validations the landing then runs
        for name, text, runs in (("docs/LIMITS.json", '{"limit": 900}', 1),  # the story's lines.txt and this file are both page-like code, so the pass is not reused
                                 ("lines.txt", lines.replace("7", "seven"), 1),
                                 ("dep.py", "x = 1\n", 1),
                                 ("tests/test_new.py", "import b\n", 1),
                                 ("café.py", "x = 1\n", 1)):  # git quotes this name unless -z is given
            with self.subTest(name):
                self.setUp()
                self.body = "Adds: about 100 lines"
                (self.main / "docs").mkdir()
                (self.main / "tests").mkdir()
                (self.main / "docs/LIMITS.json").write_text('{"limit": 500}')
                self.move_main("lines.txt", lines)
                git(self.wt, "pull", "-q", "--rebase", "origin", "main")
                self.put("lines.txt", lines.replace("1", "one"))
                self.put("b.py", "y = 1\n")
                self.put("tests/test_b.py", "from lib import (b,\n                 dep, café)\n")
                git(self.wt, "add", ".")
                git(self.wt, "commit", "-q", "-m", "Add the module (#9)")
                validated.record(self.wt)
                self.move_main(name, text)
                before = len(validation_rows())
                self.landed()
                ran = validation_rows()[before:]
                self.assertEqual([(0, False)] * runs,
                                 [(r["exit"], "failing_line" in r) for r in ran])
                log = (self.root / "home" / "land" / "land-main-9.log").read_text()
                self.assertEqual(not runs, "Main moves (#1)" in log.partition("unrelated")[2])

class TestLandWaitsForATurn(Base):
    """#1714: a landing's validation takes the computer's turn, and after a wait it lands on what the base holds then."""

    def setUp(self):
        super().setUp()
        self.now = 0.0
        p = mock.patch.object(agent_loop, "turns", return_value=1); p.start(); self.addCleanup(p.stop)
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

    def test_the_wait_is_left_out_of_the_retry_budget(self):
        real, pushes = cmd_land._run, []

        def moving(wt, log, *cmd, env=None):
            if cmd[:2] == ("git", "push") and not pushes:
                pushes.append(cmd)
                self.move_main("n.md")
                return False
            return real(wt, log, *cmd, env=env)

        with self.waiting(), mock.patch.object(cmd_land, "_run", moving), mock.patch.object(cmd_land, "TRIES", 1), \
                mock.patch.object(cmd_land, "BUDGET", 50), mock.patch.object(cmd_land, "PAUSE", 0), \
                mock.patch.object(cmd_land.time, "monotonic", lambda: self.now):
            self.landed()
        self.assertEqual(1, len(pushes))  # one refused push, then the retry lands within the budget left after the wait
        self.assertEqual(1, len(validation_rows()))  # main gained only n.md, so the pass stands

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
            self.landed()
        self.assertEqual("m.txt\n", (self.root / "home" / "saw").read_text())  # one run, on a tree that holds main's new file

    def test_a_conflict_met_after_the_wait_ends_the_land_and_frees_the_turn(self):
        with self.waiting(lambda: self.move_main("b.txt")):
            out = self.blocked()
        self.assertIn("RESULT rebase-conflict", out)
        self.assertFalse((self.root / "home" / "saw").exists())
        with agent_loop.turn(self.fail):
            pass

class TestCleanup(Base):
    def setUp(self):
        super().setUp()
        git(self.wt, "push", "-q", "origin", "HEAD:refs/heads/story/9")  # a branch left on origin by an earlier push
        self.enterContext(mock.patch.object(placement, "_open_pr", return_value=False))

    def branches(self, repo, *args):
        return git(repo, "branch", *args, "--list", "story/9").stdout.strip()

    def test_an_origin_branch_with_a_commit_the_land_did_not_start_from_is_kept(self):
        other = self.root / "other"
        git(self.root, "clone", "-q", str(self.root / "origin.git"), str(other))
        git(other, "checkout", "-q", "story/9")
        (other / "theirs.txt").write_text("x")
        git(other, "add", ".")
        git(other, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "Work from elsewhere")
        git(other, "push", "-q", "origin", "story/9")
        out = self.landed()
        self.assertIn("KEEP   origin branch story/9", out)
        self.assertIn("story/9", git(self.main, "ls-remote", "--heads", "origin").stdout)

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
        out = self.blocked()
        self.assertIn("RESULT no-validate", out)
        self.assertIn("scripts/validate.sh", out)

    def test_a_landed_story_loses_its_worktree_and_both_branches(self):
        out = self.landed()
        self.assertFalse(self.wt.exists())
        self.assertEqual("", self.branches(self.main))
        git(self.main, "fetch", "-q", "--prune", "origin")
        self.assertEqual("", self.branches(self.main, "-r"))
        self.assertIn("REMOVE origin branch story/9", out)

class TestTouchedTests(unittest.TestCase):
    def test_a_diff_selects_the_tests_that_import_its_files(self):
        repo = scratch_repo(temp_dir(self) / "r", branch="main")
        for name, text in (("tests/test_a.py", "from lib import alpha\n"), ("tests/test_b.py", "import beta\n"), ("scripts/lib/alpha.py", "x = 1\n"), ("scripts/validate.sh", "")):
            (repo / name).parent.mkdir(parents=True, exist_ok=True)
            (repo / name).write_text(text)
        git(repo, "add", "."); git(repo, "commit", "-q", "-m", "one")
        (repo / "scripts/lib/alpha.py").write_text("x = 2\n")
        git(repo, "commit", "-qam", "two")
        def short(base):
            return land_steps.validate_tests(repo, land_steps.diff_paths(repo, base))
        self.assertEqual(["tests/test_a.py"], short("HEAD~1"))
        self.assertEqual([], short("HEAD"), "a diff that touches no test falls back to the full validation")
        self.assertFalse(land_steps.other_code(land_steps.diff_paths(repo, "HEAD~1")), "python alone keeps the short run")
        (repo / "scripts/lib/alpha.py").write_text("x = 3\n")
        (repo / "page.js").write_text("a\n")
        git(repo, "add", "."); git(repo, "commit", "-qm", "three")
        self.assertTrue(land_steps.other_code(land_steps.diff_paths(repo, "HEAD~1")), "a diff with page code runs the whole validation")
        (repo / "scripts/validate.sh").unlink()
        self.assertEqual([], short("HEAD~1"), "a repo with another validation command runs it in full")


class TestWorktreeAddOutsideARepo(unittest.TestCase):
    def test_worktree_add_outside_a_repo_refuses_and_builds_no_path(self):  # #2075
        from lib import cmd_repo
        outside = temp_dir(self)
        cwd = os.getcwd()
        os.chdir(outside)
        self.addCleanup(os.chdir, cwd)
        with mock.patch.object(land_steps, "add_worktree") as add:
            code, out = quiet(cmd_repo.command_worktree, ["add", "9"])
        self.assertEqual((1, "not in a git repo" in out), (code, True), out)
        add.assert_not_called()


class TestResumeWorktree(unittest.TestCase):
    """#877: a story whose first headless session stopped is restarted on the same branch."""

    def setUp(self):
        p = mock.patch.object(model, "sealed", side_effect=lambda command, cwd, env=None: (list(command), dict(env) if env is not None else dict(os.environ))); p.start(); self.addCleanup(p.stop)  # a resumed worktree's own git calls are not about sandboxing here (#3686)
        self.root = temp_dir(self, resolve=True) / "Repos"
        self.repo = scratch_repo(self.root / "app", branch="main")
        git(self.repo, "commit", "--allow-empty", "-q", "-m", "start")
        git(self.repo, "update-ref", "refs/remotes/origin/main", "HEAD")
        self.wt = self.root / "_worktrees" / "app-5"

    def partial(self):
        """The story's worktree with one commit of its own on its branch."""
        land_steps.add_worktree(self.repo, self.wt, "5")
        (self.wt / "done.txt").write_text("partial\n")
        git(self.wt, "add", "done.txt")
        git(self.wt, "commit", "-q", "-m", "Partial (#5)")

    def test_an_existing_branch_with_its_worktree_keeps_commits_and_uncommitted_work(self):
        fresh = self.root / "_worktrees" / "app-6"  # a fresh story gets a new branch and no resume note
        self.assertEqual(([], ""), land_steps.resume_worktree(self.repo, fresh, "6", "origin/main"))
        self.assertEqual("story/6", git(fresh, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip())
        self.partial()
        git(self.repo, "worktree", "remove", "--force", str(self.wt))  # a branch without its worktree is attached with its commits
        problems, note = land_steps.resume_worktree(self.repo, self.wt, "5", "origin/main")
        self.assertEqual([], problems)
        self.assertIn("git status", note)
        self.assertTrue((self.wt / "done.txt").exists())
        self.assertEqual(".githooks", git(self.wt, "config", "--get", "core.hooksPath").stdout.strip())
        (self.wt / "wip.txt").write_text("unsaved\n")
        git(self.repo, "commit", "--allow-empty", "-q", "-m", "main moves")
        git(self.repo, "update-ref", "refs/remotes/origin/main", "HEAD")
        problems, note = land_steps.resume_worktree(self.repo, self.wt, "5", "origin/main")
        self.assertEqual([], problems)
        self.assertIn("git status", note)
        self.assertIn("git log", note)
        self.assertIn("rebased onto origin/main", note)
        self.assertTrue((self.wt / "wip.txt").exists())
        self.assertIn("Partial (#5)", git(self.wt, "log", "--format=%s").stdout)
        self.assertIn("main moves", git(self.wt, "log", "--format=%s").stdout)

    def test_partial_work_saved_on_origin_is_where_a_rebuild_starts(self):
        self.partial()
        saved = git(self.wt, "rev-parse", "HEAD").stdout.strip()
        git(self.repo, "update-ref", "refs/remotes/origin/story/5", saved)
        git(self.repo, "worktree", "remove", "--force", str(self.wt))
        for reset in (["branch", "-D", "story/5"], ["branch", "-f", "story/5", "origin/main"]):
            git(self.repo, *reset)  # gone, then back at the base with nothing of its own
            with self.subTest(reset=reset[1]):
                problems, note = land_steps.resume_worktree(self.repo, self.wt, "5", "origin/main")
                head = git(self.wt, "rev-parse", "HEAD").stdout.strip()
                self.assertEqual(([], saved), (problems, head))
                self.assertIn("git status", note)
                git(self.repo, "worktree", "remove", "--force", str(self.wt))

    def test_local_work_past_the_base_is_kept_over_a_saved_branch(self):
        self.partial()
        git(self.repo, "update-ref", "refs/remotes/origin/story/5", "origin/main")
        mine = git(self.wt, "rev-parse", "HEAD").stdout
        land_steps.resume_worktree(self.repo, self.wt, "5", "origin/main")
        self.assertEqual(mine, git(self.wt, "rev-parse", "HEAD").stdout)

    def test_a_branch_that_conflicts_with_the_default_branch_is_left_alone_and_says_so(self):
        land_steps.add_worktree(self.repo, self.wt, "5")
        (self.wt / "f.txt").write_text("mine\n")
        git(self.wt, "add", "f.txt")
        git(self.wt, "commit", "-q", "-m", "Mine (#5)")
        (self.repo / "f.txt").write_text("theirs\n")
        git(self.repo, "add", "f.txt")
        git(self.repo, "commit", "-q", "-m", "Theirs")
        git(self.repo, "update-ref", "refs/remotes/origin/main", "HEAD")
        before = git(self.wt, "rev-parse", "HEAD").stdout
        problems, note = land_steps.resume_worktree(self.repo, self.wt, "5", "origin/main")
        self.assertEqual([], problems)
        self.assertIn("conflicts with origin/main", note)
        self.assertEqual(before, git(self.wt, "rev-parse", "HEAD").stdout)
        self.assertEqual("", git(self.wt, "status", "--porcelain").stdout.strip())

    def test_a_stash_that_does_not_reapply_moves_to_a_story_branch_the_land_log_names(self):
        land_steps.add_worktree(self.repo, self.wt, "5")
        (self.wt / "done.txt").write_text("unsaved\n")
        git(self.wt, "add", "done.txt")
        (self.repo / "done.txt").write_text("theirs\n")
        git(self.repo, "add", "done.txt")
        git(self.repo, "commit", "-q", "-m", "Theirs")
        git(self.repo, "update-ref", "refs/remotes/origin/main", "HEAD")
        _, note = land_steps.resume_worktree(self.repo, self.wt, "5", "origin/main")
        (kept,) = git(self.repo, "branch", "--list", "stash/story-5-*",
                      "--format=%(refname:short)").stdout.split()
        self.assertIn(kept, note)
        self.assertEqual("unsaved", git(self.repo, "show", f"{kept}:done.txt").stdout.strip())
        self.assertEqual("", git(self.repo, "stash", "list").stdout)
        log = io.StringIO()
        cmd_land.land(self.wt, "5", log, None)
        self.assertIn(kept, log.getvalue())




class TestWorktreeRunsTheReposHooks(unittest.TestCase):
    """A prepared worktree runs the hooks folder its repo names, and .githooks when it names none (#1576)."""

    def setUp(self):
        self.root = temp_dir(self, resolve=True)
        p = mock.patch.dict(os.environ, git_env(), clear=True); p.start(); self.addCleanup(p.stop)
        p = mock.patch.object(model, "sealed", side_effect=lambda command, cwd, env=None: (list(command), dict(env) if env is not None else dict(os.environ))); p.start(); self.addCleanup(p.stop)  # a prepared worktree's own git calls are not about sandboxing here (#3686)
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
        self.assertEqual([], land_steps.prepare_worktree(self.wt))
        done = REAL_RUN(["git", "-C", str(self.wt), "commit", "--allow-empty", "-m", "x (#1)"], capture_output=True, text=True)
        return git(self.wt, "config", "--get", "core.hooksPath").stdout.strip(), done.stderr.strip()

    def test_a_kept_worktree_follows_the_hooks_that_moved(self):
        self.hooks(".githooks")
        self.assertEqual(".githooks", self.prepared()[0])
        git(self.repo, "mv", ".githooks", "hooks"); git(self.repo, "commit", "-q", "--no-verify", "-m", "move")
        git(self.repo, "config", "core.hooksPath", "hooks")
        git(self.wt, "reset", "-q", "--hard", "main")
        self.assertFalse((self.wt / ".githooks").exists())
        self.assertEqual(("hooks", "ran .githooks"), self.prepared(add=False))

    def test_the_hooks_folder_a_repo_names_or_defaults_to_runs_on_a_commit(self):
        for name, folder, setting in (("the folder the repo names", "hooks", "hooks"), ("an absolute path inside the repo", "hooks", "ABS"),
                                      ("a repo that names none", ".githooks", None), ("a folder the branch does not hold", ".githooks", "elsewhere")):
            with self.subTest(name):
                self.setUp()
                self.hooks(folder)
                if setting:
                    git(self.repo, "config", "core.hooksPath", str(self.repo / "hooks") if setting == "ABS" else setting)
                self.assertEqual((folder, f"ran {folder}"), self.prepared())


class TestAfterLandingStep(Base):
    """A landed story that still has an after-landing step is put in front of the owner (#1566)."""

    BODY = "Intro.\r\n\r\n## After landing\r\n\r\nA lead converts the live data\r\nwith convert.py.\r\n\r\n## Notes\r\nNot part of it."

    def lines(self):
        return [i for i in owner_queue.open_items() if str(i.get("key", "")).startswith("after-landing:")]

    def assertNoneQueued(self):
        self.assertEqual([], owner_queue.items())

    def step(self, body):
        """Run the landing's after-landing step alone and return what it printed and logged."""
        log = io.StringIO()
        _, out = quiet(cmd_land.pending_step, self.wt, "9", body, log)
        return out + log.getvalue()

    def test_a_section_decides_whether_a_machine_step_is_queued_and_what_it_holds(self):  # a step of None means no line is queued
        self.body = self.BODY  # a refused landing adds no owner line
        (self.wt / "dirty.txt").write_text("d")
        self.assertEqual(1, self.land()[0])
        self.assertNoneQueued()
        ends = ("## Notes\nmore", "**Check before landing**\nmore", "**Notes:**\r\nmore", "Epic: #1", "Blocked by: none.", "**Priority:** P1.",
                "Existing coverage checked: none.", "Fit: more", "Files area: a.py", "Removes tests: a.py::t")
        rows = [(body, None) for body in (
                "**After landing**\n- Nothing to run on an install\n\nEpic: #1\nBlocked by: none.\n\nPriority: P1. Size: XS.",
                "## Machine step\r\n\r\nNothing.\r\n", "**Machine step:** nothing to do.", "**After landing**: Nothing",
                "Scenario: After landing, the page is level.\nThe machine step is automatic.")]
        rows += [(f"## After landing\r\n\r\nRun x.\r\n{end}", "Run x.") for end in ends]
        rows += [("**After landing, on each install**\nRun x.", "Run x."), ("### Machine step (each server)\nRun x.", "Run x."),
                 ("## After landing\nRun x.\n**Machine step:** run y.", "Run x. run y."),
                 ("## After landing\nNothing.\n## Machine step\nRun x.", "Run x."),
                 ("## After landing\nRun x.\n**Note:** run y.", "Run x. **Note:** run y.")]
        with open(os.devnull, "w") as log:
            for number, (body, step) in enumerate(rows):
                with self.subTest(body=body):
                    _, out = quiet(cmd_land.pending_step, self.wt, str(number), body, log)
                    if step is None:
                        self.assertNoneQueued()
                        self.assertEqual("", out)
                    else:
                        self.assertEqual(f"{land_steps.PENDING} for story #{number}: {step}", self.lines()[-1]["step"])
            owner_queue.add("drain", "Story #99 waits on you", extra={"key": "policy-stop:#99", "story": 99}, decision="release")
            for _ in range(2):  # an open line is not added twice and the stop line stays
                quiet(cmd_land.pending_step, self.wt, "99", self.BODY, log)
        self.assertEqual(1, sum("story #99:" in i["step"] for i in self.lines()))
        self.assertIn("policy-stop:#99", [i.get("key") for i in owner_queue.open_items()])

    def test_a_step_the_queue_refuses_as_a_secret_is_still_queued_without_its_text(self):
        out = self.step("### Machine step\nSet token=abc123 on the server.")
        [item] = self.lines()
        self.assertIn("#9", item["step"])
        self.assertNotIn("abc123", item["step"] + out)

    def test_a_queue_that_cannot_be_written_fails_nothing_and_says_the_step_is_pending(self):
        with mock.patch.object(owner_queue, "add", side_effect=OSError("disk full")):
            out = self.step(self.BODY)
        self.assertIn(land_steps.PENDING, out)
        self.assertIn("no owner line was written: disk full", out)

    def test_a_drain_landing_names_the_step_in_the_owner_queue_one_notification_and_one_log_line(self):
        self.body = self.BODY

        def run(args, *rest, **kwargs):
            if "land" in args[1:3] and str(args[1]).endswith("olivercode"):
                code, out = quiet(cmd_land.command_land, args[3:])
                return subprocess.CompletedProcess(args, code, out, "")
            return REAL_RUN(args, *rest, **kwargs)
        io = drain_io.Io(self.main, "o/r")
        with mock.patch.object(drain_io.subprocess, "run", run), mock.patch.object(drain_io, "notify") as notify:
            (landed, _), out = quiet(io.land, self.wt, 9)
        self.assertTrue(landed)
        [item] = self.lines()
        self.assertIn("#9", item["step"])
        self.assertIn("A lead converts the live data with convert.py.", item["step"])
        self.assertNotIn("Not part of it", item["step"])
        notify.assert_called_once()
        self.assertEqual("Landed: a story. A step after landing is still pending.", notify.call_args.args[0])
        self.assertEqual([item["step"]], [line for line in out.splitlines() if "convert.py" in line])

    def test_a_chat_landing_prints_that_the_step_is_pending_and_queues_the_same_line(self):
        self.body = "**Machine step:** run convert.py on the server."
        out = self.landed()
        [item] = self.lines()
        self.assertEqual("After-landing step pending for story #9: run convert.py on the server.", item["step"])
        self.assertIn(item["step"], out.splitlines())
        self.assertIn(item["step"], (self.root / "home" / "land" / "land-main-9.log").read_text().splitlines())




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
    """A test file that moves with its code, or is deleted outright with no Removes line, lands; only an added skip or a trailing true guard refuses (#1577, #2929)."""

    def lane(self, tests):
        """The lane's test file and module on main, where each move starts."""
        self.body = "Files area: lane/, extra/"
        self.put(MOVE_FROM, tests)
        self.put("lane/lane.py", "def lane():\n    return 1\n")
        self.push()

    def move(self, files):
        """The refusal of a commit that moves the lane's module to extra/, writes `files` and deletes the old test file."""
        (self.wt / "extra").mkdir(exist_ok=True)
        git(self.wt, "mv", "lane/lane.py", "extra/lane.py")
        git(self.wt, "rm", "-q", MOVE_FROM)
        for path, text in files.items():
            self.put(path, text)
        git(self.wt, "add", "."); git(self.wt, "commit", "-q", "-m", "Move the lane (#9)")
        return land_gate.weakening(self.wt, "origin/main")

    def test_a_skip_moves_with_its_deleted_file_and_an_extra_copy_is_refused(self):
        self.lane(_suite())
        self.assertEqual("", self.move({MOVE_TO: _suite()}))
        git(self.wt, "reset", "-q", "--hard", "HEAD~1")
        refused = self.move({MOVE_TO: _suite(gate=_gated("old") * 2)})
        self.assertRegex(refused, rf"{MOVE_TO}:\d+ {standard.SKIP_ADDED}")
        self.assertEqual(1, refused.count(standard.SKIP_ADDED))  # the deleted copy pays for one
        git(self.wt, "reset", "-q", "--hard", "HEAD~1")
        self.lane(MOVE_TESTS)  # a test file moved with its code lands, and so does one deleted outright with no declaration
        self.assertEqual("", self.move({MOVE_TO: MOVE_TESTS}))
        git(self.wt, "reset", "-q", "--hard", "HEAD~1")
        self.assertEqual("", self.move({}))



class CommitCheck(Base):
    def commits(self, before, after):
        """The refusal of a commit that writes the files of `after` over a base holding those of `before`."""
        def data(text):
            return b"data %d\n%s\n" % (len(text.encode()), text.encode())

        stream = b""
        for files, message, start in ((before, "base", b"from refs/remotes/origin/main\n"),
                                      (after, "change", b"")):
            stream += (b"commit refs/heads/story/9\ncommitter T <t@example.invalid> 0 +0000\n"
                       + data(f"{message} (#9)") + start)
            stream += b"".join(f"M 100644 inline {path}\n".encode() + data(text)
                               for path, text in files.items())
        # both commits in one git process, and only git's objects move: the check reads no work file
        subprocess.run(["git", "-C", str(self.wt), "fast-import", "--quiet", "--force"],
                       input=stream, env=git_env(), check=True, capture_output=True)
        return land_gate.weakening(self.wt, "HEAD~1")


class TestSyncedHook(CommitCheck):
    """A `.githooks/` file equal to a shipped template lands with its added guard lines; a hand-edited one and any other file stay refused."""

    def test_only_a_shipped_hook_may_add_or_true(self):
        synced = f"#!/bin/sh\nrm x {OR}\n"
        (self.wt / "templates").mkdir()
        (self.wt / "templates" / "pre-commit").write_text(synced)
        with mock.patch.object(repo_gates, "hook_templates", return_value=self.wt / "templates"):
            self.assertEqual("", self.commits({}, {".githooks/pre-commit": synced}))
            self.assertRegex(self.commits({}, {".githooks/pre-commit": synced + f"rm y {OR}\n"}), r"\.githooks/pre-commit:2 ")
            self.assertRegex(self.commits({}, {"validate.sh": synced}), r"validate\.sh:2 ")


def _gated(module, reason="'needs the tool'", indent="    "):
    return indent + "@" + "unittest.skip" + f"Unless({module}.have(), {reason})\n"


def _suite(imports="import old\n", gate=_gated("old"), second="", body="pass"):
    return (f"import unittest\n\n{imports}\n\nclass TestLane(unittest.TestCase):\n{gate}    def test_opens(self):\n        {body}\n\n"
            f"{second}    def test_closes(self):\n        pass\n")


NEW_SUITE = _suite("import new\n", _gated("new"))
SUITE = "tests/test_gate.py"
REPO = {SUITE: _suite(), "lib/old.py": "from new import have\n", "lib/new.py": "def have():\n    return True\n"}


class TestSkipFollowsAReExport(CommitCheck):
    """A skip decorator that only follows a removed re-export is not a new skip (#1625)."""

    def check(self, after=None, before=None):
        """The refusal of a commit that writes `after` over a base holding REPO, changed by `before`."""
        return self.commits({**REPO, **(before or {})}, {SUITE: NEW_SUITE, "lib/old.py": "", **(after or {})})

    def test_aliases_packages_and_a_kept_re_export_are_followed(self):
        aliased = {SUITE: _suite("import pkg.old as a\n", _gated("a")), "lib/pkg/old.py": "from pkg.new import have as have\n",
                   "lib/pkg/new/__init__.py": REPO["lib/new.py"]}
        self.assertEqual("", self.check({SUITE: _suite("import pkg.new as b\n", _gated("b"))}, aliased))
        self.assertEqual("", self.check({"lib/old.py": REPO["lib/old.py"]}))

    def test_a_skip_in_a_file_with_a_space_or_an_accent_in_its_name_is_refused_and_a_quoted_name_is_named(self):
        for name in ("tests/test gate.py", "tests/test_gâté.py"):
            self.assertIn(f"{name}:8 adds a skip", self.check({name: _suite("import new\n", _gated("new") * 2)}, {name: _suite()}), name)
        self.assertIn('tests/test\\"q.py', self.check({'tests/test"q.py': NEW_SUITE}))

    def test_a_skip_marker_in_a_java_ruby_dotnet_php_or_swift_test_is_refused(self):
        for name, marker in (("src/test/FooTest.java", "@Disabled"), ("spec/foo_spec.rb", 'skip "later"'), ("Tests/FooTests.cs", "[Fact(Skip = \"x\")]"),
                             ("tests/FooTest.php", "$this->markTestSkipped();"), ("Tests/FooTests.swift", 'throw XCTSkip("x")')):
            self.assertIn(f"{name}:1 adds a skip", self.commits({name: "x\n"}, {name: marker + "\n"}), name)
        for name, marker in (("tests/foo.rs", "#[ignore]"), ("tests/bar.rs", '    #[ignore = "slow"]')):
            self.assertIn(f"{name}:1 adds a skip", self.commits({name: "x\n"}, {name: marker + "\n"}), name)
        self.assertEqual("", self.commits({"tests/foo.rs": "x\n"}, {"tests/foo.rs": "// ignore this\nlet ignore = 1;\n"}))

    def test_a_skip_that_follows_a_removed_re_export_lands(self):
        self.assertEqual("", self.check())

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
        # The cases that differ in the test file alone share one commit, each in its own test file,
        # so each is refused by name.
        alone = {name: case for name, case in cases.items() if {*case[0], *case[1]} <= {SUITE}}
        paths = {name: f"tests/test_gate{n}.py" for n, name in enumerate(alone)}
        libs = {path: text for path, text in REPO.items() if path != SUITE}
        bases = {paths[name]: base.get(SUITE, REPO[SUITE]) for name, (_, base) in alone.items()}
        changes = {paths[name]: change.get(SUITE, NEW_SUITE) for name, (change, _) in alone.items()}
        refused = self.commits({**libs, **bases}, {"lib/old.py": "", **changes})
        for difference, (after, before) in cases.items():
            with self.subTest(difference):
                if difference in alone:
                    self.assertRegex(refused, rf"{paths[difference]}:\d+ adds a skip")
                else:
                    self.assertIn("adds a skip", self.check(after, before))

    def test_one_removed_line_pays_for_one_added_line(self):
        refused = self.check({SUITE: _suite("import new\n", _gated("new") * 2)})
        self.assertIn(f"{SUITE}:8 adds a skip", refused)
        self.assertEqual(1, refused.count("adds a skip"), refused)
        self.assertEqual("", self.check({SUITE: _suite("import new\n", _gated("new") * 2)},
                                        {SUITE: _suite(gate=_gated("old") * 2)}))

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


class TestStopGuards(CommitCheck):
    """A signal guard in a stop function of a shell validation script is no weakened test (#1665)."""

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
            "a comment after the closing brace that holds the operator": SHELL + f'stop() {{ kill -9 "$1" {OR}; }}  # make {OR}\n',
        }
        # one commit holds every form, and a refusal names the script it refuses
        files = {".githooks/pre-commit" if "suffix" in form else f"case{n}/validate.sh": text
                 for n, (form, text) in enumerate(cases.items())}
        self.assertEqual("", self.commits(dict.fromkeys(files, "exit 0\n"), files))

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
        cases["another swallowed result"] = GUARDS.removeprefix(SHELL) + f"make {OR}\n"
        for above in ("echo \\", "echo |", "echo |&", "echo &&", f"echo {'|' * 2}", "echo # then", "echo |\n\n# why"):
            cases[f"a function joined to {above!r}"] = f"{above}\n{FREEZE}"
        for line in ("kill() { :; }", "function pgrep { :; }", "  sleep () { :; }", "alias true=false", "alias -g a=b 'local'=c", "freeze() { :; }",
                     "function freeze { :; }", "alias freeze=:", "if x; then kill\\\n() { :; }; fi"):
            cases[f"a redefined name {line!r}"] = GUARDS.removeprefix(SHELL) + line + "\n"
        # one commit writes each case to its own validation script, and each must be refused
        paths = {name: f"case{n}/validate.sh" for n, name in enumerate(cases)}
        refused = self.commits(dict.fromkeys(paths.values(), "exit 0\n"), {paths[name]: SHELL + text for name, text in cases.items()})
        for name, path in paths.items():
            with self.subTest(name):
                self.assertRegex(refused, rf"{path}:\d+ adds ")

    def test_only_a_shell_validation_script_outside_test_and_workflow_folders_counts(self):
        for path, text in (("tests/validate.sh", GUARDS), (".github/workflows/validate.sh", GUARDS), ("scripts/validate.py", "\n" + FREEZE),
                           (SCRIPT, "#!/usr/bin/env python3\n" + FREEZE)):
            with self.subTest(path):
                self.assertIn(f"{path}:2 adds", self.commits({path: "exit 0\n"}, {path: text}))

    def test_each_way_of_weakening_a_test_is_refused_and_a_moved_or_shared_skip_lands(self):
        lost = SHELL + END + STOP  # stop_tree keeps its guard line, but freeze is gone, so it no longer qualifies
        stray = SHELL + f'stop() {{ frob "$1"; kill -KILL "$1" {QUIET}; }}\n'
        git(self.wt, "config", "diff.noprefix", "true")  # a git setting must not hide the skip
        cases = [("true in a test", {SUITE: _suite()}, {SUITE: _suite(body=f"x = 1  # {OR}")}, f"{SUITE}:\\d+ {re.escape(standard.OR_TRUE_ADDED)}"),
                 ("true in a validation file", {SCRIPT: "exit 0\n"}, {SCRIPT: f"make {OR}\n"}, f"{SCRIPT}:\\d+ {re.escape(standard.OR_TRUE_ADDED)}"),
                 ("a guard that stops qualifying", {SCRIPT: GUARDS}, {SCRIPT: lost}, f"{SCRIPT}:\\d+ keeps"),
                 ("a stop function that calls an unknown name", {SCRIPT: "exit 0\n"}, {SCRIPT: stray}, f"{SCRIPT}:\\d+ {re.escape(standard.OR_TRUE_ADDED)}"),
                 ("a shared name for a different skip", {SUITE: GATED}, {SUITE: _shared(call=GATE.replace("node", "go"))}, f"{SUITE}:\\d+ {standard.SKIP_ADDED}"),
                 ("three stop functions", {SCRIPT: "exit 0\n"}, {SCRIPT: GUARDS}, ""),
                 ("a shared name for the same skip", {SUITE: GATED}, {SUITE: _shared()}, ""),
                 ("a skip added to a test", {SUITE: _suite()}, {SUITE: _suite(second=f"    {SKIP_LINE}\n")}, f"{SUITE}:\\d+ {standard.SKIP_ADDED}")]
        held = SHELL + _stop(f'kill -9 "$1" {QUIET}', "sleep 1")  # a guard that stops qualifying is refused without an added line
        cases += [("a guard kept under an added line", {SCRIPT: held}, {SCRIPT: "echo\n" + held.replace("sleep 1", "sleep 2")}, ""),
                  ("a removed guard", {SCRIPT: held}, {SCRIPT: SHELL + _stop("sleep 1")}, "")]
        for what, text in {"a statement": held.replace("sleep 1", "echo"), "text after the brace": held.replace("\n}", "\n} 2>/dev/null"),
                           "an alias": held + "alias kill=:\n", "another shell": held.replace("bash", "fish"),
                           "a joined line": held.replace("stop()", "echo |\nstop()")}.items():
            cases.append((f"a guard kept beside {what}", {SCRIPT: held}, {SCRIPT: text}, f"{SCRIPT}:\\d+ keeps"))
        for name, before, after, said in cases:
            with self.subTest(name):
                refused = self.commits(before, after)
                self.assertRegex(refused, said) if said else self.assertEqual("", refused)
        self.put(".olivercode/policy.json", json.dumps({"tests": {"allow": ["tests/test_ok.py"]}}))
        self.assertEqual("", self.commits({}, {"tests/test_ok.py": "import unittest\n"}))
        self.assertIn(f"tests/test_new.py {land_gate.NOT_ALLOWED}", self.commits({}, {"tests/test_new.py": "import unittest\n"}))
        launch = "run(['chromium', '--user-data-dir=/tmp/p'{}])\n"  # a browser launch with a profile needs the mock keychain flags
        refused = self.commits({}, {"shot.py": launch.format("")})
        self.assertIn(standard.KEYCHAIN_FLAGS, refused)
        self.assertNotIn(standard.WEAKENS, refused)
        self.assertEqual("", self.commits({}, {"shot.py": launch.format(", '--use-mock-keychain', '--password-store=basic'")}))
        self.assertEqual("", self.commits({}, {"NOTES.md": "The app opens Google Chrome with its own `--user-data-dir`.\n"}))  # a document only describes a launch

    def test_an_owner_approved_skip_passes_once_and_only_in_its_file(self):
        """An approved file passes its first added skip; a second skip, another file and an added always-true fallback are still refused (#3250)."""
        skip = (SUITE, 3, "+", "    @" + "unittest.skip" + "('x')", 0)
        other = ("tests/test_other.py", 3, "+", skip[3], 0)
        again = (SUITE, 9, "+", skip[3], 0)
        self.assertEqual([], land_gate.weakened([skip], approved={SUITE}))
        self.assertEqual(2, len(land_gate.weakened([skip, other, again], approved={SUITE})))
        self.assertEqual(1, len(land_gate.weakened([(SUITE, 4, "+", f"x = 1  # {OR}", 0)], approved={SUITE})))








GATE = "unittest.skip" + 'Unless(shutil.which("node"), "needs node")'
IMPORTS = "import shutil\nimport unittest\n\n"
GATED = f"{IMPORTS}\n@{GATE}\nclass TestA(unittest.TestCase):\n    def test_a(self):\n        pass\n\n\nclass TestB(unittest.TestCase):\n    @{GATE}\n    def test_b(self):\n        pass\n"


def _shared(name="needs_node", call=GATE):
    return GATED.replace(f"\n@{GATE}\nclass TestA", f"{name} = {call}\n@{name}\nclass TestA").replace(f"    @{GATE}", f"    @{name}")


class TestCleanRebasesOntoTheLandingBranch(Base):
    def test_clean_rebases_a_stale_worktree_onto_the_engine_branch_stories_land_on(self):  # #1862
        from lib import cmd_repo, health_standards, placement
        git(self.main, "checkout", "-q", "-B", "staging", "origin/main")
        (self.main / "c.txt").write_text("c"); git(self.main, "add", "."); git(self.main, "commit", "-q", "-m", "Stage c (#2)")
        git(self.main, "push", "-q", "origin", "staging")  # staging holds a commit main does not, so a rebase onto main would not match
        stale = placement.Worktree(self.wt, "story/9", False, False, self.main)
        def clean(held):
            with mock.patch.object(agent_loop, "setting", return_value="staging"), mock.patch.object(agent_loop, "is_engine_repo", return_value=True), \
                    mock.patch.object(agent_loop, "default_branch", return_value="staging"), mock.patch("lib.gitfiles.default_branch", return_value="staging"), \
                    mock.patch.object(placement, "worktrees", return_value=[stale]), mock.patch.object(placement, "clean", return_value=[]), \
                    mock.patch.object(health_standards, "stale_hook", return_value="stale"), mock.patch.object(land_steps, "prepare_worktree", return_value=[]), \
                    mock.patch.object(placement, "held_reason", return_value=held):
                return quiet(cmd_repo.command_clean, True)
        before = git(self.wt, "rev-parse", "HEAD").stdout
        self.assertIn("KEPT", clean("a dispatch claim holds story #9")[1])  # a story a builder holds is not rebased
        self.assertEqual(before, git(self.wt, "rev-parse", "HEAD").stdout)
        code, out = clean("")
        self.assertEqual(0, code, out)
        self.assertIn("REBUILT", out)
        self.assertEqual(git(self.main, "rev-parse", "origin/staging").stdout, git(self.wt, "rev-parse", "HEAD^").stdout,
                         "the story's commit now sits on staging's newest commit, not on main")


class TestStoryReads(Base):
    """The repo slug, read from origin or the backlog config, runs for real here."""

    def test_the_slug_comes_from_the_origin_remote_or_falls_back_to_the_backlog_config(self):
        git(self.main, "remote", "set-url", "origin", "https://github.com/acme/widgets.git")
        self.assertEqual("acme/widgets", REAL_STORY_SLUG(self.wt))
        git(self.main, "remote", "remove", "origin")  # origin names no repo
        (self.main / "docs").mkdir(exist_ok=True)
        (self.main / "docs" / "backlog-config.json").write_text(json.dumps({"repoOwner": "acme", "repoName": "gadgets"}))
        self.assertEqual("acme/gadgets", REAL_STORY_SLUG(self.wt))


class TestLandingCommentsOnlyInTheUsersRepo(Base):
    """A landing posts its story comment only in a repo the account can push to, and lands as before (#1744)."""

    def setUp(self):
        super().setUp()
        self.comment.side_effect = REAL_STORY_COMMENT
        self.body = "Files area: a.txt\nCreates: b.txt"  # b.txt is outside it, so the landing has a comment to post
        slug = "/".join(land_steps.backlog_setup.origin_owner_name(self.main)).lower()
        self.read = f"repos/{slug}"
        p = mock.patch.object(cmd_land.board_api, "gh_text"); self.sent = p.start(); self.addCleanup(p.stop)
        p = mock.patch.object(cmd_land, "_failed_checks", return_value=[]); p.start(); self.addCleanup(p.stop)  # these count the calls that comment

    def land_with(self, push):
        with mock.patch.object(cmd_land.board_api, "gh_api", side_effect=lambda args: access(args, push)) as gh:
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

    def test_a_commit_outside_the_files_area_lands_and_is_named_on_the_users_story(self):
        """A refusal made each restart repeat the same edit, so validation and the reader judge
        the change and the story records the extra files."""
        self.assertNotIn("No comment is posted", self.land_with(True))
        self.sent.assert_called_once()
        self.assertIn("outside the Files area: b.txt", self.sent.call_args.args[2])
        self.assertIn("b.txt", (self.root / "home" / "land" / "land-main-9.log").read_text())
        self.assertEqual("b", git(self.root / "origin.git", "show", "main:b.txt").stdout)

class TestLandingWritesAreCounted(Base):
    """#1693: each write a landing or a promotion sends is recorded, even at the cap or the drain's share, and a read records nothing."""

    def setUp(self):
        super().setUp()
        self.home = temp_dir(self)
        for p in (mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(self.home), "OLIVERCODE_GH_LANE": ""}),
                  mock.patch.object(land_steps, "story_slug", return_value="o/r"), mock.patch.object(land_steps, "main_checkout", return_value=None),
                  mock.patch("log_action.write_refusal", return_value="")):
            p.start(); self.addCleanup(p.stop)
        p = mock.patch.object(cmd_land.subprocess, "run", return_value=mock.Mock(returncode=0, stdout=""))
        self.sent = p.start(); self.addCleanup(p.stop)

    def test_a_read_records_nothing_and_each_write_records_one(self):
        REAL_STORY_BODY(self.wt, "9")
        cmd_land._ci_refusal("o/r", "abc1234")
        self.assertEqual((2, []), (self.sent.call_count, recorded_writes(self.home)))
        self.assertEqual(["gh", "api", "repos/o/r/issues/9", "--jq", '.body // ""'], self.sent.call_args_list[0].args[0])  # the body is read over REST
        for code, text in ((0, "Files area: a.txt\n"), (1, "")):  # a failed read returns none, and so does a missing slug
            with mock.patch.object(cmd_land.subprocess, "run", return_value=mock.Mock(returncode=code, stdout=text)):
                self.assertEqual(text or None, REAL_STORY_BODY(self.wt, "9"))
        with mock.patch.object(land_steps, "story_slug", return_value=""):
            self.assertIsNone(REAL_STORY_BODY(self.wt, "9"))
        REAL_STORY_COMMENT(self.wt, "9", "Landed.", set(), io.StringIO())  # a comment and a label each record one write
        self.assertEqual(["gh", "api", "repos/o/r/issues/9/comments", "-f", "body=Landed."], self.sent.call_args.args[0])
        self.assertEqual(1, len(recorded_writes(self.home)))
        cmd_land.board_api.gh_text("repos/o/r/issues/9/labels", "-f", "labels[]=on-main")
        self.assertEqual(2, len(recorded_writes(self.home)))

    def test_at_the_cap_or_the_drains_share_the_write_is_sent_and_recorded_in_its_lane(self):
        for lane, seeded, kind in (("", [time.time() - 120] * 250, float), ("drain", [int(time.time()) - 120] * 150, int)):
            with self.subTest(lane=lane), mock.patch.dict(os.environ, {"OLIVERCODE_GH_LANE": lane}):
                (self.home / "gh-writes.json").write_text(json.dumps({"v": 1, "t": seeded}))
                self.sent.reset_mock()
                REAL_STORY_COMMENT(self.wt, "9", "Landed.", set(), io.StringIO())
                self.assertEqual((1, len(seeded) + 1), (self.sent.call_count, len(recorded_writes(self.home))))
                self.assertEqual({kind}, {type(t) for t in recorded_writes(self.home)})



class PromoteBase(Base):
    """The promote fixture: a staging branch with two stories ahead of main, and fake CI, validation and labels. Holds no tests."""

    def setUp(self):
        super().setUp()
        git(self.main, "push", "-q", "origin", "main:staging")
        git(self.main, "checkout", "-q", "-b", "stg", "origin/staging")
        for n in ("5", "6"):
            (self.main / f"s{n}.txt").write_text(n)
            git(self.main, "add", "."); git(self.main, "commit", "-q", "-m", f"Story {n} (#{n})")
        git(self.main, "push", "-q", "origin", "stg:staging")
        self.results, self.labels, self.runs, self.refused = [True], [], [], set()
        self.open = []  # the open stories (#2184)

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
                  mock.patch.object(land_steps, "story_slug", return_value="o/r"),
                  mock.patch.object(cmd_land.open_issues, "fetch", side_effect=lambda slug: self.open),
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
    """`olivercode promote` puts one commit of staging's files on main after CI and one validation, and labels the stories (#1305)."""

    def test_promote_puts_one_release_commit_on_main_and_rollback_restores_the_previous_one(self):
        stg, old = self.sha("origin/staging"), self.sha("origin/main")
        code, out = self.promote(seconds=300)  # the limit itself passes
        git(self.main, "fetch", "-q", "origin")
        self.assertEqual(0, code, out)
        self.assertEqual((self.sha(f"{stg}^{{tree}}"), old), (self.sha("origin/main^{tree}"), self.sha("origin/main^")))  # staging's files in one commit on main's head
        self.assertEqual(f"Release staging {stg[:8]}: #5, #6", git(self.main, "log", "-1", "--format=%s", "origin/main").stdout.strip())
        self.assertEqual(["repos/o/r/issues/5/labels", "repos/o/r/issues/6/labels"], self.labels)
        self.assertEqual([stg], self.runs)  # one validation, and none of main
        self.assertEqual(1, cmd_land.open_issues.fetch.call_count)
        self.assertEqual(2, len(json.loads((Path(os.environ["OLIVERCODE_HOME"]) / "gh-writes.json").read_text())))  # the CI read records nothing
        self.assertIn("2 stories carry on-main.", out)
        self.assertFalse(self.queue().exists())
        bad, staging = self.sha("origin/main"), self.sha("origin/staging")
        self.results = [False, True]
        with mock.patch.object(cmd_land.Path, "cwd", return_value=self.main):
            code, out = quiet(cmd_land.command_promote, ["--rollback"])
            self.assertEqual((1, bad), (code, self.sha("origin/main")), out)  # content that fails validation is not pushed
            code, out = quiet(cmd_land.command_promote, ["--rollback"])
            self.assertEqual(0, code, out)
            self.assertIn("git merge -s ours origin/main", out)
            git(self.main, "fetch", "-q", "origin")
            new = self.sha("origin/main")
            self.assertEqual((self.sha(f"{old}^{{tree}}"), bad, staging), (self.sha(f"{new}^{{tree}}"), self.sha(f"{new}^"), self.sha("origin/staging")))
            self.assertEqual(1, quiet(cmd_land.command_promote, ["--rollback"])[0])  # already rolled back
        code, out = self.promote()
        self.assertEqual((1, new), (code, self.sha("origin/main")))
        self.assertIn("git merge -s ours origin/main", out)  # a plain merge would drop the release from staging
        self.assertEqual(2, len(self.labels))  # the release and rollback commits carry no story number, so no label is sent again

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

    def assert_refused(self, said, validations=0):
        """Promote refuses with `said` in its output, has validated `validations` times, and leaves main and the labels as they were."""
        main = self.sha("origin/main")
        self.runs.clear()
        code, out = self.promote()
        git(self.main, "fetch", "-q", "origin")
        self.assertEqual(1, code)
        self.assertIn(said, out)
        self.assertEqual((main, validations, []), (self.sha("origin/main"), len(self.runs), self.labels))

    def test_ci_that_is_running_failed_or_absent_pushes_nothing_and_names_why(self):
        for name, ci, said in (("running", [{"name": "unit", "status": "in_progress", "conclusion": None}], "unit is in_progress"),
                               ("failed", [{"name": "unit", "status": "completed", "conclusion": "failure"}], "unit is failure"),
                               ("none", [], "CI has no check")):
            with self.subTest(name):
                self.ci = ci
                self.assert_refused(said)

    def test_both_archive_tags_failing_or_a_repo_that_is_not_the_engine_moves_nothing(self):
        tags = mock.patch.object(cmd_land, "_push", return_value=mock.Mock(returncode=1, stdout="", stderr="remote: denied"))
        engine = mock.patch.object(cmd_land.agent_loop, "is_engine_repo", return_value=False)
        drain = mock.patch.object(cmd_land.run_lock, "active", return_value={"pid": 1})
        for name, patch, said in (("tags", tags, "could not be pushed at main's old head, so main was not moved and nothing was promoted.\nremote: denied"), ("engine", engine, "settings name none for this repo"),
                                  ("drain", drain, "a drain is running")):
            with self.subTest(name), patch:
                self.assert_refused(said, validations=int(name == "tags"))  # the tag push comes after the validation

    def test_an_open_p0_refuses_and_names_it(self):  # #2184; a failed read refuses too (#2472)
        main = self.sha("origin/main")
        for issues, said in (([{"number": 8, "body": "Priority: P1"}, {"number": 9, "body": "Priority: P0"}], "(#9)"), (None, "open stories could not be read")):
            with self.subTest(said=said):
                self.open = issues
                code, out = self.promote()
                self.assertEqual(1, code)
                self.assertIn(said, out)
                self.assertNotIn("#8", out)
                self.assertEqual((main, [], []), (self.sha("origin/main"), self.runs, self.labels))

    def test_a_changelog_older_than_a_change_refuses_and_lists_it_and_a_current_one_does_not(self):
        def commit(name, text, subject):
            (self.main / name).write_text(text)
            git(self.main, "add", "."); git(self.main, "commit", "-q", "-m", subject)
            git(self.main, "push", "-q", "origin", "stg:staging")
        commit("CHANGELOG.md", "one", "Changelog (#4)")
        commit("s7.txt", "7", "Story 7 (#7)")
        self.assert_refused("Story 7 (#7)")
        self.assertNotIn("Changelog (#4)", self.promote()[1])
        commit("CHANGELOG.md", "two", "Changelog again (#8)")
        self.assertEqual(0, self.promote()[0])

    def test_a_failed_validation_or_one_over_the_limit_promotes_nothing_and_says_why(self):
        main, staging = self.sha("origin/main"), self.sha("origin/staging")
        for result, seconds, said in ((False, 10, "gate 'tests' failed"), (True, 300.5, "took 301 seconds, over the 300-second limit")):
            with self.subTest(said=said):
                self.results, self.runs[:] = [result], []
                code, out = self.promote(seconds)
                git(self.main, "fetch", "-q", "origin")
                self.assertEqual(1, code)
                self.assertIn(said, out)
                self.assertEqual(([staging], main, staging, []), (self.runs, self.sha("origin/main"), self.sha("origin/staging"), self.labels))


    def test_a_promote_whose_day_tag_is_taken_pushes_a_distinct_tag_and_says_so(self):
        old = self.sha("origin/main")
        day = f"archive/main-{time.strftime('%Y-%m-%d')}"
        git(self.main, "push", "-q", "origin", f"{self.sha('origin/staging')}:refs/tags/{day}")
        code, out = self.promote()
        self.assertEqual(0, code, out)
        self.assertIn(f"{day}-{old[:8]}", out)
        self.assertIn("could not be pushed", out)
        self.assertEqual(old, git(self.root / "origin.git", "rev-parse", f"{day}-{old[:8]}^{{commit}}").stdout.strip())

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
        linked = self.root / "linked"  # a linked worktree is refused before the rehearsal, by promote and by rollback
        git(self.main, "worktree", "add", "-q", "--detach", str(linked))
        for run in (cmd_land.promote, cmd_land.rollback):
            code, out = quiet(run, linked)
            self.assertEqual(1, code)
            self.assertIn(f"main checkout: {self.main.resolve()}", out)
        self.assertEqual([], self.runs)

    def test_promote_writes_one_commit_and_the_next_release_labels_only_its_own_story(self):
        old, staging = self.sha("origin/main"), self.sha("origin/staging")
        code, out = self.promote()
        self.assertEqual(0, code, out)
        new = self.sha("origin/main")
        self.assertEqual((old, self.sha(f"{staging}^{{tree}}"), 1), (self.sha(f"{new}^"), self.sha(f"{new}^{{tree}}"), int(git(self.main, "rev-list", "--count", f"{old}..{new}").stdout)))
        self.assertEqual(0, git(self.main, "merge-base", "--is-ancestor", new, "origin/staging").returncode)
        self.assertEqual(["repos/o/r/issues/5/labels", "repos/o/r/issues/6/labels"], self.labels)
        (self.main / "s7.txt").write_text("7")
        git(self.main, "checkout", "-q", "-B", "stg", "origin/staging")
        git(self.main, "add", "."); git(self.main, "commit", "-q", "-m", "Story 7 (#7)")
        git(self.main, "push", "-q", "origin", "stg:staging")
        self.labels.clear(); self.results = [True]
        code, out = self.promote()
        self.assertEqual(0, code, out)
        self.assertEqual(["repos/o/r/issues/7/labels"], self.labels)
        self.assertEqual(new, self.sha(f"{self.sha('origin/main')}^"))

class TestSessionProbe(Base):
    """A branch that changes scripts/lib/model.py starts one real session before it lands."""

    def change(self):
        self.put("scripts/lib/model.py", "x = 1\n")
        git(self.wt, "add", "."); git(self.wt, "commit", "-q", "-m", "Change the fence (#9)")

    def probe(self, fence, ran=None, engine=True):
        read = mock.Mock(returncode=0, stdout=json.dumps(fence), stderr="")
        calls, real = [], subprocess.run

        def fake(argv, **kw):
            if cmd_land.PROBE_FENCE not in argv and argv[0] != "claude":
                return real(argv, **kw)  # git
            calls.append(argv)
            return ran if argv[0] == "claude" else read
        with mock.patch("shutil.which", return_value="/bin/claude"), mock.patch.object(cmd_land.subprocess, "run", side_effect=fake), \
                mock.patch.object(cmd_land.agent_loop, "is_engine_repo", return_value=engine):
            return cmd_land._probe_session(self.wt, "main"), calls

    def test_only_the_sandbox_and_permissions_keys_reach_the_session_and_each_outcome_is_told(self):
        plain = {"sandbox": {}, "permissions": {}}
        self.assertEqual(("", []), self.probe(plain))  # the branch leaves the settings alone
        self.change()
        self.assertEqual(("", []), self.probe(plain, engine=False))  # a repo that is not OliverCode starts nothing
        fence = {"sandbox": {"enabled": True}, "permissions": {"deny": []}, "env": {"X": "1"}, "hooks": {"Stop": []}, "apiKeyHelper": "run"}
        said, calls = self.probe(fence, mock.Mock(returncode=1, stdout="", stderr="Invalid settings"))
        self.assertIn("Invalid settings", said)
        argv = calls[-1]
        self.assertEqual({"sandbox", "permissions"}, set(json.loads(argv[argv.index("--settings") + 1])))
        self.assertEqual("", argv[argv.index("--tools") + 1])
        said, _ = self.probe(fence, mock.Mock(returncode=0, stdout=json.dumps({"is_error": True, "result": "bad"}), stderr=""))
        self.assertIn("refused", said)
        said, _ = self.probe(plain, mock.Mock(returncode=1, stdout="", stderr="Not logged in. Please run /login"))
        self.assertIn("probe could not run", said)  # signed out is not a settings fault
        said, _ = self.probe(plain, mock.Mock(returncode=0, stdout=json.dumps({"result": "ok"}), stderr=""))
        self.assertEqual("", said)
        with mock.patch("shutil.which", return_value=None), mock.patch.object(cmd_land.agent_loop, "is_engine_repo", return_value=True):
            self.assertIn("probe could not run", cmd_land._probe_session(self.wt, "main"))


class TestLandsOnAnyDefaultBranch(Base):
    """Land reads the repo's default branch and validation, and fast-forwards the story's own repo."""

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
        with mock.patch.object(cmd_land, "_validates", return_value=True) as ran:
            out = self.landed()
        self.assertEqual(git(origin, "rev-parse", "master").stdout, git(self.main, "rev-parse", "HEAD").stdout, out)
        ran.assert_called()
        self.assertEqual(engine_head, git(engine, "rev-parse", "HEAD").stdout, "the OliverCode checkout was moved")


# Built from pieces so this file never holds the literal the check looks for: the check reads this file's own added lines.
SKIP_LINE = "@" + "unittest.skip" + "('later')"


class TestLandStaysInStory(Base):
    """A landing refuses a commit that changes a file outside its story's Files area, or that weakens a test."""

    def test_a_commit_that_adds_an_unnamed_file_or_has_no_readable_story_is_refused_and_named(self):
        for name, body, test_file, result, logged in (
                ("a file no Creates line names", "Files area: b.txt, other.py\nCreates: b.txt", "x = 1\n", "unplanned-file",
                 "adds other.py, which no Creates line names"),
                ("a story that cannot be read", None, None, "scope-unchecked", "")):
            with self.subTest(name):
                self.setUp()
                self.body = body
                if test_file:
                    (self.wt / "other.py").write_text(test_file)
                    git(self.wt, "add", "."); git(self.wt, "commit", "-q", "-m", "Test b (#9)")
                self.assertIn(f"RESULT {result}", self.blocked())
                self.assertIn(logged, (self.root / "home" / "land" / "land-main-9.log").read_text())

    def test_a_created_module_and_its_test_land(self):
        base = git(self.wt, "rev-parse", "HEAD").stdout.strip()
        self.put("scripts/lib/bug_speed.py", "x = 1\n"); self.put("tests/test_bug_speed.py", "pass\n")
        git(self.wt, "add", "."); git(self.wt, "commit", "-q", "-m", "Add (#9)")
        self.assertEqual("", land_steps.unplanned(self.wt, base, "Creates: scripts/lib/bug_speed.py"))
        base = git(self.wt, "rev-parse", "HEAD").stdout.strip()
        git(self.wt, "mv", "scripts/lib/bug_speed.py", "scripts/lib/speed.py"); git(self.wt, "commit", "-q", "-m", "Move (#9)")
        self.assertEqual("", land_steps.unplanned(self.wt, base, ""))  # a renamed file is not an added one
        base = git(self.wt, "rev-parse", "HEAD").stdout.strip()
        for name, data in (("f.woff2", b"\0\1font"), ("i.png", b"\x89PNG\0")):
            (self.wt / name).write_bytes(data)
        git(self.wt, "add", "."); git(self.wt, "commit", "-q", "-m", "Assets (#9)")
        self.assertEqual("", land_steps.unplanned(self.wt, base, ""))
        self.put("run.sh", "echo\n"); self.put("a.svg", "<svg/>\n")
        git(self.wt, "add", "."); git(self.wt, "commit", "-q", "-m", "Source (#9)")
        self.assertIn("adds a.svg, run.sh", land_steps.unplanned(self.wt, base, ""))

    def test_the_landing_refuses_with_the_check_the_loop_runs_against_the_base_it_rebased_on(self):
        with mock.patch.object(land_gate, "weakening", return_value="Refused: weak.") as check:
            out = self.blocked()
        self.assertIn("RESULT weakened-test", out)
        check.assert_called_once_with(self.wt, "origin/main", 9)
        self.assertIn("Refused: weak.", (self.root / "home" / "land" / "land-main-9.log").read_text())

    def test_a_shrink_story_lands_only_when_its_commits_remove_more_lines_than_they_add(self):
        self.put("a.py", "x\ny\nz\n"); self.push()
        self.put("a.py", "x\ny\nw\n"); self.put("docs/a.md", "guide\n"); git(self.wt, "add", "."); git(self.wt, "commit", "-q", "-m", "Swap (#9)")
        for title, body, refused in (("Remove the dead helpers", "", True), ("Tidy", "Rewrite: the lane", True),
                                     ("Tidy", "As the owner, I want to cut the unused code, so that it is small.", True),
                                     ("Fix the lane", "", False)):
            with self.subTest(title, body=body):
                self.assertEqual(refused, "add 1 code and test lines and remove 1" in land_steps.grew(self.wt, "main", title, body))
        self.title = "Remove the dead helpers"
        self.assertIn("RESULT grew", self.blocked())
        self.put("a.py", "x\n"); git(self.wt, "commit", "-qam", "Cut (#9)")
        self.assertEqual("", land_steps.grew(self.wt, "main", self.title, ""))

    def test_a_rewritten_expected_file_is_refused_unless_the_files_area_grants_it(self):  # #3677
        base_files = {"tests/native/boxes/org-chart.json": '{"x": 1}\n', "mockups/org-chart.png": "a",
                      "tests/fixtures/data.json": '{"y": 1}\n', "tests/golden/g.json": '{"y": 1}\n', "a.snap": "old\n"}
        for path, text in base_files.items():
            self.put(path, text)
        self.push()
        base = git(self.wt, "rev-parse", "HEAD").stdout.strip()

        def changed(body, **edits):
            for path, text in edits.items():
                git(self.wt, "rm", "-q", path) if text is None else self.put(path, text)
            git(self.wt, "add", "."); git(self.wt, "commit", "-q", "-m", "Edit (#9)")
            result = land_steps.rewrote_expected(self.wt, base, intake.files_area(body))
            git(self.wt, "reset", "-q", "--hard", base)
            return result

        table = [
            ("a box file with no Files area", "", {"tests/native/boxes/org-chart.json": '{"x": 2}\n'}, "tests/native/boxes/org-chart.json"),
            ("a box file whose drawing is named but unchanged", "Files area: mockups/org-chart.png",
             {"tests/native/boxes/org-chart.json": '{"x": 2}\n'}, "tests/native/boxes/org-chart.json"),
            ("a box file whose drawing is named and redrawn", "Files area: mockups/org-chart.png",
             {"tests/native/boxes/org-chart.json": '{"x": 2}\n', "mockups/org-chart.png": "b"}, ""),
            ("a fixture file with no Files area", "", {"tests/fixtures/data.json": '{"y": 2}\n'}, ""),
            ("a golden file with no Files area", "", {"tests/golden/g.json": '{"y": 2}\n'}, "tests/golden/g.json"),
            ("a .snap file with no Files area", "", {"a.snap": "new\n"}, "a.snap"),
            ("a .snap file the Files area names", "Files area: a.snap", {"a.snap": "new\n"}, ""),
            ("an expected file only added or deleted", "", {"tests/native/boxes/org-chart.json": None, "tests/native/boxes/new.json": "{}\n"}, ""),
        ]
        for name, body, edits, expect in table:
            with self.subTest(name):
                result = changed(body, **edits)
                self.assertIn(expect, result) if expect else self.assertEqual("", result)

        with self.subTest("a box file in a repo that tracks no mockups"):
            git(self.wt, "rm", "-q", "mockups/org-chart.png"); git(self.wt, "commit", "-q", "-m", "Drop drawing (#9)")
            base = git(self.wt, "rev-parse", "HEAD").stdout.strip()
            self.assertEqual("", changed("", **{"tests/native/boxes/org-chart.json": '{"x": 3}\n'}))
            git(self.wt, "reset", "-q", "--hard", "HEAD~1")

        # the landing itself refuses the same way, under the weakened-test word, and names the file
        self.put("tests/native/boxes/org-chart.json", '{"x": 2}\n')
        git(self.wt, "add", "."); git(self.wt, "commit", "-q", "-m", "Shift (#9)")
        self.blocked()
        self.assertIn("tests/native/boxes/org-chart.json, an expected file the Files area does not name",
                      (self.root / "home" / "land" / "land-main-9.log").read_text())

    def test_each_way_of_silencing_a_test_is_refused_and_names_the_line(self):
        forms = {"a unittest skip": "@unittest.s~kip('later')", "a raised skip": "raise unittest.Skip~Test('later')", "an expected failure": "@unittest.expected~Failure",
                 "a pytest xfail mark": "@pytest.mark.x~fail", "a pytest xfail call": "pytest.x~fail('later')", "a pytest skip mark": "pytestmark = pytest.mark.s~kip",
                 "a Go skip": 't.S~kip("later")', "a Go skipf": 't.Sk~ipf("later")'}  # the ~ splits each word so this file's own lines do not match
        for name, line in forms.items():
            with self.subTest(name):
                diff = f"diff --git a/tests/test_b.py b/tests/test_b.py\n--- a/tests/test_b.py\n+++ b/tests/test_b.py\n@@ -1,0 +2,1 @@\n+{line.replace('~', '')}\n"
                self.assertEqual(["tests/test_b.py:2 adds a skip"], [r[:29] for r in land_gate.weakened(land_gate._changed_lines(diff))])


class TestSharedSkip(CommitCheck):
    """Identical skips that become one name are no new skip."""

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


class TestLandDecisions(Plain):
    """Decisions that read no repository: claims, the venv link, the REST read."""

    def test_only_one_of_several_simultaneous_claims_wins(self):
        lock = self.root / "race.lock"
        code = ("import sys; sys.path.insert(0, %r); from pathlib import Path\n"
                "from lib import cmd_land\n"
                "with cmd_land._claim(Path(%r)) as held: "
                "print(held or 'won', flush=True); sys.stdin.read()"
                % (str(REPO_ROOT / "scripts"), str(lock)))
        pipes = dict(stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        procs = [subprocess.Popen([sys.executable, "-c", code], **pipes) for _ in range(6)]
        # each claimer holds until its stdin closes
        results = [p.stdout.readline().strip() for p in procs]
        for p in procs:
            p.communicate()
        self.assertEqual(1, results.count("won"), results)


class TestWeakenedTests(unittest.TestCase):
    """The weakening check reads a zero-context diff for a skip or a trailing true; a removed assertion is never refused."""

    def diff(self, path, hunk, *lines):
        return f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n{hunk}\n" + "".join(f"{line}\n" for line in lines)

    def test_a_diff_is_refused_or_passed_by_what_it_adds(self):
        new_test = self.diff("tests/test_new.py", "@@ -0,0 +1,1 @@", "+    pass")
        added = frozenset({"tests/test_new.py"})
        deleted = "diff --git a/tests/test_gone.py b/tests/test_gone.py\n--- a/tests/test_gone.py\n+++ /dev/null\n@@ -1,0 +0,1 @@\n-        self.assertEqual(1, f())\n"
        or_true = "make " + OR
        for name, diff, kwargs, expected in (
                ("or true added to product code", self.diff("scripts/lib/a.py", "@@ -1,0 +2,1 @@", "+" + or_true), {}, []),
                ("no tests.allow setting", new_test, {"added": added}, []),
                ("assertions removed from a test that stays", self.diff("tests/test_a.py", "@@ -5,2 +5,1 @@", "-        self.assertEqual(1, f())", "-        self.assertTrue(g())", "+        pass"), {}, []),
                ("a test file deleted whole", deleted, {}, [])):
            with self.subTest(name):
                self.assertEqual(expected, land_gate.weakened(land_gate._changed_lines(diff), **kwargs))
