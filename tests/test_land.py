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
from lib import agent_loop, cmd_land, cmd_status, drain_io, intake, owner_queue  # noqa: E402
from lib import land_gate, land_steps, placement, run_scope, standard  # noqa: E402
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
        self.main, self.wt = self.root / "main", self.root / "wt"
        p = mock.patch.object(cmd_land, "OC_ROOT", self.main); p.start(); self.addCleanup(p.stop)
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

class TestLandSquash(Base):
    """A story with several commits lands as one commit named by the story title and number (#898)."""

    def conflicting_commits(self):
        """The story's first commit and main both rewrite a.txt."""
        (self.wt / "a.txt").write_text("story")
        git(self.wt, "add", "."); git(self.wt, "commit", "-q", "-m", "Change a (#9)")
        self.move_main("a.txt", "main")
        git(self.wt, "fetch", "-q", "origin")

    def test_a_branch_that_still_conflicts_pushes_nothing_and_keeps_its_commits(self):  # #1585
        self.conflicting_commits()
        head, pushed = git(self.wt, "rev-parse", "HEAD").stdout, git(self.main, "rev-parse", "origin/main").stdout
        out = self.blocked()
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
            self.move_main("a.txt", "main")
            return passed
        with mock.patch.object(cmd_land, "_validates", moving):
            _, out = self.land()
        self.assertIn("RESULT rebase-conflict", out)
        self.assertEqual(head, git(self.wt, "rev-parse", "HEAD").stdout)
        self.assertEqual("", git(self.wt, "status", "--porcelain").stdout)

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

    def test_a_failed_stack_records_nothing(self):
        other = self.second()
        (ok, _), ran, record = self.stacked([(self.wt, "9"), (other, "1")], passed=False)
        self.assertFalse(ok)
        record.assert_not_called()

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
        self.assertIn(".log", out)

    def test_a_created_file_whose_name_git_quotes_lands_with_its_creates_line(self):  # git escapes an accented name unless -z is given, so it never matched its Creates line
        self.body = "Files area: lib/café.py\nCreates: lib/café.py, b.txt"  # b.txt is the fixture's own new file
        self.put("lib/café.py", "x = 1\n")
        git(self.wt, "add", "."); git(self.wt, "commit", "-q", "-m", "Add the module (#9)")
        self.landed()

    def _repo_with_gitignore(self, name, text=None):
        repo = scratch_repo(self.root / name, branch="main")
        (repo / ".gitignore").write_text(text if text is not None else (Path(__file__).resolve().parent.parent / ".gitignore").read_text())
        git(repo, "add", ".gitignore"); git(repo, "commit", "-q", "-m", "ignore")
        return repo

    def test_a_package_folder_one_level_down_gets_its_node_modules_linked_and_ignored(self):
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

    def test_a_validation_that_litters_an_untracked_folder_never_dirties_the_worktree_for_a_later_land(self):  # #2931
        (self.wt / "scripts" / "validate.sh").write_text("mkdir -p debris-leftover && touch debris-leftover/f 'stray file.txt'\nexit 1\n")
        git(self.wt, "commit", "-qam", "a validation that litters and fails")
        for _ in range(2):  # a stale dirty-worktree refusal would replace validate-failed on the second land
            out = self.blocked()
            self.assertIn("RESULT validate-failed", out)
            self.assertEqual("", git(self.wt, "status", "--porcelain").stdout)
            self.assertFalse((self.wt / "debris-leftover").exists() or (self.wt / "stray file.txt").exists())


class TestLandChatTelemetry(Base):
    """A chat landing writes run-log rows from the session's transcripts (#1533)."""

    def setUp(self):
        super().setUp()
        self.home = self.root / "home"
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

    def test_a_headless_round_of_the_same_session_covers_no_span(self):  # #1660
        cmd_land.agent_loop.log_round("story-8", 1, "m", {"session_id": "sess"}, kind="build")
        self.chat("9", int(time.time()) - 60, int(time.time()) + 10)
        self.assertEqual(17, self.counted("9"))

    def test_a_run_log_that_cannot_be_read_writes_no_token_row_and_still_logs_the_landing(self):
        with mock.patch.object(cmd_status, "kept_rows", side_effect=OSError("no")):
            _, said = quiet(cmd_land.log_chat_build, self.wt, "9", "sess", "S", time.time() - 60)
        self.assertEqual(["claimed", "landed"], [r.get("stage") for r in self.rows()])
        self.assertIn("No token row was written for story #9", said)

    def test_a_landing_with_no_session_writes_no_token_rows(self):
        self.assertEqual(0, self.land()[0])
        self.assertEqual([], self.rows())


class TestLandReusesAPass(Base):
    """A recorded pass is pushed without a second validation, also after a rebase that picked up
    only unrelated commits. One that reaches the story is validated again."""

    def test_a_rebase_validates_again_only_when_it_picked_up_something_of_the_storys(self):
        lines = "1\n2\n3\n4\n5\n6\n7\n"
        # what staging changed, its new text, and the validations the landing then runs
        for name, text, runs in (("docs/LIMITS.json", '{"limit": 900}', 0),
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
                self.move_main("n.txt")
                return False
            return real(wt, log, *cmd, env=env)

        with self.waiting(), mock.patch.object(cmd_land, "_run", moving), mock.patch.object(cmd_land, "TRIES", 1), \
                mock.patch.object(cmd_land, "BUDGET", 50), mock.patch.object(cmd_land, "PAUSE", 0), \
                mock.patch.object(cmd_land.time, "monotonic", lambda: self.now):
            self.landed()
        self.assertEqual(1, len(pushes))  # one refused push, then the retry lands within the budget left after the wait
        self.assertEqual(1, len(validation_rows()))  # main gained only n.txt, so the pass stands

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


class TestLandsOnAnyDefaultBranch(Base):
    """#1012: land reads the repo's default branch and validation, and fast-forwards the story's own repo."""

class TestUnfinishedWork(Base):
    def test_work_that_fails_validation_keeps_its_worktree_and_pushes_no_branch(self):
        (self.wt / "scripts" / "validate.sh").write_text("exit 1\n")
        git(self.wt, "commit", "-qam", "break validation")
        head = git(self.wt, "rev-parse", "HEAD").stdout
        out = self.blocked()
        self.assertIn("RESULT validate-failed", out)
        self.assertIn("No branch was pushed", out)
        self.assertTrue(self.wt.exists())
        self.assertEqual(head, git(self.wt, "rev-parse", "HEAD").stdout, "the branch keeps its own commits (#1901)")
        self.assertEqual(git(self.main, "rev-parse", "origin/main").stdout, git(self.main, "rev-parse", "HEAD").stdout)
        remote = git(self.main, "ls-remote", "--heads", "origin").stdout
        self.assertNotIn("story/9", remote)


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
        with mock.patch.object(land_steps, "add_worktree") as add:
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

    def partial(self):
        """The story's worktree with one commit of its own on its branch."""
        land_steps.add_worktree(self.repo, self.wt, "5")
        (self.wt / "done.txt").write_text("partial\n")
        git(self.wt, "add", "done.txt")
        git(self.wt, "commit", "-q", "-m", "Partial (#5)")

    def test_an_existing_branch_with_its_worktree_keeps_commits_and_uncommitted_work(self):
        self.partial()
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


# Built from pieces so this file never holds the literal the check looks for: the check reads this file's own added lines (#1073).
SKIP_LINE = "@" + "unittest.skip" + "('later')"


class TestLandStaysInStory(Base):
    """A landing refuses a commit that changes a file outside its story's Files area, or that weakens a test (#1073)."""

class TestAfterLandingStep(Base):
    """A landed story that still has an after-landing step is put in front of the owner (#1566)."""

    BODY = "Intro.\r\n\r\n## After landing\r\n\r\nA lead converts the live data\r\nwith convert.py.\r\n\r\n## Notes\r\nNot part of it."

    def lines(self):
        return [i for i in owner_queue.open_items() if str(i.get("key", "")).startswith("after-landing:")]

    def assertNoneQueued(self):
        self.assertEqual([], owner_queue.items())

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

    def step(self, body):
        """Run the landing's after-landing step alone and return what it printed and logged."""
        log = io.StringIO()
        _, out = quiet(cmd_land.pending_step, self.wt, "9", body, log)
        return out + log.getvalue()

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

    def setUp(self):
        super().setUp()
        self.lane(MOVE_TESTS)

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

    def test_one_removed_line_pays_for_one_added_line(self):
        refused = self.check({SUITE: _suite("import new\n", _gated("new") * 2)})
        self.assertIn(f"{SUITE}:8 adds a skip", refused)
        self.assertEqual(1, refused.count("adds a skip"), refused)
        self.assertEqual("", self.check({SUITE: _suite("import new\n", _gated("new") * 2)},
                                        {SUITE: _suite(gate=_gated("old") * 2)}))

    def test_a_skip_in_a_file_with_a_space_or_an_accent_in_its_name_is_refused_and_a_quoted_name_is_named(self):
        for name in ("tests/test gate.py", "tests/test_gâté.py"):
            self.assertIn(f"{name}:8 adds a skip", self.check({name: _suite("import new\n", _gated("new") * 2)}, {name: _suite()}), name)
        self.assertIn('tests/test\\"q.py', self.check({'tests/test"q.py': NEW_SUITE}))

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

    def script(self, after, before="exit 0\n", path=SCRIPT):
        return self.commits({path: before}, {path: after})

    def test_each_way_of_weakening_a_test_is_refused_and_a_moved_or_shared_skip_lands(self):
        lost = SHELL + END + STOP  # stop_tree keeps its guard line, but freeze is gone, so it no longer qualifies
        stray = SHELL + f'stop() {{ frob "$1"; kill -KILL "$1" {QUIET}; }}\n'
        cases = (("true in a test", {SUITE: _suite()}, {SUITE: _suite(body=f"x = 1  # {OR}")}, f"{SUITE}:\\d+ {re.escape(standard.OR_TRUE_ADDED)}"),
                 ("true in a validation file", {SCRIPT: "exit 0\n"}, {SCRIPT: f"make {OR}\n"}, f"{SCRIPT}:\\d+ {re.escape(standard.OR_TRUE_ADDED)}"),
                 ("a guard that stops qualifying", {SCRIPT: GUARDS}, {SCRIPT: lost}, f"{SCRIPT}:\\d+ keeps"),
                 ("a stop function that calls an unknown name", {SCRIPT: "exit 0\n"}, {SCRIPT: stray}, f"{SCRIPT}:\\d+ {re.escape(standard.OR_TRUE_ADDED)}"),
                 ("a shared name for a different skip", {SUITE: GATED}, {SUITE: _shared(call=GATE.replace("node", "go"))}, f"{SUITE}:\\d+ {standard.SKIP_ADDED}"),
                 ("a shared name for the same skip", {SUITE: GATED}, {SUITE: _shared()}, ""))
        for name, before, after, said in cases:
            with self.subTest(name):
                refused = self.commits(before, after)
                self.assertRegex(refused, said) if said else self.assertEqual("", refused)
        self.put(".olivercode/policy.json", json.dumps({"tests": {"allow": ["tests/test_ok.py"]}}))
        self.assertEqual("", self.commits({}, {"tests/test_ok.py": "import unittest\n"}))
        self.assertIn(f"tests/test_new.py {land_gate.NOT_ALLOWED}", self.commits({}, {"tests/test_new.py": "import unittest\n"}))

    def test_three_stop_functions_land(self):
        self.assertEqual("", self.script(GUARDS))

GATE = "unittest.skip" + 'Unless(shutil.which("node"), "needs node")'
IMPORTS = "import shutil\nimport unittest\n\n"
GATED = f"{IMPORTS}\n@{GATE}\nclass TestA(unittest.TestCase):\n    def test_a(self):\n        pass\n\n\nclass TestB(unittest.TestCase):\n    @{GATE}\n    def test_b(self):\n        pass\n"


def _shared(name="needs_node", call=GATE):
    return GATED.replace(f"\n@{GATE}\nclass TestA", f"{name} = {call}\n@{name}\nclass TestA").replace(f"    @{GATE}", f"    @{name}")


class TestSharedSkip(CommitCheck):
    """Identical skips that become one name are no new skip (#1665)."""

    def gate(self, after=None, before=GATED, others=None):
        return self.commits({SUITE: before}, {SUITE: _shared() if after is None else after, **(others or {})})

class TestStoryReads(Base):
    """The repo slug, read from origin or the backlog config, runs for real here."""

    def test_the_slug_comes_from_the_origin_remote_or_falls_back_to_the_backlog_config(self):
        git(self.main, "remote", "set-url", "origin", "https://github.com/acme/widgets.git")
        self.assertEqual("acme/widgets", REAL_STORY_SLUG(self.wt))
        git(self.main, "remote", "remove", "origin")  # origin names no repo
        (self.main / "docs").mkdir(exist_ok=True)
        (self.main / "docs" / "backlog-config.json").write_text(json.dumps({"repoOwner": "acme", "repoName": "gadgets"}))
        self.assertEqual("acme/gadgets", REAL_STORY_SLUG(self.wt))


class TestLandDecisions(Plain):
    """Decisions that read no repository: claims, the venv link, the REST read."""

class TestLandingCommentsOnlyInTheUsersRepo(Base):
    """A landing posts its story comment only in a repo the account can push to, and lands as before (#1744)."""

    def setUp(self):
        super().setUp()
        self.comment.side_effect = REAL_STORY_COMMENT
        self.body = "Files area: a.txt\nCreates: b.txt"  # b.txt is outside it, so the landing has a comment to post
        slug = "/".join(land_steps.backlog_setup.origin_owner_name(self.main)).lower()
        self.read = f"repos/{slug}"
        p = mock.patch.object(land_steps, "gh"); self.sent = p.start(); self.addCleanup(p.stop)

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
    """The weakening check reads a zero-context diff for a skip or a trailing true; a removed assertion is never refused (#1073, #2929)."""

    def diff(self, path, hunk, *lines):
        return f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n{hunk}\n" + "".join(f"{line}\n" for line in lines)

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
        self.unread = 0  # the audit ledger's unread count (#2089)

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
                  mock.patch.object(cmd_land, "_unread", side_effect=lambda wt: self.unread),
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

    def test_rollback_restores_the_previous_release_in_a_new_commit(self):
        old = self.sha("origin/main")
        self.assertEqual(0, self.promote()[0])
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

    def test_a_running_drain_or_an_unread_or_unreadable_audit_refuses_before_any_validation(self):
        for name, unread, drain, said in (("drain", 0, {"pid": 1}, "a drain is running"), ("unread", 3, {}, "3 files changed since the audit read them"),
                                          ("unreadable", None, {}, "audit ledger could not be read")):
            with self.subTest(name), mock.patch.object(cmd_land.run_lock, "active", return_value=drain):
                self.unread = unread
                self.assert_refused(said)

    def test_ci_that_is_running_failed_or_absent_pushes_nothing_and_names_why(self):
        for name, ci, said in (("running", [{"name": "unit", "status": "in_progress", "conclusion": None}], "unit is in_progress"),
                               ("failed", [{"name": "unit", "status": "completed", "conclusion": "failure"}], "unit is failure"),
                               ("none", [], "CI has no check")):
            with self.subTest(name):
                self.ci = ci
                self.assert_refused(said)

    def test_both_archive_tags_failing_or_a_repo_that_is_not_the_engine_moves_nothing(self):
        tags = mock.patch.object(cmd_land, "_push", return_value=mock.Mock(returncode=1))
        engine = mock.patch.object(cmd_land.agent_loop, "is_engine_repo", return_value=False)
        for name, patch, said in (("tags", tags, "could not be pushed at main's old head"), ("engine", engine, "settings name none for this repo")):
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

if __name__ == "__main__":
    unittest.main()
