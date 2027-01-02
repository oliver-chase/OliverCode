"""The agent loop: scripts/lib/agent_loop.py, driven by a scripted Claude Code and a scripted validation."""

import functools
import itertools
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock
from zoneinfo import ZoneInfo

from _support import REPO_ROOT, git, quiet, scratch_repo, temp_dir  # noqa: E402

from lib import agent_loop, cmd_status, drain_io, drain_story, failure_log, health_machine, limits, model, settle_stopped  # noqa: E402

def reply(text="done", code=0, tokens=10, session_id="c1"):
    answer = {"structured": {"verdict": "pass"}} if text == "PASS" else {}  # a reader's pass is a field of its reply, not its text
    return {"code": code, "text": text, "tokens": tokens, "session_id": session_id, **answer}

def read_whole(text="PASS"):
    """A reader's pass that names no file of a diff in a file as unread."""
    return {**reply(text), "structured": {"verdict": "pass", "unread": "none"}}

def repo_with_validation(case, script="exit 0\n", repo=None):
    """A repo whose scripts/validate.sh holds `script`: a new temp dir, or the one given."""
    repo = repo or temp_dir(case)
    (repo / "scripts").mkdir(exist_ok=True)
    (repo / "scripts" / "validate.sh").write_text(script)
    return repo

class Scripted:
    """A Claude Code that returns its replies in order and keeps the prompts and resume ids it was given."""

    def __init__(self, *replies):
        self.replies, self.prompts, self.resumes, self.models = list(replies), [], [], []

    def __call__(self, prompt, cwd, **kw):
        self.prompts.append(prompt)
        self.resumes.append(kw.get("resume"))
        self.models.append(kw.get("model"))
        item = self.replies.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

class TestValidationCommand(unittest.TestCase):
    """The audit's done check and fleet check run this same rule, so its order is pinned here."""

    def test_the_claude_md_named_script_wins_over_validate_or_check_and_no_script_is_none(self):
        repo = temp_dir(self)
        self.assertIsNone(agent_loop.validation_command(repo))
        self.assertIn(agent_loop.NAME_FILTER, agent_loop.SYSTEM)
        (repo / "package.json").write_text(json.dumps({"scripts": {"check": "x", "verify": "y"}}))
        self.assertEqual(["npm", "run", "check"], agent_loop.validation_command(repo))
        (repo / "CLAUDE.md").write_text("Run `npm run verify` before a commit.\n")
        self.assertEqual(["npm", "run", "verify"], agent_loop.validation_command(repo))

    def test_a_declared_kind_falls_back_only_when_the_repo_names_no_command_of_its_own(self):  # #2948
        repo = temp_dir(self)
        (repo / ".olivercode").mkdir()
        (repo / ".olivercode" / "policy.json").write_text(json.dumps({"kind": "skills"}))
        self.assertIsNone(agent_loop.validation_command(repo))  # no skills folder, no .githooks/pre-commit: nothing to run
        (repo / "skills" / "a").mkdir(parents=True)
        (repo / "skills" / "a" / "SKILL.md").write_text("---\nname: a\ndescription: x\n---\n")
        fallback = agent_loop.validation_command(repo)
        self.assertEqual([sys.executable], fallback[:1])
        self.assertIn("check_skill_structure.py", fallback[1])
        (repo / "package.json").write_text(json.dumps({"scripts": {"check": "exit 0"}}))
        (repo / "CLAUDE.md").write_text("Run `npm run check` before every commit.\n")
        self.assertEqual(["npm", "run", "check"], agent_loop.validation_command(repo))  # the repo's own command wins
        repo_with_validation(self, "#!/usr/bin/env bash\nexit 0\n", repo)
        self.assertEqual(["bash", "scripts/validate.sh"], agent_loop.validation_command(repo))

class TestValidateOnce(unittest.TestCase):
    """The runner's pass is recorded so land never repeats it."""

    def setUp(self):
        self.repo = temp_dir(self)
        (self.repo / "scripts").mkdir()
        (self.repo / "scripts" / "validate.sh").write_text("exit 0\n")

    def argv(self, code=0, tests=()):
        ran = agent_loop.subprocess.CompletedProcess([], code, "ok", "")
        with mock.patch.object(agent_loop.run_scope, "run", return_value=ran) as run, mock.patch.object(agent_loop.validated, "record") as record:
            agent_loop.validate_code(self.repo, tests=tests)
        return run.call_args.args[0], record

    def test_a_rewritten_tracked_file_is_restored_with_a_patch_and_a_builder_edit_is_kept(self):
        home = temp_dir(self)
        self.enterContext(mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(home)}))
        git(self.repo, "init", "-q"); (self.repo / "clean.txt").write_text("a\n"); (self.repo / "mine.txt").write_text("a\n")
        git(self.repo, "add", "-A"); git(self.repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "x")
        (self.repo / "mine.txt").write_text("builder\n")
        (self.repo / "scripts" / "validate.sh").write_text("exit 0\n")  # untracked, so it is not a rewrite
        before = agent_loop._changed(self.repo)
        (self.repo / "clean.txt").write_text("rewritten\n"); (self.repo / "mine.txt").write_text("rewritten\n")
        self.assertEqual(["clean.txt"], agent_loop.restore_rewritten(self.repo, before))
        self.assertEqual("a\n", (self.repo / "clean.txt").read_text())
        self.assertEqual("rewritten\n", (self.repo / "mine.txt").read_text())
        self.assertIn("+rewritten", next((home / "validate-rewrites").iterdir()).read_text())
        (self.repo / "clean.txt").write_text("again\n")
        with mock.patch.object(Path, "write_text", side_effect=OSError):
            self.assertEqual([], agent_loop.restore_rewritten(self.repo, before))
        self.assertEqual("again\n", (self.repo / "clean.txt").read_text())  # no copy, no restore

    def test_a_pass_is_recorded_for_the_worktree_and_a_failure_is_not(self):
        self.assertEqual(1, self.argv()[1].call_count)
        self.assertEqual(0, self.argv(code=1)[1].call_count)
        whole = self.repo / agent_loop.OUTPUT_FILE
        with mock.patch.object(agent_loop, "image_folder", return_value=self.repo / "images"):
            self.argv()
            self.assertEqual("ok", whole.read_text())  # a pass keeps the whole output
            self.argv(code=1)
            self.assertFalse(whole.exists())  # a failure removes it
        with self.subTest("touched tests alone run through the runner and record no pass, so landing runs the full suite"):
            command, record = self.argv(tests=["tests/test_a.py"])
            self.assertEqual([".", "tests/test_a.py"], command[-2:])
            record.assert_not_called()

    def test_a_timeout_exit_and_a_runner_timeout_both_report_the_timed_out_code(self):
        """Exit 124 from the gates and a runner timeout are the same code, and neither records a pass."""
        ran = agent_loop.subprocess.CompletedProcess([], 124, "", "gate stopped")
        with mock.patch.object(agent_loop.run_scope, "run", return_value=ran), mock.patch.object(agent_loop.validated, "record") as record:
            self.assertEqual(agent_loop.TIMED_OUT, agent_loop.validate_code(self.repo)[0])
        with mock.patch.object(agent_loop.run_scope, "run", side_effect=agent_loop.subprocess.TimeoutExpired("x", 1)):
            self.assertEqual(agent_loop.TIMED_OUT, agent_loop.validate_code(self.repo)[0])
            self.assertIn("ran past", agent_loop.validate(self.repo)[1])
        record.assert_not_called()
        seen = []
        for last in ("test_a ...\ntest_b hangs", "test_c ...\ntest_d hangs"):  # a stopped run's last lines reach the caller, and never change its key
            with mock.patch.object(agent_loop.run_scope, "run", side_effect=agent_loop.subprocess.TimeoutExpired("x", 1, output=last)):
                seen.append(agent_loop.validate_code(self.repo)[1])
        self.assertRegex(seen[0], r"(?s)^Validation ran past \d+ seconds and was stopped\..*test_b hangs$")
        self.assertEqual(seen[0].key, seen[1].key)
        self.assertEqual(agent_loop.stopped_tail("").strip(), agent_loop.stopped_tail("").splitlines()[0])  # a silent run keeps the sentence alone

    def test_every_story_validates_whatever_its_review(self):
        for mode in ("none", "full"):
            with self.subTest(mode=mode), mock.patch.object(agent_loop, "validate", return_value=(False, "bad")) as check:
                agent_loop.run_loop("do it", self.repo, "s1", run=Scripted(reply("built"), model.ModelError("stop")), say=lambda *_: None, review_mode=mode)
            check.assert_called_once_with(str(self.repo))

class TestValidationRow(unittest.TestCase):
    """#1702: each validation the runner starts leaves one row in the run log."""

    OUTPUT = ("  Test processes at once: 3, set by available memory\n  Test processes at once: 6, set by the core count\n"
              "  Test processes at once: 5, set by the core count\n  Ran 41 tests across 2 modules, all passed\n")

    def setUp(self):
        self.repo, self.home = temp_dir(self), temp_dir(self)
        scratch_repo(self.repo, branch="story/17")
        git(self.repo, "remote", "add", "origin", "https://github.com/Owner/Widgets.git")
        repo_with_validation(self, repo=self.repo)
        self.enterContext(mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(self.home)}))
        self.enterContext(mock.patch.object(agent_loop.validated, "record"))
        self.enterContext(mock.patch.object(agent_loop.os, "getloadavg", return_value=(2.456, 9.0, 9.0)))

    def validate(self, output=OUTPUT, code=0, raises=None):
        ran = agent_loop.subprocess.CompletedProcess([], code, output, None)
        with mock.patch.object(agent_loop.run_scope, "run", return_value=ran, side_effect=raises):
            return agent_loop.validate_code(self.repo)

    def test_status_intake_the_next_model_and_spend_read_the_same_with_the_rows(self):
        agent_loop.log_stage("story-17", "widgets", "validating")
        agent_loop.log_round("story-17", agent_loop.RESTART_ROUND, "sonnet", {"cost_usd": 1.5})
        agent_loop.log_stage("story-17", "widgets", "landing")

        def read():
            return (cmd_status.run_log(), cmd_status.kept_rows(), agent_loop.restart_model("story-17", "sonnet"), agent_loop.logged_spend("story-17", "owner/widgets"))

        before = read()
        self.validate(code=1)
        self.assertEqual(4, len(agent_loop.run_log_rows()))
        self.assertEqual(before, read())

        agent_loop.log_round("story-18", 1, "m", {"cost_usd": 2.0})  # a changed log is read again, once for every story asked
        with mock.patch.object(agent_loop, "run_log_rows", wraps=agent_loop.run_log_rows) as reads:
            spent = [agent_loop.logged_spend(f"story-{n}", "owner/widgets") for n in (17, 18, 17)]
        self.assertEqual((1, 1.5, 2.0, 1.5), (reads.call_count, *spent))

    def test_a_holder_is_named_and_a_recorded_pass_takes_no_turn_unless_fresh(self):
        with agent_loop.holding("builder"):
            self.validate()
        self.assertEqual("builder", agent_loop.run_log_rows()[0]["holder"])
        with mock.patch.object(agent_loop.validated, "recorded_pass", return_value={"time": "t"}) as passed, mock.patch.object(agent_loop.run_scope, "run") as ran:
            git(self.repo, "add", "-A")
            git(self.repo, "commit", "-qm", "all")
            result, said = quiet(agent_loop.validate_code, self.repo)
            self.assertEqual((0, "This tree passed the full validation at t."), result)
            self.assertIn("already passed, so it takes no turn", said)
            passed.return_value = {"time": "t", "output": "14 passed"}
            self.assertEqual((0, "14 passed"), quiet(agent_loop.validate_code, self.repo)[0])
            ran.assert_not_called()
            with agent_loop.holding("drain", fresh=True):
                ran.return_value = agent_loop.subprocess.CompletedProcess([], 0, self.OUTPUT, None)
                agent_loop.validate_code(self.repo)
            ran.assert_called_once()

    def test_a_run_log_that_cannot_be_written_leaves_the_result_unchanged(self):
        (self.home / "run-log.jsonl").mkdir()
        code, tail = self.validate("done\n", code=3)
        self.assertEqual((3, "done"), (code, tail))

class TestValidationTurns(unittest.TestCase):
    """#1714: a computer runs only as many validations as it has turns."""

    def setUp(self):
        self.repo, self.home, self.said, self.now = repo_with_validation(self, f'test -n "${agent_loop.TURN_MARK}"\n'), temp_dir(self), [], 0.0
        self.enterContext(mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(self.home)}))
        self.enterContext(mock.patch.object(agent_loop, "limit", side_effect=lambda name: 1 if name == "validationTurns" else limits.limit(name)))
        self.enterContext(mock.patch.object(agent_loop, "_tune"))
        self.enterContext(mock.patch.object(agent_loop.validated, "record"))
        self.enterContext(mock.patch.object(model, "sealed", side_effect=lambda command, cwd, env=None: (list(command), dict(env) if env is not None else dict(os.environ))))  # these turn tests are not about sandboxing (#3684)
        os.environ.pop(agent_loop.TURN_MARK, None)  # this suite itself may run inside a validation that holds a turn

    def hold(self):
        held = agent_loop.turn(self.fail)
        held.__enter__()
        self.addCleanup(held.__exit__, None, None, None)
        return functools.partial(held.__exit__, None, None, None)

    def clock(self, on_sleep):
        """agent_loop's clock, which a pause moves on 100 seconds before `on_sleep` runs."""
        def sleep(_):
            self.now += 100
            self.assertLess(self.now, 1000, "the turn never came free")
            on_sleep()

        fake = mock.Mock(monotonic=lambda: self.now, sleep=sleep, time=lambda: self.now)
        return mock.patch.object(agent_loop, "time", fake)

    def test_the_time_limit_and_the_recorded_seconds_start_at_the_turn(self):
        git_repo = scratch_repo(self.repo, branch="story/17")
        release, started = self.hold(), []

        def run(*a, **k):
            self.now += 7
            return agent_loop.subprocess.CompletedProcess([], 0, "ok", None)

        with self.clock(release), mock.patch.object(agent_loop.run_scope, "run", side_effect=run) as ran, \
                mock.patch.dict(agent_loop.STAGE_START, {"story-17": 50.0}):
            quiet(agent_loop.validate_code, git_repo, lambda: started.append(self.now))
            self.assertEqual(150.0, agent_loop.STAGE_START["story-17"])  # the landing row's seconds leave the wait out
        self.assertEqual(([100.0], agent_loop.VALIDATE_TIMEOUT), (started, ran.call_args.kwargs["timeout"]))
        row = json.loads(agent_loop.run_log_lines()[-1])
        self.assertEqual((100, 7), (row["waited"], row["seconds"]))

    def test_a_waiting_run_starts_when_the_holder_is_killed_though_its_child_lives_on(self):
        code = ("import subprocess, sys, time\nfrom lib import agent_loop\n"
                "with agent_loop.turn():\n"
                "    child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'], stdout=subprocess.DEVNULL)\n"
                "    print(child.pid, flush=True)\n    time.sleep(60)\n")
        holder = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True, start_new_session=True,
                                  env={**os.environ, "PYTHONPATH": str(REPO_ROOT / "scripts")})
        self.addCleanup(holder.stdout.close)
        self.addCleanup(holder.wait)
        self.addCleanup(os.killpg, holder.pid, signal.SIGKILL)
        child = int(holder.stdout.readline())

        def kill():
            holder.kill()
            holder.wait()

        with self.clock(kill):
            (result, said) = quiet(agent_loop.validate_code, self.repo)
        self.assertEqual(0, result[0])
        self.assertIn("is waiting", said)
        os.kill(child, 0)  # still alive

    def test_a_second_validation_waits_for_the_first_says_so_once_and_then_runs(self):
        release, ran, pauses = self.hold(), [], []

        def pause():
            pauses.append(len(ran))
            if len(pauses) == 3:
                release()

        run = agent_loop.run_scope.run
        with self.clock(pause), mock.patch.object(agent_loop.run_scope, "run", side_effect=lambda *a, **k: ran.append(1) or run(*a, **k)):
            _, said = quiet(agent_loop.validate_code, self.repo)
        self.assertEqual(([0, 0, 0], [1]), (pauses, ran))
        self.assertEqual(1, said.count("\n"))  # said once, not on every pause

    def test_two_turns_run_together_and_the_third_waits_holding_one_each(self):
        with mock.patch.object(agent_loop, "limit", return_value=2):
            first = self.hold()
            self.hold()
            with self.clock(first), agent_loop.turn(lambda line, **_: self.said.append(line)) as (waited, _, release):
                self.assertEqual((100, 1), (waited, len(self.said)))
                self.assertTrue(release())
                with agent_loop.turn(self.fail) as (waited, _, release):  # the freed turn starts the next with no wait
                    self.assertEqual(0.0, waited)
                    with mock.patch.object(limits, "setting", side_effect={"validationTurns": 1}.get):
                        self.assertFalse(release())  # one turn saved keeps it
        with self.subTest("a level cut to 1 under a saved 2 still releases, and the ceiling is the saved 2"):
            home = temp_dir(self)
            self.enterContext(mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(home)}))
            self.enterContext(mock.patch.object(limits, "setting", side_effect={"validationTurns": 2}.get))
            self.enterContext(mock.patch.object(limits, "default_turns", return_value=1))
            self.assertEqual(2, limits.ceiling("validationTurns"))
            agent_loop.saved_state.write(limits.state_file(), {"validationTurns": {"start": 2, "level": 1, "why": ""}})
            with agent_loop.turn(self.fail) as (_, _, release):
                self.assertTrue(release())
            agent_loop.quiet_release(self.repo, lambda: False)()
            self.assertIn(str(self.repo), agent_loop.WENT_QUIET)  # remembered though no turn was freed
            agent_loop.WENT_QUIET.discard(str(self.repo))

    def test_a_validation_inside_a_validation_or_naming_its_tests_takes_no_turn(self):
        self.hold()
        with mock.patch.dict(os.environ, {agent_loop.TURN_MARK: "1"}), self.clock(lambda: self.fail("it waited")):
            self.assertEqual(((0, ""), ""), quiet(agent_loop.validate_code, self.repo))
        (self.repo / "test_mark.py").write_text(f"import os, unittest\nclass T(unittest.TestCase):\n    def test_mark(self):\n        self.assertEqual('1', os.environ[{agent_loop.TURN_MARK!r}])\n")
        with self.clock(lambda: self.fail("it waited")):  # a named-test run takes no turn and keeps the mark
            self.assertEqual(0, quiet(agent_loop.validate_code, self.repo, None, ("test_mark.py",))[0][0])
        self.assertEqual(0, json.loads(agent_loop.run_log_lines()[-1])["waited"])

    def test_a_run_marks_its_environment_and_frees_its_turn_when_it_ends_or_raises(self):
        self.assertEqual(0, agent_loop.validate_code(self.repo)[0])  # the script fails without the mark
        with mock.patch.object(agent_loop.run_scope, "run", side_effect=RuntimeError), self.assertRaises(RuntimeError):
            agent_loop.validate_code(self.repo)
        self.hold()  # a turn still held would call self.fail

    def test_a_home_that_cannot_be_written_runs_at_once(self):
        blocked = self.home / "a-file"
        blocked.write_text("")
        with mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(blocked)}), self.clock(lambda: self.fail("it waited")):
            self.assertEqual(((0, ""), ""), quiet(agent_loop.validate_code, self.repo))

class TestTurnCount(unittest.TestCase):
    """The ceiling is the smaller of cores over 3 and GB over 5, at least 1."""

    def test_the_turns_follow_the_cores_and_the_memory(self):
        rows = ((8, 8, 1), (10, 16, 3), (15, 64, 5), (64, 15, 3), (2, 64, 1), (24, 64, 8))
        for cores, gb, expected in rows:
            with self.subTest(cores=cores, gb=gb), mock.patch.object(agent_loop.os, "cpu_count", return_value=cores), \
                    mock.patch.object(agent_loop.os, "sysconf", side_effect={"SC_PAGE_SIZE": 4096, "SC_PHYS_PAGES": gb * 2**18}.get):
                self.assertEqual(expected, limits.default_turns())
        with mock.patch.object(agent_loop.os, "cpu_count", return_value=64), mock.patch.object(agent_loop.os, "sysconf", side_effect=OSError):
            self.assertEqual(1, limits.default_turns())
            pins = ((3, 3), (1, 1), (4, 4), (0, 1), (6, 6), (True, 1), ("3", 1), (None, 1))
            for pinned, expected in pins:  # a value that does not fit is unset
                with self.subTest(pinned=pinned), mock.patch.object(limits, "setting", return_value=pinned):
                    self.assertEqual(expected, agent_loop.limit("validationTurns"))

class TestTurnGrowth(unittest.TestCase):
    """An unpinned limit starts at 1, rises one step after 2 minutes of room up to its ceiling,
    and drops one step when something else loads the machine."""

    def test_the_level_grows_with_room_stops_at_the_ceiling_and_drops_on_load(self):
        home = temp_dir(self)
        self.enterContext(mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(home)}))
        self.enterContext(mock.patch.object(limits, "setting", side_effect={"maxBuilders": 3}.get))
        self.enterContext(mock.patch.object(limits, "default_turns", return_value=4))
        load, pressure, clock = mock.Mock(return_value=(1.0, 0, 0)), mock.Mock(return_value=(1, "", 0)), mock.Mock(return_value=1000.0)
        for target, name, value in ((agent_loop.os, "getloadavg", load), (agent_loop.os, "cpu_count", mock.Mock(return_value=8)),
                                    (health_machine, "memory_pressure", pressure), (agent_loop.time, "monotonic", clock)):
            self.enterContext(mock.patch.object(target, name, value))
        self.enterContext(mock.patch.object(limits.local_config, "default_builders",
                                            return_value=12))
        wall = mock.Mock(side_effect=itertools.count(1e9, agent_loop.STEP_GAP))  # each call is a step gap on, so each overload may step
        self.enterContext(mock.patch.object(agent_loop.time, "time", wall))
        chrome = [("Chrome", 900.0, False)]
        busy = self.enterContext(mock.patch.object(agent_loop, "processes", return_value=chrome))
        self.assertEqual((1, 3), (agent_loop.limit("validationTurns"), agent_loop.builders()))  # a pin
        calm = agent_loop._tune(None)
        clock.return_value += agent_loop.GROW_AFTER - 1
        calm = agent_loop._tune(calm)
        self.assertEqual(1, agent_loop.limit("validationTurns"))  # not yet 2 minutes
        for expected in (2, 3, 3):  # the saved maxBuilders of 3 is the ceiling
            clock.return_value += agent_loop.GROW_AFTER
            calm = agent_loop._tune(calm)
            self.assertEqual(expected, agent_loop.limit("validationTurns"))
        self.assertEqual(6, agent_loop.builders())  # the pin rose a step each time, past 4
        load.return_value = (9.0, 0, 0)
        busy.return_value = [("python3", 800.0, True)]
        clock.return_value += agent_loop.GROW_AFTER
        calm = agent_loop._tune(calm)
        both = (agent_loop.limit("validationTurns"), agent_loop.builders())
        self.assertEqual((3, 7), both)  # OliverCode's own load cuts nothing and holds no rise
        mixed = [*chrome, *chrome, ("python3", 50.0, True)]
        busy.return_value = mixed
        for _ in range(2):  # others alone are above the cores
            clock.return_value += agent_loop.GROW_AFTER
            calm = agent_loop._tune(calm)
        self.assertEqual(7, agent_loop.builders())
        busy.return_value = chrome
        self.assertIs(False, agent_loop._tune(calm))
        self.assertEqual((2, 6), (agent_loop.limit("validationTurns"), agent_loop.builders()))
        for dropped in (False, "hard"):  # one step for the whole overload
            busy.return_value = mixed  # OliverCode among the busiest, others still above the cores
            calm = agent_loop._tune(dropped)
            busy.return_value = chrome
            agent_loop._tune(calm)
            self.assertEqual((2, 6), (agent_loop.limit("validationTurns"), agent_loop.builders()))
        for _ in range(4):  # separate overloads
            agent_loop._tune(None)
        self.assertEqual(3, agent_loop.builders())  # load stops at the pin
        pressure.return_value = (2, "", 0)  # memory pressure at warning, after a load drop
        agent_loop._tune(False)
        self.assertEqual((1, 2), (agent_loop.limit("validationTurns"), agent_loop.builders()))  # under the pin
        for name in ("validationTurns", "maxBuilders"):  # the next overload, seen by three processes within a minute, costs one step in all
            agent_loop.saved_state.write(limits.state_file(), {**agent_loop.saved_state.read(limits.state_file()), name: {"start": limits.start_of(name), "level": 3, "why": ""}})
        wall.side_effect, wall.return_value = None, 2e9
        pressure.return_value = (2, "", 0)
        before = agent_loop.builders()
        for _ in range(3):
            agent_loop._tune(None)
            wall.return_value += agent_loop.STEP_GAP / 4
        self.assertEqual(before - 1, agent_loop.builders())
        wall.return_value += agent_loop.STEP_GAP
        agent_loop._tune(None)
        self.assertEqual(before - 2, agent_loop.builders())  # a minute on, a new overload steps again
        wall.side_effect = itertools.count(3e9, agent_loop.STEP_GAP)
        fixed = {"maxBuilders": 3, "fixedLimits": ["maxBuilders"]}  # used as it stands
        limits.setting.side_effect = fixed.get
        self.assertEqual(3, agent_loop.builders())

class TestEasedLoad(unittest.TestCase):
    def test_the_builds_own_overload_lowers_its_processes_holds_starts_and_puts_them_back_within_the_cores(self):
        self.enterContext(mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(temp_dir(self))}))
        load = mock.Mock(return_value=(13.0, 0, 0))
        for target, name, value in ((agent_loop.os, "getloadavg", load), (agent_loop.os, "cpu_count", mock.Mock(return_value=8)),
                                    (health_machine, "memory_pressure", mock.Mock(return_value=(1, "", 0)))):
            self.enterContext(mock.patch.object(target, name, value))
        rows = [(41, "python3", 800.0, "3011", True), (42, "python3", 300.0, "3011", True), (7, "Chrome", 50.0, "", False)]
        self.enterContext(mock.patch.object(agent_loop, "_listed", return_value=rows))
        lower = self.enterContext(mock.patch.object(agent_loop, "_priority"))
        self.addCleanup(agent_loop.EASED.clear)
        agent_loop._tune(None)
        self.assertEqual([mock.call(41, True), mock.call(42, True)], lower.call_args_list)
        self.assertEqual(13.0, agent_loop.outside_load(agent_loop.processes()))  # no builder starts while they are lowered
        row = agent_loop.run_log_rows()[-1]
        self.assertEqual(("load", ["3011"], 2), (row["check"], row["stories"], row["eased"]))
        self.assertIn("python3 800%", row["busiest"])
        load.return_value = (10.0, 0, 0)  # above the cores but not well over: still lowered, logged once
        agent_loop._tune(None)
        self.assertEqual((2, 1), (lower.call_count, len([r for r in agent_loop.run_log_rows() if r.get("check") == "load"])))
        load.return_value = (7.0, 0, 0)
        agent_loop._tune(None)
        self.assertEqual([mock.call(41, False), mock.call(42, False)], lower.call_args_list[2:])
        self.assertEqual(({}, 2), (agent_loop.EASED, agent_loop.run_log_rows()[-1]["restored"]))

class TestRunLogRounds(unittest.TestCase):
    """What a headless run costs (docs/REFERENCE.md), #878: one JSON line per round under the OliverCode home folder."""

    def test_a_log_that_cannot_be_written_never_stops_the_loop(self):
        repo = repo_with_validation(self)
        with mock.patch.object(agent_loop.failure_log, "home", side_effect=OSError("read-only")):
            out = agent_loop.run_loop("do it", repo, "s", run=Scripted(reply(), reply("PASS")), check=lambda cwd: (True, ""), say=lambda *_: None)
        self.assertTrue(out["done"])

class TestExitOne(unittest.TestCase):
    """A session that stops on the turn cap or the timeout is resumed up to RESUME_LIMIT times, and
    every non-zero exit records the CLI's own stop reason and stderr."""

    def setUp(self):
        self.repo, self.home = repo_with_validation(self), temp_dir(self)
        self.enterContext(mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(self.home)}))
        self.enterContext(mock.patch.dict(agent_loop.SPEND, clear=True))
        self.enterContext(mock.patch.dict(agent_loop.TIMEOUTS, clear=True))

    def loop(self, run, **kw):
        return agent_loop.run_loop("do it", self.repo, "story-1", run=run, check=lambda cwd: (True, ""), say=lambda *_: None, model_name="haiku", **kw)

    def rows(self):  # the builder's rounds only, since the reader writes its own rows
        return [r for r in agent_loop.run_log_rows() if "round" in r and not r["story"].endswith("-review")]

    def test_a_turn_cap_or_timeout_resumes_the_same_session_once_and_logs_both_calls(self):
        capped = {**reply("", code=1, session_id="sess"), "stop": "max_turns", "stderr": ""}
        timed = model.ModelTimeout("claude -p ran past 900 seconds and was stopped.", "sid-9")
        for stop, stopped, sid in (("max_turns", capped, "sess"), ("timeout", timed, "sid-9")):
            with self.subTest(stop=stop):
                (self.home / "run-log.jsonl").unlink(missing_ok=True)  # an earlier case's rows would count
                run = Scripted(stopped, reply("committed", session_id=sid), reply("PASS"))
                out = self.loop(run)
                self.assertTrue(out["done"])
                self.assertEqual(["", sid], [r or "" for r in run.resumes[:2]])  # the builder's two calls, then the reader's
                self.assertIn("Continue from where you left off", run.prompts[1])
                rows = self.rows()
                self.assertEqual((stop, False, "", True), (rows[0]["stop"], rows[0]["resumed"], rows[1]["stop"], rows[1]["resumed"]))

    def costs(self, stopped, report):
        """The costs of the two rows of a build stopped at its turn limit and resumed. `stopped` may be an exception, such as a timeout."""
        if not isinstance(stopped, Exception):
            stopped = {**reply("", code=1), "stop": "max_turns", "cost_usd": stopped}
        self.loop(Scripted(stopped, {**reply("committed"), "cost_usd": report}), review_mode="none")
        return [r["cost_usd"] for r in self.rows()]

    def test_a_round_that_resumes_nothing_records_its_cost(self):  # #1759
        capped = {**reply("", code=1), "stop": "max_turns", "cost_usd": 2.00}
        checks = [(False, "a"), (True, "")]  # the fix round after the resumed one is a new session
        agent_loop.run_loop("do it", self.repo, "story-1", run=Scripted(capped, {**reply(), "cost_usd": 2.30}, {**reply(), "cost_usd": 2.50}),
                            check=lambda cwd: checks.pop(0), say=lambda *_: None, model_name="haiku", review_mode="none")
        self.assertEqual(2.50, self.rows()[-1]["cost_usd"])
        for outcomes, resumed in ((["boom", ""], 1), ([""], 0), (["a", "b", "c"], 2)):  # a failing sandboxCheck resumes the same session at most twice, then validation runs as before
            with self.subTest(outcomes=outcomes):
                run, checks = Scripted(*[reply("committed", session_id="sess") for _ in range(3)]), []
                with mock.patch.object(agent_loop, "sandbox_check", side_effect=outcomes):
                    out = agent_loop.run_loop("do it", self.repo, "story-1", run=run, check=lambda cwd: checks.append(1) or (True, ""), say=lambda *_: None, model_name="haiku", review_mode="none")
                self.assertTrue(out["done"])
                self.assertEqual(resumed, sum("sandboxCheck" in p for p in run.prompts))
                self.assertEqual(["sess"] * resumed, run.resumes[1:1 + resumed])
                self.assertEqual(1, len(checks))
        for name, early, writes, told in (("writes", False, True, 1), ("writes nothing", False, False, 0), ("earlier leftover only", True, False, 0)):  # a passing check resumes only for a file it wrote
            with self.subTest(name):
                run, paths = Scripted(reply("committed", session_id="sess"), reply("committed", session_id="sess")), ["left.txt"] if early else []
                def check_writes(*_):
                    paths.extend(["shot.png"] if writes else [])
                    return ""
                with mock.patch.object(agent_loop, "sandbox_check", side_effect=check_writes), mock.patch.object(agent_loop.gitfiles, "changed_paths", side_effect=lambda *_: list(paths)):
                    agent_loop.run_loop("do it", self.repo, "story-1", run=run, check=lambda cwd: (True, ""), say=lambda *_: None, model_name="haiku", review_mode="none")
                self.assertEqual(told, sum("shot.png" in p and "restore or remove" in p for p in run.prompts))
                self.assertNotIn("left.txt", "".join(run.prompts[1:]))
        for config, want in (('{"sandboxCheck": "false"}', ["false"]), ("{}", []), ("not json", [])):  # the command comes from the default branch, and a repo naming none runs nothing
            with mock.patch.object(agent_loop.gitfiles, "default_branch", return_value="main"), mock.patch.object(agent_loop.gitfiles, "run", return_value=agent_loop.subprocess.CompletedProcess([], 0, config, "")) as shown:
                self.assertEqual(want, agent_loop.sandbox_check_command(str(self.repo)))
                self.assertEqual("origin/main:docs/backlog-config.json", shown.call_args.args[-1])
        with tempfile.TemporaryDirectory() as tmp:  # a board file git ignores is read from the main checkout, never from the worktree
            main, tree = Path(tmp) / "main", Path(tmp) / "tree"
            for root, app in ((main, "main-app"), (tree, "tree-app")):
                (root / "docs").mkdir(parents=True)
                (root / "docs" / "backlog-config.json").write_text('{"screenApp": "%s"}' % app)
            done = lambda out, code: agent_loop.subprocess.CompletedProcess([], code, out, "")
            git = lambda cwd, *args, **kw: done("", 1) if args[0] == "show" else done("", 0) if args[0] == "check-ignore" else done(f"{main / '.git'}\n", 0)
            with mock.patch.object(agent_loop.gitfiles, "default_branch", return_value="main"), mock.patch.object(agent_loop.gitfiles, "run", side_effect=git):
                self.assertEqual("main-app", agent_loop.default_branch_config(str(tree), "screenApp"))
            git = lambda cwd, *args, **kw: done("", 1) if args[0] in ("show", "check-ignore") else done(f"{main / '.git'}\n", 0)  # tracked or not: no ignore, no read
            with mock.patch.object(agent_loop.gitfiles, "default_branch", return_value="main"), mock.patch.object(agent_loop.gitfiles, "run", side_effect=git):
                self.assertIsNone(agent_loop.default_branch_config(str(tree), "screenApp"))
        for story, want in (("Screens: a.png, b/c.png", ["run", "a.png", "b/c.png"]), ("Screens: none, because no screen", []), ("no line", [])):  # "{screens}" takes the named drawings and a story naming none skips the check
            with mock.patch.object(agent_loop.gitfiles, "default_branch", return_value="main"), mock.patch.object(agent_loop.gitfiles, "run", return_value=agent_loop.subprocess.CompletedProcess([], 0, '{"sandboxCheck": "run {screens}"}', "")):
                self.assertEqual(want, agent_loop.sandbox_check_command(str(self.repo), story))
        with mock.patch.object(agent_loop, "sandbox_check_command", return_value=["false"]):
            self.assertIn("`false` exited", agent_loop.sandbox_check(str(self.repo)))

    def test_a_turn_cap_resumes_up_to_the_limit_then_stops_and_names_the_cause(self):
        limit = agent_loop.RESUME_LIMIT
        capped = {**reply("", code=1, session_id="sess"), "stop": "max_turns", "stderr": "boom"}
        run = Scripted(*([capped] * (limit + 1)))  # the reader never runs
        out = self.loop(run)
        self.assertFalse(out["done"])
        self.assertEqual(limit + 1, len(run.prompts))
        for text in (f"stop reason max_turns after {limit} resumes", "boom"):
            self.assertIn(text, out["reason"])

    def test_any_other_exit_is_not_resumed_and_keeps_its_stop_reason_and_stderr(self):
        run = Scripted({**reply("", code=1), "stop": "error_during_execution", "stderr": "auth expired"})
        out = self.loop(run)
        self.assertEqual(1, len(run.prompts))
        self.assertEqual((False, 1), (out["done"], out["rounds"]))
        self.assertEqual("claude exited 1 in round 1, stop reason error_during_execution. stderr: auth expired", out["reason"])
        self.assertEqual(("error_during_execution", "auth expired"), (self.rows()[0]["stop"], self.rows()[0]["stderr_tail"]))
        self.assertNotIn("usage_limit", out)  # #1299

    def test_a_resume_records_only_what_it_added_or_the_report_as_reported(self):
        cases = (
            # stopped cost, report, the two rows' costs: a turn limit records what the resume added, a time limit (no cost) the report, a lower report as reported
            (2.00, 2.30, [2.00, 0.30]),
            (model.ModelTimeout("slow", "c1"), 2.30, [None, 2.30]),
            (2.00, 0.30, [2.00, 0.30]),
        )
        for stopped, report, expected in cases:
            with self.subTest(report=report):
                (self.home / "run-log.jsonl").unlink(missing_ok=True)  # an earlier case's rows would count
                agent_loop.SPEND.pop("story-1", None)  # an earlier case's spend would carry into this one
                self.assertEqual(expected, [None if c is None else round(c, 2) for c in self.costs(stopped, report)])
                self.assertAlmostEqual(2.30, agent_loop.logged_spend("story-1", "o/r"))

        # a second resume subtracts the session's total, not what the first resume added
        capped = {**reply("", code=1), "stop": "max_turns"}
        (self.home / "run-log.jsonl").unlink()
        agent_loop.SPEND.pop("story-1", None)  # the cases above would otherwise carry spend into this one
        self.loop(Scripted({**capped, "cost_usd": 2.00}, {**capped, "cost_usd": 3.00},
                           {**reply(), "cost_usd": 3.50}), review_mode="none")
        self.assertEqual([2.00, 1.00, 0.50], [r["cost_usd"] for r in self.rows()])

    def test_the_second_timeout_of_a_story_warns_and_resumes_and_the_third_stops_it_in_any_round_or_restart(self):
        slow = model.ModelTimeout("slow", "sid-9")
        warned = []
        run = Scripted(slow, slow, reply("committed", session_id="sid-9"))
        self.assertTrue(self.loop(run, warn=lambda: warned.append(1), review_mode="none")["done"])  # one story, two timeouts: it resumes and lands
        self.assertEqual((1, 3), (len(warned), len(run.prompts)))
        run = Scripted(slow, reply("never"))  # a restart's first timeout is the story's third
        out = self.loop(run, warn=lambda: warned.append(1))
        self.assertEqual((False, True, True, 1, 1), (out["done"], out["stuck"], out["timed_out"], len(run.prompts), len(warned)))
        self.assertEqual(3, agent_loop.TIMEOUTS["story-1"])

NY = ZoneInfo("America/New_York")
NOON = datetime(2026, 11, 29, 12, 0, tzinfo=NY).timestamp()  # the moment a reset is read at
LIMITS = ("Claude AI usage limit reached|4000000000",
          "5-hour limit reached ∙ resets 3am (America/Los_Angeles)",
          "You've hit your session limit · resets 3:45pm (America/New_York)",
          "You’ve hit your weekly limit · resets Dec 4 at 1pm (America/New_York)",
          "You've hit your Opus limit · resets Dec 4, 1pm (Europe/London)",
          "You've hit your Sonnet limit",
          "Opus weekly limit reached",
          "Sonnet limit reached",
          "You've reached your limit for Fable 5.",
          "You're out of usage credits · resets 9am (UTC)",
          "You're out of extra usage · resets 3pm",
          "Your org is out of usage · contact your admin")
NOT_LIMITS = ("Context limit reached · /compact or /clear to continue",
              "context window limit reached",
              "Prompt is too long",
              "API Error: 500 internal server error",
              "The test printed: you've hit your target")

class TestUsageLimit(unittest.TestCase):
    """#1677: every wording of a usage limit stops the loop, from a builder or a reader, with the reset when one can be read."""

    def setUp(self):
        self.repo, self.home = repo_with_validation(self), temp_dir(self)
        self.enterContext(mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(self.home)}))

    def loop(self, run):
        return agent_loop.run_loop("do it", self.repo, "story-1", run=run, check=lambda cwd: (True, ""), say=lambda *_: None)

    def test_a_builder_that_meets_any_limit_is_not_resumed_or_restarted(self):
        for message in LIMITS:
            for failed in ({**reply(message, code=1), "stop": "max_turns"}, {**reply("", code=1), "stderr": f"warning\n{message}"}):
                with self.subTest(failed=failed):
                    run = Scripted(failed)
                    out = self.loop(run)
                    self.assertEqual((1, False, True), (len(run.prompts), out["done"], out.get("usage_limit")))
                    self.assertIn("usage limit", out["reason"])

    def test_a_reader_that_meets_a_limit_is_asked_once_and_the_loop_passes_it_out(self):
        for message in LIMITS:
            with self.subTest(message=message):
                run = Scripted(reply("built"), {**reply(message, code=1), "stderr": ""})
                out = self.loop(run)
                self.assertEqual((2, False, True), (len(run.prompts), out["done"], out.get("usage_limit")))
                self.assertNotIn("reader_failed", out)
                self.assertIn("usage limit reached, so nothing is pushed", out["reason"])
        run = Scripted(reply("built"), {**reply("", code=1), "stderr": LIMITS[0]})
        self.assertEqual(4000000000, self.loop(run)["reset"])

    def test_a_reply_that_succeeded_marks_no_limit(self):
        self.assertEqual({}, agent_loop.usage_limit(reply(LIMITS[0])))

    def test_a_reader_stopped_by_a_closed_story_ends_the_loop_as_stopped_not_as_a_failed_reader(self):
        run = Scripted(reply("built"), model.ModelStopped("closed"))
        out = self.loop(run)
        self.assertEqual((False, True, 2), (out["done"], out.get("stopped"), len(run.prompts)))
        self.assertNotIn("reader_failed", out)

    def test_another_failure_is_handled_as_any_failed_call(self):
        for message in NOT_LIMITS:
            with self.subTest(message=message):
                builder = self.loop(Scripted({**reply(message, code=1), "stop": "error_during_execution"}))
                self.assertNotIn("usage_limit", builder)
                failed = reply(message, code=1)
                run = Scripted(reply("built"), failed, failed)
                reader = self.loop(run)
                self.assertEqual(3, len(run.prompts))
                self.assertIn("reader_failed", reader)
                self.assertNotIn("usage_limit", reader)

    def test_a_reset_is_read_as_the_next_such_moment_in_its_zone(self):
        for message, expected in (
                ("Claude AI usage limit reached|4000000000", 4000000000),
                ("resets 3:45pm (America/New_York)", datetime(2026, 11, 29, 15, 45, tzinfo=NY)),
                ("usage limit reached|1764447300\nresets 3:45pm (America/New_York)", datetime(2026, 11, 29, 15, 45, tzinfo=NY)),  # a stale epoch
                ("resets 9am (America/New_York)", datetime(2026, 11, 30, 9, 0, tzinfo=NY)),  # already past today
                ("resets 12am (America/New_York)", datetime(2026, 11, 30, 0, 0, tzinfo=NY)),
                ("resets at 18:30 (UTC)", datetime(2026, 11, 29, 18, 30, tzinfo=timezone.utc)),
                ("resets Dec 4 at 1pm (America/New_York)", datetime(2026, 12, 4, 13, 0, tzinfo=NY)),
                ("resets Dec 4, 1:30pm (Europe/London)", datetime(2026, 12, 4, 13, 30, tzinfo=ZoneInfo("Europe/London"))),
                ("resets Jan 2 at 9am (America/New_York)", datetime(2027, 1, 2, 9, 0, tzinfo=NY)),  # next year's
                ("resets Jan 2, 2027, 9am (America/New_York)", datetime(2027, 1, 2, 9, 0, tzinfo=NY))):
            with self.subTest(message=message):
                self.assertEqual(expected if isinstance(expected, int) else int(expected.timestamp()), agent_loop.reset_time(message, NOON))

    def test_a_reset_that_is_missing_or_cannot_be_read_is_none(self):
        for message in ("You've hit your Sonnet limit", "resets 3pm", "resets 3pm (Mars/Olympus)", "resets 3pm (../x)", "resets 25pm (UTC)",
                        "resets 25:00 (UTC)", "resets 3 (UTC)", "resets Foo 4 at 1pm (UTC)", "resets Nov 31 at 1pm (UTC)", "resets soon (UTC)",
                        "usage limit reached|1764447300"):
            with self.subTest(message=message):
                self.assertIsNone(agent_loop.reset_time(message, NOON))
                self.assertEqual({"usage_limit": True}, agent_loop.usage_limit(reply(f"Weekly limit reached. {message}", code=1)))

class TestTimedOutUsage(unittest.TestCase):
    """#1553: a session stopped at its time limit records the tokens its transcript holds from that run."""

    def setUp(self):
        self.repo, self.home, self.user = repo_with_validation(self), temp_dir(self), temp_dir(self)
        self.path = self.user / ".claude" / "projects" / "-repo" / "sid-9.jsonl"
        self.path.parent.mkdir(parents=True)
        self.enterContext(mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(self.home), "HOME": str(self.user)}))
        self.enterContext(mock.patch.dict(agent_loop.TIMEOUTS, clear=True))

    def say_in_transcript(self, mid, tokens, at=None):
        usage = {"input_tokens": tokens, "output_tokens": tokens + 1, "cache_read_input_tokens": tokens + 2, "cache_creation_input_tokens": tokens + 3}
        row = {"type": "assistant", "timestamp": at or datetime.now(timezone.utc).isoformat(), "message": {"id": mid, "model": "m", "usage": usage}}
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(row) + "\n")

    def times_out(self, *messages):
        """A run that writes `messages` to the transcript, then passes its time limit."""
        def run():
            for mid, tokens in messages:
                self.say_in_transcript(mid, tokens)
            raise model.ModelTimeout("claude -p ran past 900 seconds and was stopped.", "sid-9")
        return run

    def loop(self, *runs):
        runs = list(runs)
        agent_loop.run_loop("do it", self.repo, "story-1", run=lambda *a, **kw: runs.pop(0)(), check=lambda cwd: (True, ""), say=lambda *_: None,
                            model_name="haiku", review_mode="none")
        return [r for r in map(json.loads, agent_loop.run_log_lines()) if "round" in r]

    def counts(self, row):
        return tuple(row[k] for k in ("input", "output", "cache_read", "cache_write"))

    def test_the_row_holds_the_tokens_of_this_runs_messages_and_no_cost(self):
        self.say_in_transcript("earlier", 1000, at="2026-01-01T00:00:00Z")
        row = self.loop(self.times_out(("a", 10), ("a", 10), ("b", 20)), lambda: reply("committed", session_id="sid-9"))[0]
        self.assertEqual(("timeout", (30, 32, 34, 36), None), (row["stop"], self.counts(row), row["cost_usd"]))
        self.assertNotIn("usage_unknown", row)
        self.assertEqual(0, row["test_seconds"])
        for test, active, spoken in ((30, 70, True), (20, 100, False), (0, 0, False)):  # a third of the active time speaks
            told = []
            agent_loop.tell_slow_tests({"test_seconds": test, "active_seconds": active}, "story-1", 1, told.append)
            self.assertEqual([spoken], [bool(told)])

    def test_no_message_is_counted_in_both_rows_of_a_resumed_session(self):
        def finishes():  # the CLI reports the resumed run's own usage, while the transcript holds both runs
            self.say_in_transcript("b", 20)
            return {**reply("committed", session_id="sid-9"), "usage": {"input": 20, "output": 21, "cache_read": 22, "cache_write": 23}}

        first, second = self.loop(self.times_out(("a", 10)), finishes)
        self.assertEqual([(10, 11, 12, 13), (20, 21, 22, 23)], [self.counts(first), self.counts(second)])

    def test_every_resumed_timeout_counts_only_its_own_runs_messages(self):
        sizes = [10 * n for n in range(1, agent_loop.TIMEOUT_LIMIT + 1)]
        rows = self.loop(*[self.times_out((f"m{size}", size)) for size in sizes])
        self.assertEqual([(s, s + 1, s + 2, s + 3) for s in sizes], [self.counts(r) for r in rows])

class TestRunLogHistory(unittest.TestCase):
    """A roll keeps one backup, and each new row names the commit that wrote it."""

    def setUp(self):
        self.home = temp_dir(self)
        self.enterContext(mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(self.home)}))
        self.log, self.backup = self.home / "run-log.jsonl", self.home / "run-log.jsonl.1"

    def full(self, name):
        return json.dumps({"story": name, "pad": "x" * failure_log.log_cap(True)}) + "\n"

    def test_a_plain_log_rolls_at_its_own_cap_and_its_replaced_backup_moves_to_backups(self):
        log = self.home / "drain-x.log"
        log.write_text("n" * (failure_log.log_cap() + 1))
        log.with_name("drain-x.log.1").write_text("old")
        agent_loop.roll(log)
        self.assertEqual("n" * (failure_log.log_cap() + 1), log.with_name("drain-x.log.1").read_text())
        self.assertFalse(log.exists())
        [moved] = (self.home / "backups").glob("drain-x.log.*")
        self.assertEqual("old", moved.read_text())

    def test_the_first_roll_moves_the_full_log_to_its_backup(self):
        self.log.write_text(self.full("first"))
        agent_loop.append_run_log({"story": "second"})
        self.assertEqual(self.full("first"), self.backup.read_text())

    def test_a_written_row_is_not_changed(self):
        old = '{"story": "old"}\n'
        self.log.write_text(old)
        agent_loop.append_run_log({"story": "new"})
        self.assertTrue(self.log.read_text().startswith(old))
        self.assertEqual(1, json.loads(self.log.read_text().splitlines()[-1])["v"])  # the new row carries its version, the old one stays without

class TestLoop(unittest.TestCase):
    CHECK_TASK = "Scenario: x\n  Then `grep -c match data.txt` prints 29\n"  # #3359: a count check that states its value

    def setUp(self):
        self.repo = repo_with_validation(self)
        self.home = temp_dir(self)  # the run log goes here, never to the owner's real home
        self.enterContext(mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(self.home), agent_loop.model.SEALED_ENV: "1"}))  # sandbox-exec cannot nest inside a sealed test run

    def loop(self, run, results, **kw):
        checks = iter(results)
        return agent_loop.run_loop("do it", self.repo, "s1", run=run, check=lambda cwd: next(checks), say=lambda *_: None, **kw)

    def repo_run(self, *effects):
        """A git worktree and a Claude Code whose rounds each run one effect on it, then reply."""
        scratch_repo(self.repo)
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "base")
        steps, calls = list(effects), []

        def run(prompt, cwd, **kw):
            calls.append(kw["session"])
            if kw["session"].endswith("-review"):
                return reply("scripts/a.py: no test")
            steps.pop(0)()
            return reply(f"reply {len(calls)}")

        return run, calls

    def nothing(self):
        pass

    def test_two_rounds_in_a_row_that_change_nothing_end_the_story_before_any_check(self):  # #1531
        (self.repo / "half.py").write_text("x = 1\n")  # uncommitted work from an earlier build, left as it is
        run, calls = self.repo_run(self.nothing, self.nothing)
        (self.repo / "half.py").write_text("x = 2\n")
        checks = []
        out = agent_loop.run_loop("do it", self.repo, "s1", run=run, check=lambda cwd: checks.append(cwd) or (False, "a"), say=lambda *_: None)
        self.assertEqual((False, True, True, 2, "reply 2"), (out["done"], out["stuck"], out["idle"], out["rounds"], out["summary"]))
        self.assertIn("rounds 1 and 2 changed nothing", out["reason"])
        self.assertEqual((["s1", "s1"], 1), (calls, len(checks)))  # no third round, and nothing checks the second

    def test_no_reader_is_called_after_the_second_round_that_changed_nothing(self):  # #1531
        run, calls = self.repo_run(self.nothing, self.nothing)
        out = self.loop(run, [(True, "")])
        self.assertTrue(out["idle"])
        self.assertEqual(["s1", "s1-review", "s1"], calls)

    def test_a_changed_safety_file_is_read_even_after_the_fix_round_removes_it(self):  # #1760
        def commits():
            (self.repo / "scripts" / "lib").mkdir()
            (self.repo / "scripts" / "lib" / "placement.py").write_text("x = 1\n")
            git(self.repo, "add", "-A")
            git(self.repo, "commit", "-qm", "work")

        def removes():
            git(self.repo, "rm", "-q", "scripts/lib/placement.py")
            git(self.repo, "commit", "-qm", "undo")

        run, calls = self.repo_run(commits, removes)
        git(self.repo, "update-ref", "refs/remotes/origin/main", "HEAD")
        out = self.loop(run, [(True, ""), (True, "")], review_mode="none")
        self.assertEqual((["s1", "s1-review"] * 2, False), (calls, out["done"]))
        git(self.repo, "update-ref", "-d", "refs/remotes/origin/main")
        self.assertTrue(agent_loop.changes_risky(self.repo))  # git cannot say, so it is read

    def test_a_refusal_from_the_gate_ends_the_loop_with_no_reader_and_a_pass_starts_it(self):  # #1551
        for refused, done, readers, calls in (("Refused: weak.", False, 0, ["s1"]), ("", True, 1, ["s1"])):
            with self.subTest(refused=refused):
                self.setUp()
                run, ran = self.repo_run(lambda: git(self.repo, "commit", "-qm", "work", "--allow-empty"))
                git(self.repo, "update-ref", "refs/remotes/origin/main", "HEAD")
                with mock.patch.object(agent_loop, "review", return_value={"verdict": "pass", "text": "PASS"}) as read:
                    out = self.loop(run, [(True, "")], gate=lambda cwd: refused)
                self.assertEqual((done, refused, readers, calls), (out["done"], out.get("refused", ""), read.call_count, ran))

    def test_a_story_whose_failures_keep_changing_stops_at_the_backstop_and_names_it(self):  # #1513
        self.addCleanup(agent_loop.SPEND.pop, "s1", None)
        costly = {**reply(), "cost_usd": 12.10}  # one round alone can jump straight past the backstop
        agent = Scripted(costly)
        out = self.loop(agent, [(False, "a")])
        self.assertEqual((True, 1), (out["capped"], len(agent.prompts)))
        self.assertEqual("Spend $12.10 (API-price equivalent, not billed) reached the backstop of $12.00, so no further round starts.", out["reason"])  # #1527
        again = self.loop(agent, [])
        self.assertEqual((True, 0, 1), (again["capped"], again["rounds"], len(agent.prompts)))

    def test_one_named_check_failing_with_different_output_in_three_rounds_stops_the_build(self):  # #3359
        scratch_repo(self.repo)
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "base")
        git(self.repo, "update-ref", "refs/remotes/origin/main", "HEAD")
        counts = iter([32, 36, 40])

        def run(prompt, cwd, **kw):
            (self.repo / "data.txt").write_text("match\n" * next(counts))
            return reply("built")

        out = agent_loop.run_loop(self.CHECK_TASK, self.repo, "s1", run=run, check=lambda cwd: (True, ""), say=lambda *_: None, review_mode="none")
        self.assertEqual((False, True, "grep -c match data.txt", 3), (out["done"], out["stuck"], out["check_repeats"], out["rounds"]))
        for n in (32, 36, 40):
            self.assertIn(str(n), out["reason"])

    def test_the_judge_brief_starts_one_reviewer_whose_cost_counts_for_the_story_only_when_it_answers(self):  # #1655
        self.addCleanup(agent_loop.STORY_SLUG.pop, "story-5", None)
        self.addCleanup(agent_loop.SPEND.pop, "story-5", None)
        agent_loop.STORY_SLUG["story-5"] = "o/r"
        failed = Scripted({**reply("", code=1), "cost_usd": 0.4}, reply("never asked"))
        answered = Scripted({**reply("VERDICT: leave\nRECOMMENDED: Split it {here}.\nREASON: It is wide."), "cost_usd": 0.3})
        for run, verdict, spent in ((failed, "none", 0.0), (answered, "findings", 0.3)):
            out = agent_loop.review("Story {5}", self.repo, "story-5", "- stopped", run=run, say=lambda *_: None, brief=settle_stopped.JUDGE_BRIEF, attempts=1)
            self.assertEqual((verdict, 1), (out["verdict"], len(run.prompts)))
            self.assertEqual(spent, agent_loop.logged_spend("story-5", "o/r"))
        self.assertIn("The story:\nStory {5}", run.prompts[0])
        self.assertIn("Why it stopped, oldest first:\n- stopped", run.prompts[0])
        self.assertEqual({"verdict": "leave", "recommended": "Split it {here}.", "reason": "It is wide."}, settle_stopped.parse(out["text"]))

    def reader_turns(self, diff, *replies):
        """The verdict, and the turns each reader attempt got on `diff`."""
        replies, turns = list(replies), []

        def run(prompt, cwd, **kw):
            turns.append(kw["max_turns"])
            return replies.pop(0)

        with mock.patch.object(agent_loop, "branch_diff", return_value=diff):
            out = agent_loop.review("the story", self.repo, "s1", "gate", run=run, say=lambda *_: None)
        return out["verdict"], turns

    def reader_seen(self):
        """A reader that replies PASS, and the prompt and options of its call in `seen`."""
        seen = {}

        def run(prompt, cwd, **kw):
            seen.update(prompt=prompt, **kw)
            return reply("PASS")

        return run, seen

    def test_each_failed_reader_attempt_logs_its_stop_reason_stderr_and_cost_and_counts_against_no_ceiling(self):  # #1489
        self.addCleanup(agent_loop.SPEND.pop, "s1", None)
        agent_loop.SPEND.pop("s1", None)
        failed = {**reply("", code=1), "stop": "api_error", "stderr": "rate limited", "cost_usd": 0.4}
        out = agent_loop.review("the story", self.repo, "s1", "gate", run=Scripted(failed, model.ModelTimeout("too slow", "sid")), say=lambda *_: None)
        first, second = [r for r in agent_loop.run_log_rows() if r["story"] == "s1-review"]
        self.assertEqual((1, "api_error", "rate limited", 0.4), tuple(first[k] for k in ("round", "stop", "stderr_tail", "cost_usd")))
        self.assertEqual((2, "timeout", "too slow"), tuple(second[k] for k in ("round", "stop", "stderr_tail")))
        self.assertEqual(0.0, agent_loop.SPEND.get("s1", 0.0))
        self.assertEqual("too slow", out["text"])

    def test_a_prompt_the_system_refuses_is_the_readers_failure(self):
        full = "diff --git a/scripts/a.py b/scripts/a.py\n+" + "y" * agent_loop.DIFF_LIMIT + "\n+the last line\n"
        run, seen = self.reader_seen()
        with mock.patch.object(agent_loop, "branch_diff", return_value=full):
            agent_loop.review("the story", self.repo, "s1", "gate", run=run, say=lambda *_: None)
            self.assertEqual("Read,Grep,Glob", seen["allowed_tools"])  # the reader never edits
            refused = mock.Mock(side_effect=OSError(7, "Argument list too long"))
            (self.home / "run-log.jsonl").unlink(missing_ok=True)
            out = agent_loop.review("the story", self.repo, "s1", "gate", run=refused, say=lambda *_: None)
        self.assertEqual("none", out["verdict"])
        self.assertIn("Argument list too long", out["text"])

    def test_the_reader_is_never_weaker_than_the_builder_and_the_run_log_names_its_model(self):
        self.assertEqual(["sonnet", "sonnet", "opus"], [agent_loop.reader_for(m) for m in ("haiku", "sonnet", "opus")])
        run = Scripted(reply("built"), reply("PASS"))
        self.loop(run, [(True, "")], model_name="haiku")
        self.assertEqual(["haiku", "sonnet"], run.models)
        rows = agent_loop.run_log_rows()
        self.assertEqual(["sonnet"], [r["model"] for r in rows if r.get("story") == "s1-review"])

    def test_passing_checks_are_listed_and_a_story_naming_none_starts_the_reader_as_before(self):  # #2964
        (self.repo / "data.txt").write_text("nothing here\n")
        cases = (("Scenario: x\n  Then `test -f scripts/validate.sh` exists\n",
                  "`test -f scripts/validate.sh` exits 0, which is what the story wants; the runner already ran it."),
                 ("Scenario: x\n  Then it works\n", None),
                 ("Scenario: x\n  Then `grep -c nomatch data.txt` finds none\n",  # #3690: a passed absence check names its exit code, not just "passes"
                  "`grep -c nomatch data.txt` exits 1, which is what the story wants; the runner already ran it."))
        for task, listed in cases:
            with self.subTest(task=task):
                run, seen = self.reader_seen()
                out = agent_loop.review(task, self.repo, "s1", "gate", run=run, say=lambda *_: None)
                self.assertEqual("pass", out["verdict"])
                (self.assertIn if listed else self.assertNotIn)(listed or "named checks", seen["prompt"])

    def test_a_stated_printed_value_that_differs_fails_the_check_and_a_matching_one_passes(self):  # #3359
        (self.repo / "data.txt").write_text("match\n" * 32)
        self.assertEqual("`grep -c match data.txt` fails:\nprints 32, the story says 29", agent_loop.story_checks(self.CHECK_TASK, self.repo)[0])
        (self.repo / "data.txt").write_text("match\n" * 29)
        self.assertEqual("", agent_loop.story_checks(self.CHECK_TASK, self.repo)[0])
        for command in ("wc -l data.txt", "git grep --no-index -c match data.txt"):  # these print the file name beside the count
            self.assertEqual("", agent_loop.story_checks(f"Scenario: x\n  Then `{command}` prints 29\n", self.repo)[0], command)

    def test_a_diff_adding_test_functions_lists_them_beside_the_storys_tests_line_and_adding_none_adds_no_list(self):  # #3356
        added = "+    def test_one(self):\n+        pass\n+\n+    def test_two(self):\n+        pass\n"
        task = "Tests: change tests/test_a.py, the case: a diff adding two test functions lists both in the brief"
        cases = ((added, "tests/test_a.py::test_one\ntests/test_a.py::test_two"), ("+    x = 1\n", None))
        for added_lines, listed in cases:
            with self.subTest(added_lines=added_lines):
                diff = f"diff --git a/tests/test_a.py b/tests/test_a.py\n--- a/tests/test_a.py\n+++ b/tests/test_a.py\n@@\n{added_lines}"
                run, seen = self.reader_seen()
                with mock.patch.object(agent_loop, "branch_diff", return_value=diff):
                    out = agent_loop.review(task, self.repo, "s1", "gate", run=run, say=lambda *_: None)
                self.assertEqual("pass", out["verdict"])
                if listed:
                    self.assertIn(listed + "\n" + task, seen["prompt"])
                else:
                    self.assertNotIn("new test functions", seen["prompt"])

    def story_commit(self, text):
        """A story's one commit on a branch ahead of origin's default branch."""
        if not (self.repo / ".git").exists():
            scratch_repo(self.repo)
            git(self.repo, "add", "-A")
            git(self.repo, "commit", "-qm", "base")
            git(self.repo, "update-ref", "refs/remotes/origin/main", "HEAD")
        (self.repo / "a.py").write_text(text)
        git(self.repo, "add", "a.py")
        git(self.repo, "commit", "-qm", "work")

    def read(self, *replies, story="s1"):
        """One call of the reader on the worktree: (its verdict, the readers it started)."""
        run = Scripted(*replies)
        out = agent_loop.review("the story", self.repo, story, "gate", run=run, say=lambda *_: None)
        return out["verdict"], len(run.prompts)

    def test_a_findings_verdict_is_never_reused_even_after_a_pass_of_the_same_diff(self):  # #1549
        self.story_commit("x = 1\n")
        self.assertEqual(("findings", 1), self.read(reply("a.py: wrong")))
        self.assertEqual(("findings", 1), self.read(reply("a.py: still wrong")))
        rows = [r for r in agent_loop.run_log_rows() if "review" in r]
        agent_loop.append_run_log({**rows[0], "review": "pass"})
        agent_loop.append_run_log(rows[0])  # the last verdict for this diff is findings
        self.assertEqual(("pass", 1), self.read(reply("PASS")))

    def test_a_worktree_that_lost_its_validate_script_is_not_read_as_done(self):  # #1011
        def deletes(prompt, cwd, **kw):
            (self.repo / "scripts" / "validate.sh").unlink(missing_ok=True)
            return reply("Done.")

        self.assertFalse(agent_loop.run_loop("do it", self.repo, "s1", run=deletes, say=lambda *_: None)["done"])
        out = self.loop(Scripted(reply()), [])  # a repo with no script at the start is reported unverified
        self.assertFalse(out["done"])
        self.assertIn("nothing checked", out["reason"])

    def test_a_refused_call_stops_the_loop_with_its_reason(self):
        out = self.loop(Scripted(model.ModelError("The call was refused. Over its budget.")), [])
        self.assertEqual((False, 0), (out["done"], out["rounds"]))
        self.assertIn("Over its budget", out["reason"])

    def test_each_changed_failure_starts_another_fix_session_on_the_same_worktree(self):
        seen, replies = [], [reply() for _ in range(5)]

        def run(prompt, cwd, **kw):
            seen.append(cwd)
            return replies.pop(0)

        out = self.loop(run, [(False, "a"), (False, "b"), (False, "a"), (False, "c"), (True, "")], review_mode="none")
        self.assertEqual((True, 5, [str(self.repo)] * 5), (out["done"], out["rounds"], seen))

    def test_a_round_with_no_commit_on_the_branch_starts_no_reader_and_returns_to_the_drain(self):
        run, calls = self.repo_run(lambda: (self.repo / "half.py").write_text("x = 1\n"))  # changed and never committed
        git(self.repo, "update-ref", "refs/remotes/origin/main", "HEAD")
        out = self.loop(run, [(True, "")])
        self.assertEqual((True, 1, ["s1"]), (out["done"], out["rounds"], calls))  # done sends it to the drain's landing step
        self.assertIn("no commit on the branch", out["reason"])

    def merge_in_progress(self):
        git(self.repo, "checkout", "-q", "-b", "other")
        (self.repo / "m.py").write_text("y = 1\n")
        git(self.repo, "add", "m.py")
        git(self.repo, "commit", "-q", "-m", "other")
        git(self.repo, "checkout", "-q", "-")
        (self.repo / "b.py").write_text("x = 1\n")
        git(self.repo, "add", "b.py")
        git(self.repo, "commit", "-q", "-m", "story")
        git(self.repo, "merge", "--no-commit", "--no-ff", "other")

    def test_a_builder_with_no_commit_or_an_uncommitted_merge_is_stopped_before_any_validation(self):
        for effect, no_commit, reason in ((self.nothing, True, "reply 1"), (self.merge_in_progress, False, "merge that is not committed")):
            with self.subTest(reason=reason):
                self.setUp()  # each row starts a fresh repo
                run, calls = self.repo_run(effect)
                git(self.repo, "update-ref", "refs/remotes/origin/main", "HEAD")
                checks = []
                out = agent_loop.run_loop("do it", self.repo, "s1", run=run, check=lambda cwd: checks.append(cwd) or (True, ""), say=lambda *_: None)
                self.assertEqual(([], False, True, no_commit, ["s1"]), (checks, out["done"], out["stuck"], out.get("no_commit", False), calls))  # no_commit sends it to the report's reader
                self.assertIn(reason, out["reason"])
                self.assertIn("reply 1", out["reason"])  # the builder's own report

    def test_a_round_with_a_commit_on_the_branch_starts_the_reader_after_one_question_about_a_new_test_function(self):
        def commit(body="x = 1\n", name="tests/test_a.py"):
            def effect():
                (self.repo / name).parent.mkdir(exist_ok=True)
                (self.repo / name).write_text(body)
                git(self.repo, "add", name)
                git(self.repo, "commit", "-qm", "work", "--allow-empty")
            return effect
        add = "def test_new(self):\n    pass\n"
        for name, effects, mode, want, reason in (
                ("an empty diff, yet a commit that could land", (lambda: git(self.repo, "commit", "-qm", "work", "--allow-empty"),), "full", ["s1"], ""),
                ("a kept test function goes to the reader with its reason", (commit(add), self.nothing), "full", ["s1", "s1"], "Its reason: reply 2"),
                ("a folded one is not held", (commit(add), commit()), "full", ["s1", "s1"], ""),
                ("no test function", (commit(name="a.py"),), "full", ["s1"], ""),
                ("no reader", (commit(add),), "none", ["s1"], "")):
            with self.subTest(name):
                self.setUp()
                run, calls = self.repo_run(*effects)
                git(self.repo, "update-ref", "refs/remotes/origin/main", "HEAD")
                with mock.patch.object(agent_loop, "review", return_value={"verdict": "pass", "text": "PASS"}) as read:
                    out = self.loop(run, [(True, "")], review_mode=mode)
                self.assertEqual((True, want, int(mode == "full")), (out["done"], calls, read.call_count))
                if read.called:
                    self.assertIn("The commit messages:\nwork", read.call_args.args[3])  # the reader sees a quoted sweep row
                    self.assertEqual(bool(reason), "Its reason" in read.call_args.args[3])
                    self.assertIn(reason, read.call_args.args[3])

    def test_a_round_that_commits_edits_or_adds_a_file_is_progress_and_resets_the_count(self):
        def commit():
            git(self.repo, "commit", "-qm", "more", "--allow-empty")

        def add():
            (self.repo / "new.py").write_text("x = 1\n")

        def edit_untracked():
            (self.repo / "new.py").write_text("x = 2\n")

        def edit_tracked():
            (self.repo / "scripts" / "validate.sh").write_text("exit 1\n")

        run, calls = self.repo_run(self.nothing, commit, self.nothing, add, self.nothing, edit_untracked, self.nothing, edit_tracked, self.nothing, self.nothing)
        out = self.loop(run, [(False, str(i)) for i in "abcdefghi"], review_mode="none")
        self.assertEqual((True, 10, 10), (out["idle"], out["rounds"], len(calls)))
        self.assertIn("rounds 9 and 10 changed nothing", out["reason"])

    def test_the_same_failing_test_names_twice_in_a_row_stop_the_builder_whatever_the_timestamps_and_line_order(self):
        first = "2026-11-27T01:00:00Z start\nFAIL: test_b (m.T.test_b)\n  line 4\nERROR: test_a (m.T.test_a)\nRan 2 tests in 0.512s"
        second = "ERROR: test_a (m.T.test_a)\n  line 9, another message\nFAIL: test_b (m.T.test_b)\nRan 3 tests in 12.1s"
        run = Scripted(reply(), reply(), reply())
        out = self.loop(run, [(False, first), (False, second), (False, first)], model_name="haiku")
        self.assertEqual((False, True, True, 3), (out["done"], out["stuck"], out["repeated_validation"], out["rounds"]))
        self.assertEqual(["haiku", "haiku", "sonnet"], run.models)  # the repeat starts one more round, a model up
        self.assertIn("Each failing test's whole output block:\nERROR: test_a (m.T.test_a)\n  line 9, another message", run.prompts[2])
        self.assertIn("rounds 2 and 3 failed validation the same way", out["reason"])
        self.assertIn("test_a (m.T.test_a); test_b (m.T.test_b)", out["reason"])
        self.assertNotIn("capped", out)
        out = self.loop(Scripted(reply(), reply(), reply()), [(False, "docs check: bad link in README.md\nFAIL")] * 3)  # a bare FAIL names its cause
        self.assertIn("Repeated: FAIL; cause: docs check: bad link in README.md", out["reason"])
        out = self.loop(Scripted(reply(), reply(), reply()), [(False, first), (False, second), (True, "")], review_mode="none")  # the stronger round passes
        self.assertEqual((True, 3), (out["done"], out["rounds"]))

    def test_output_that_names_no_test_is_compared_by_its_lines_without_timestamps_order_or_gate_progress(self):
        first = (f"{agent_loop.PROGRESS}'refs' passed in 3s ===\n10:01:02 BLOCKED: broken link in docs/a.md\n"
                 "log at /var/folders/ab/T/tmp1x/out after 4.2s\nvalidate: gates took 9s in all, load 3.1")
        second = (f"log at /var/folders/cd/T/tmp9z/out after 11s\n2026-11-27 10:09:59 BLOCKED: broken link in docs/a.md\n"
                  f"{agent_loop.PROGRESS}'docs' started (2 running, 1 waiting) ===")
        out = self.loop(Scripted(reply(), reply(), reply()), [(False, first), (False, second), (False, first)])
        self.assertTrue(out["stuck"])
        self.assertIn("BLOCKED: broken link in docs/a.md", out["reason"])

    def test_failures_compare_by_what_failed_and_not_by_timing_progress_or_cut_lines(self):
        long, progress = "x" * agent_loop.TAIL_CHARS, f"\n{agent_loop.PROGRESS}'docs' passed in 3s ==="
        body = "\n".join(f"line {i} " + "x" * 200 for i in range(agent_loop.TAIL_LINES))
        node, py = "not ok 1 - widths\n  error: 'bad at %s'", "FAIL: test_a (m.T.test_a)\n  File \"m.py\", line %d\nAssertionError: %s != 1\n\nRan 1 test"
        same = (("FAILED t.py::test_a - boom", "FAILED t.py::test_a - another"), (node % "0x1f in /tmp/a1", node % "0x2e in /tmp/b2"), (py % (4, 2), py % (9, 2)), (body + "\nafter 1s", body + "\nafter 12.5s" + progress * 3))
        differ = ((node % "320px", node % "768px"), (py % (4, 2), py % (4, 3)), ("FAIL: test_a (m.T.test_a)", "FAIL: test_b (m.T.test_b)"), ("FAILED t.py::test_a - boom", "FAILED t.py::test_b - boom"),
                  ("line 4: boom", "line 9: boom"), ("boom " + long, "bang " + long))
        for first, second in same:
            self.assertEqual(agent_loop.failure_key(first), agent_loop.failure_key(second))
        for first, second in differ:
            self.assertNotEqual(agent_loop.failure_key(first), agent_loop.failure_key(second))

    def test_a_failing_test_named_above_the_tail_still_counts_as_a_change(self):
        z = "FAIL: test_z (m.T.test_z)\n" + "x\n" * agent_loop.TAIL_LINES
        first, second = agent_loop.gate_tail("FAIL: test_a (m.T.test_a)\n" + z), agent_loop.gate_tail(z)
        self.assertNotEqual(first, second)
        self.assertTrue(first.startswith("FAIL: test_a (m.T.test_a)\n"))  # the brief names the failing test above the tail
        err = agent_loop.gate_tail("ERROR: test_q (m.T.test_q)\n----\nTraceback\nValueError: boom\n" + "x\n" * agent_loop.TAIL_LINES)
        self.assertIn("ValueError: boom", err)
        for node in ("not ok 7 - adds up\n  ---\n  error: 'boom'\n  ...\n", "✖ adds up (1.2ms)\n  AssertionError: boom\n"):
            named = agent_loop.gate_tail(node + "ok 8 - fine\n" * 300)
            self.assertTrue(named.startswith(node.splitlines()[0]) and "boom" in named)
        lint = "✖ 3 problems (3 errors, 0 warnings)\n" + "x\n" * agent_loop.TAIL_LINES
        self.assertEqual(agent_loop.gate_tail(lint), "x\n" * (agent_loop.TAIL_LINES - 1) + "x")
        out = self.loop(Scripted(reply(), reply(), reply()), [(False, first), (False, second), (True, "")], review_mode="none")
        self.assertEqual((True, 3), (out["done"], out["rounds"]))

    def test_the_model_follows_the_size_and_only_a_design_label_takes_the_largest(self):
        cases = (
            # size, labels, files, priority, model, reason
            ("XS", (), ("docs/RULES.md", "tests/test_cmd_status.py",
                        "scripts/lib/cmd_status.py"), "P2",
             "haiku", "size XS with no risky path"),
            ("S", (), (), "", "haiku", "size S with no risky path"),
            ("M", (), (), "", "sonnet", "size M"),
            ("L", (), (), "", "sonnet", "size L"),
            ("S", (), ("scripts/lib/agent_loop.py",), "", "sonnet", "its Files area touches scripts/lib/agent_loop.py"),
            ("S", (), (), "P0", "haiku", "size S with no risky path"),
            ("S", (), ("scripts/lib/cmd_land.py",), "P0", "sonnet",
             "its Files area touches scripts/lib/cmd_land.py"),
            ("M", ({"name": "design"},), (), "", "opus", "labeled design"),
            ("XS", ({"name": "security"},), ("docs/RULES.md",), "P2", "sonnet", "labeled security"),
            ("S", ({"name": "security"},), ("docs/RULES.md",), "P2", "sonnet", "labeled security"),
            ("S", ({"name": "security"}, {"name": "design"}), (), "", "opus", "labeled design"),
            ("S", ({"name": "program"},), ("docs/RULES.md",), "P2", "haiku",
             "size S with no risky path"),
        )
        for size, labels, files, priority, model_name, reason in cases:
            with self.subTest(size=size, labels=labels, files=files, priority=priority):
                self.assertEqual((model_name, reason), agent_loop.route(size, labels, files, priority))
        self.assertEqual(("sonnet", "a rewrite"), agent_loop.route("XS", ({"name": "design"},), rewrite=True))

    def test_only_medium_or_larger_design_security_or_risky_stories_get_a_fresh_reader(self):
        self.assertEqual("none", agent_loop.review_mode("S", files=["docs/RULES.md"], priority="P2"))
        self.assertEqual("full", agent_loop.review_mode("S", files=["scripts/hooks/gh_guard.py"], priority="P2"))
        self.assertEqual("none", agent_loop.review_mode("S", priority="P0"))
        self.assertEqual("full", agent_loop.review_mode("M", files=["docs/RULES.md"], priority="P2"))
        for label in ("design", "security"):
            self.assertEqual("full", agent_loop.review_mode("XS", labels=[{"name": label}], priority="P2"))
        self.assertEqual("none", agent_loop.review_mode("S", files=["skills/x/policy.py"], priority="P2"))

    def test_a_named_risky_path_is_risky_and_a_look_alike_is_not(self):
        for path in ("scripts/lib/cmd_land.py", "scripts/lib/land_gate.py", "scripts/lib/cmd_drain.py", "scripts/lib/drain_io.py", "scripts/lib/drain_story.py", "scripts/lib/agent_loop.py", "scripts/lib/log_action.py", "skills/backlog/scripts/complete_story.py", "skills/backlog/scripts/live_check.py",
                     "scripts/lib/claims.py", "scripts/lib/story_state.py", "scripts/lib/land_steps.py",
                     "core/hooks/guard.py", "scripts/hooks/gh_guard.py", "scripts/lib/policy.py", "scripts/lib/main_checkout.py", "scripts/lib/placement.py", "scripts/lib/placement_gate.py",
                     "scripts/lib/repo_gates.py", "scripts/lib/repo_state.py", "scripts/lib/gh_budget.py",
                     "scripts/validate.sh", "scripts/smoke_runner.py", "scripts/lib/smoke_runner.py", "scripts/lib/validate_gates.py", "scripts/lib/validated.py",
                     "scripts/lib/reference_check.py", "core/templates/project/scripts/docs_check.py", "skills/audit/scripts/portability.py", "scripts/lib/repo_name_guard.py",
                     "scripts/lib/cmd_fleet.py", "scripts/lib/backlog_setup.py", "scripts/lib/cmd_install.py", "scripts/lib/failure_log.py", "scripts/lib/run_lock.py",
                     "scripts/lib/cmd_repo.py", "scripts/lib/maintain.py", "scripts/lib/maintain_state.py", "scripts/lib/storage.py", "scripts/lib/board_mirror.py", "skills/backlog/scripts/batch_project.py"):
            with self.subTest(path=path):
                self.assertEqual([path], agent_loop.risky_paths([path]))
        self.assertEqual([], agent_loop.risky_paths(["skills/x/policy.py"]))

    def test_a_small_story_moves_up_one_level_after_a_second_failed_validation(self):
        run = Scripted(reply(), reply(), reply(), reply("PASS"))
        out = self.loop(run, [(False, "a"), (False, "b"), (True, "")], model_name="haiku")
        self.assertTrue(out["done"])
        self.assertEqual(["haiku", "haiku", "sonnet", "sonnet"], run.models)  # three builder rounds, then the Sonnet reader

    def test_the_ladder_stops_at_the_largest_model(self):
        self.assertEqual(("sonnet", "opus", "opus"), (agent_loop.escalate("haiku", 2), agent_loop.escalate("sonnet", 2), agent_loop.escalate("opus", 5)))
        self.assertEqual("haiku", agent_loop.escalate("haiku", 1))

    def test_a_finding_sends_the_story_back_once_with_the_finding_and_the_reader_reads_again(self):
        real = agent_loop.gitfiles.out
        head = lambda repo, *args, **kw: "held1\n" if args[:1] == ("rev-parse",) else real(repo, *args, **kw)  # the test's repo has no commit
        real_run = agent_loop.gitfiles.run
        scratch_repo(self.repo)
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "base")
        expected, rounds = [], []

        def worked(scripted):  # each builder round changes the worktree, so none is idle
            def run(prompt, cwd, **kw):
                if not kw["session"].endswith("-review"):
                    rounds.append(1)
                    (self.repo / f"w{len(rounds)}.py").write_text("x = 1\n")
                return scripted(prompt, cwd, **kw)
            run.prompts, run.resumes = scripted.prompts, scripted.resumes
            return run
        # a rebase leaves the held commit out of HEAD's history: a whole read. A failed named check is no reader's finding: the first reader reads whole
        for check, ancestor, short in ((False, 0, True), (False, 1, False), (True, 0, False)):
            finding = "`test -f ok.txt` fails" if check else "scripts/a.py: no test"
            run = worked(Scripted(reply("built"), reply("fixed"), reply("PASS")) if check else Scripted(reply("built"), reply(finding), reply("fixed"), reply("PASS")))
            held = lambda repo, *args, **kw: subprocess.CompletedProcess([], ancestor) if args[:1] == ("merge-base",) else real_run(repo, *args, **kw)  # "held1" is not a real commit
            failed = iter((finding,) if check else ())
            with self.subTest(check=check, ancestor=ancestor), mock.patch.object(agent_loop, "branch_diff", return_value=f"THE-DIFF{int(check)}{ancestor}") as diff, \
                    mock.patch.object(agent_loop.gitfiles, "out", head), mock.patch.object(agent_loop.gitfiles, "run", held), \
                    mock.patch.object(agent_loop, "changes_risky", return_value=True), mock.patch.object(agent_loop, "story_checks", side_effect=lambda *a: (next(failed, ""), "")) as checks:
                out = self.loop(run, [(True, ""), (True, "")])
                self.assertEqual(2, checks.call_count)  # once per read, never again inside the reader
                self.assertEqual((True, 2), (out["done"], out["rounds"]))
                self.assertEqual(3 if check else 4, len(run.prompts))
                self.assertEqual(short, "do it" not in run.prompts[-1])  # the short second read gets the finding and the fix's diff, not the story
                self.assertIn(finding, run.prompts[-1]) if short else self.assertIn("do it", run.prompts[-1])
                self.assertEqual("held1" if short else "", diff.call_args_list[-1].kwargs.get("since", ""))
                for text in ("do it", "THE-DIFF", finding):
                    self.assertIn(text, run.prompts[-2])  # the fix session gets the story, the diff and the finding
                self.assertNotIn("held", out)
                self.assertEqual("", run.resumes[-2])  # a new session, never the builder's resumed one
                self.assertIn("one commit", run.prompts[-2])
            expected += [("s1", "findings", finding), ("s1", "pass", "")]  # a failed check is held before any reader and logs its finding
        rows = [r for r in agent_loop.run_log_rows() if "review" in r]
        self.assertEqual(expected, [(r["story"], r["review"], r["findings"]) for r in rows])

    def test_a_second_findings_verdict_holds_the_story_in_any_wording_and_the_comment_names_both(self):
        for second in ("scripts/a.py: no test", "scripts/b.py: still wrong"):
            with self.subTest(second=second):
                run = Scripted(reply("built"), reply("scripts/a.py: no test"), reply("fixed"), reply(second))
                out = self.loop(run, [(True, ""), (True, "")])
                self.assertEqual((False, True, True, 2, 4), (out["done"], out["stuck"], out["split"], out["rounds"], len(run.prompts)))  # no third fix session: it splits instead
                self.assertEqual((second, "scripts/a.py: no test"), (out["held"], out["earlier"]))
                self.assertIn("a second time, so nothing is pushed", out["reason"])
                comment = drain_story.held_comment(self.repo, out["held"], out["earlier"])
                self.assertIn("Earlier finding:\nscripts/a.py: no test", comment)
                self.assertEqual(second, comment.partition(drain_io.FINDING)[2])  # the next build reads back only the latest

    def test_a_failed_validation_between_findings_changes_which_findings_hold_the_story(self):
        for name, replies, checks, done, held in (
                ("second finding after a failed gate", ("built", "scripts/a.py: no test", "fixed", "fixed again", "scripts/b.py: wrong"), [(True, ""), (False, "gate"), (True, "")], False, "scripts/b.py: wrong"),
                ("same gate failure either side of a finding", ("built", "fixed", "scripts/a.py: no test", "fixed", "fixed again", "PASS"), [(False, "gate"), (True, ""), (False, "gate"), (True, "")], True, None)):
            with self.subTest(name):
                out = self.loop(Scripted(*map(reply, replies)), checks)
                self.assertEqual((done, held), (out["done"], out.get("held")))

    def test_only_a_pass_in_the_verdict_field_passes_whatever_the_prose_says(self):
        glued = "I checked it against the existing code.PASS"
        for text, answer, verdict, said in (
                (glued, {"verdict": "pass"}, "pass", glued),
                ("", {"verdict": "pass"}, "pass", "The reader answered pass and listed nothing."),
                ("a.py returns Status.PASS", {"verdict": "findings", "findings": "a.py: wrong"}, "findings", "a.py: wrong"),
                ("PASS", {"verdict": "findings"}, "findings", "PASS"),
                ("PASS", None, "findings", "PASS"),
                ("The log line says PASS before the check runs.", {}, "findings", "The log line says PASS before the check runs.")):
            with self.subTest(text=text, answer=answer):
                seen = {}
                run = lambda prompt, cwd, **kw: seen.update(kw) or {**reply(), "text": text, "structured": answer}
                out = agent_loop.review("the story", self.repo, "s1", "gate", run=run, say=lambda *_: None)
                self.assertEqual({"verdict": verdict, "text": said}, out)
                self.assertEqual(agent_loop.VERDICT_SCHEMA, seen["schema"])

    def test_a_verdict_word_is_read_off_the_first_line_or_after_one_progress_note(self):
        for text, word in (("VERDICT: nothing", "verdict nothing"), ("Still reading.\n**VERDICT: nothing**", "verdict nothing"),
                           ("Still reading.\nVERDICT: nothing to add", ""), ("One.\nTwo.\nVERDICT: nothing", "")):
            with self.subTest(text=text):
                self.assertEqual(word, agent_loop.verdict_line(text, "verdict nothing")[0])

    def test_a_reader_is_asked_twice_and_only_a_second_failure_holds_the_story_unpushed(self):
        for name, replies, done in (("fails once", (reply("built"), model.ModelError("no reader"), reply("PASS")), True),
                                    ("gives no verdict twice", (reply("built"), reply(""), reply("PASS", code=1)), False)):
            with self.subTest(name):
                run = Scripted(*replies)
                out = self.loop(run, [(True, "")])
                self.assertEqual((done, 3), (out["done"], len(run.prompts)))
                if not done:
                    self.assertIn("nothing is pushed", out["reason"])
                    self.assertEqual("claude exited 1 in attempt 2.", out["reader_failed"])
                    self.assertNotIn("held", out)

    def test_the_turns_each_reader_attempt_gets_follow_its_stop_and_the_diff_size(self):
        turns, capped = agent_loop.READER_TURNS, {**reply("", code=1), "stop": "max_turns"}
        cut, whole = "y" * (agent_loop.DIFF_LIMIT + 1), "y" * agent_loop.DIFF_LIMIT
        cases = (
            ("turn-cap stop", "", (capped, reply("PASS")), [turns, 2 * turns]),
            ("another failure", "", ({**reply("", code=1), "stop": "error_during_execution"}, reply("PASS")), [turns, turns]),
            ("cut diff", cut, (read_whole(),), [2 * turns]),
            ("diff within the limit", whole, (reply("PASS"),), [turns]),
            ("cut diff stopped on the cap", cut, (capped, read_whole()), [2 * turns, 4 * turns]),
        )
        for name, diff, replies, expected in cases:
            with self.subTest(name):
                (self.home / "run-log.jsonl").unlink(missing_ok=True)  # an earlier row's pass on the same diff would be reused
                verdict, got = self.reader_turns(diff, *replies)
                self.assertEqual("pass", verdict)
                self.assertEqual(expected, got)

    def test_a_diff_too_large_to_read_whole_is_a_file_and_any_unread_file_holds_the_story(self):
        big = ("diff --git a/a.py b/a.py\n+" + "y" * agent_loop.DIFF_LIMIT + "\n"
               "diff --git a/data.json b/data.json\n+{}\n"
               "diff --git a/.hidden/data.json b/.hidden/data.json\n+{}\n"
               "diff --git a/hooks/data.json b/hooks/data.json\n+{}\n"
               "diff --git a/package.json b/package.json\n+{}\n"
               "diff --git a/index.html b/index.html\n+<p>x</p>\n")
        seen = {}

        def run(prompt, cwd, **kw):
            path = re.search(r"the file (\S+story\.diff)", prompt)[1]
            seen.update(prompt=prompt, text=open(path).read())
            return answers.pop(0)

        cases = (("none unread", {"unread": "none"}, "pass"), ("a file unread", {"unread": "a.py"}, "findings"), ("no answer", {}, "findings"),
                 ("a data file in the diff", {"unread": "data.json"}, "pass"), ("html", {"unread": "index.html"}, "findings"),
                 ("package.json", {"unread": "package.json"}, "findings"), ("a dot folder", {"unread": ".hidden/data.json"}, "findings"),
                 ("a hooks folder", {"unread": "hooks/data.json"}, "findings"), ("a name not in the diff", {"unread": "missing.json"}, "findings"))
        for name, answer, verdict in cases:
            with self.subTest(name):
                (self.home / "run-log.jsonl").unlink(missing_ok=True)
                answers = [{**reply("PASS"), "structured": {"verdict": "pass", **answer}}]
                with mock.patch.object(agent_loop, "branch_diff", return_value=big):
                    out = agent_loop.review("the story", self.repo, "s1", "gate", run=run, say=lambda *_: None)
                self.assertEqual(verdict, out["verdict"])
                self.assertEqual(big, seen["text"])
                self.assertNotIn("yyyy", seen["prompt"])

    def test_a_build_the_reader_failed_on_steps_no_later_build_up(self):
        self.loop(Scripted(reply(), reply(), reply(), reply(code=1), reply(code=1)), [(False, "a"), (False, "b"), (True, "")], model_name="haiku")
        self.assertEqual("haiku", agent_loop.restart_model("s1", "haiku"))

    def test_the_reader_can_read_and_search_but_not_edit_and_gets_at_least_ten_turns(self):
        """A one-turn reader with no tool call held for a helper it could not look up."""
        run, seen = self.reader_seen()
        agent_loop.review("the story", self.repo, "s1", "gate", run=run, say=lambda *_: None)
        self.assertGreaterEqual(seen["max_turns"], 10)
        for tool in ("Read", "Grep", "Glob"):
            self.assertIn(tool, seen["allowed_tools"])
        self.assertNotIn("Edit", seen["allowed_tools"])
        folder = self.repo / "images"
        (folder / "shots").mkdir(parents=True)
        (folder / "shots" / "a.png").write_bytes(b"png")
        with mock.patch.object(agent_loop, "image_folder", return_value=folder), mock.patch.object(agent_loop, "branch_diff", return_value="diff"):
            agent_loop.review("the story", self.repo, "s1", "gate", run=run, say=lambda *_: None, brief=agent_loop.REVIEW_BRIEF)
            for text in (seen["prompt"], agent_loop.story_and_diff("task", self.repo)):  # the reader and both fix briefs name the folder and the image
                self.assertIn(str(folder / "shots" / "a.png"), text)
            whole = folder.with_name(agent_loop.OUTPUT_FILE)
            whole.write_text("the whole output")
            agent_loop.review("the story", self.repo, "s1", "gate", run=run, say=lambda *_: None, brief=agent_loop.REREAD_BRIEF, earlier="x", undone="x")  # undone skips the reuse of the first read
            for text in (seen["prompt"], agent_loop.story_and_diff("task", self.repo)):  # the re-reader and the fix brief name the whole validation output too
                self.assertIn(str(whole), text)
            tree = "t" * 40
            with mock.patch.object(agent_loop.gitfiles, "out", return_value=tree), mock.patch.object(agent_loop.validated, "working_tree", return_value=tree), \
                    mock.patch.object(agent_loop.validated, "recorded_pass", return_value={"output": "ok", "time": "now"}):
                quiet(agent_loop.validate_code, self.repo)  # a reused pass clears the kept images
            whole.unlink()  # a reused pass keeps the earlier output file, which is the same tree's
            self.assertEqual("", agent_loop.images_note(self.repo))

    def test_a_failing_named_check_holds_the_story_with_no_reader_started(self):
        task = "Scenario: x\n  Then `test -f ok.txt` exists\n"
        run = mock.Mock()
        out = agent_loop.review(task, self.repo, "s1", "gate", run=run, say=lambda *_: None)
        self.assertEqual("findings", out["verdict"])
        self.assertIn("`test -f ok.txt` fails", out["text"])
        run.assert_not_called()
        self.assertEqual(["findings"], [r["review"] for r in agent_loop.run_log_rows() if r.get("story") == "s1"])

    def test_named_checks_run_without_a_shell_and_only_status_checks_hold(self):
        marker = self.repo / "pwned"
        subprocess.run(["git", "init", "-q"], cwd=self.repo, check=True)
        subprocess.run(["git", "add", "scripts/validate.sh"], cwd=self.repo, check=True)
        cases = ((f"Then `test -f nope.txt; touch {marker}` exists", "findings", False),  # an operator: not run, left to the reader
                 ("Then `git grep -O x` finds none", "pass", False),  # a pager option runs a program: not run
                 ("Then `git grep -nO x` finds none", "pass", False),
                 ("Then `git grep --open-files-in-pager=touch\\ pwned x` finds none", "pass", False),
                 ("Then `git grep -q exit -- scripts/validate.sh` finds it", "pass", True),
                 ("Then `git grep -q zzz-absent -- scripts/validate.sh` finds it", "findings", True),
                 ("Then `git grep -q x -- -O` finds it", "findings", True),  # after the separator -O is a path
                 ("Then `git grep -O x -- scripts` finds none", "pass", False),
                 ("Then `test -f nope.txt` exists", "findings", True),
                 ("Then `grep -c zzz-absent scripts/validate.sh` finds no match", "pass", True),
                 ("Then `grep -c exit scripts/validate.sh` finds no match", "findings", True),  # an absence check that finds a match fails
                 ("Then `wc -l scripts/validate.sh` counts lines", "pass", True))
        for line, verdict, ran in cases:
            with self.subTest(line=line):
                run, seen = self.reader_seen()
                out = agent_loop.review(f"Scenario: x\n  {line}\n", self.repo, "s1", "gate", run=run, say=lambda *_: None)
                self.assertFalse(marker.exists())
                if not ran:
                    self.assertEqual("pass", out["verdict"])
                    self.assertIn("not run", seen["prompt"])
                else:
                    self.assertEqual(verdict, out["verdict"])
                    if verdict == "pass" and "wc" in line:
                        self.assertIn("evidence only", seen["prompt"])
        with mock.patch.object(agent_loop.model, "sealed", wraps=agent_loop.model.sealed) as sealed:
            agent_loop.run_named_checks(self.repo, [("test -f nope.txt", 0, None)])
        sealed.assert_called_once()


    def test_a_check_line_is_judged_by_its_words_outside_the_backticks(self):
        for line, code, value in (('And `grep -c "log could not be read" f.py` finds one match', 0, None), ('And `grep -c "phrase" f.py` finds no match', 1, None),
                                  ('Then `grep -c "^## Upward imports" docs/SYSTEM-MAP.md` prints 0', 1, "0"), ('Then `grep -c "x" f.py` count is 0', 1, "0"),
                                  ('Then `grep -c "x" f.py` exits 0', 0, None), ('Then `grep -c "x" f.py` exit code is 0', 0, None), ('Then `grep -c "x" f.py` returns 0', 0, None),
                                  ('Then `grep -c "x" f.py` prints 10', 0, "10"), ('Then `grep -c "x" f.py` count is 100', 0, "100"), ('Then `wc -l f.py` count is 0', None, "0"),
                                  ('Then `grep -c "x" f.py` shows the AI is told never to open it', 0, None), ('Then `grep -c "x" f.py` finds nothing', 1, None)):
            self.assertEqual([(line.split("`")[1], code, value)], agent_loop.named_checks(line))

    def test_a_story_with_no_reader_is_held_by_a_failing_check_and_lands_when_they_pass(self):
        for line, done in (("Then `grep -c exit scripts/validate.sh` finds no match", False), ("Then `grep -c zzz-absent scripts/validate.sh` finds no match", True)):
            with self.subTest(line=line):
                run = mock.Mock()
                with mock.patch.object(agent_loop, "changes_risky", return_value=False):
                    out = agent_loop.after_pass(f"Scenario: x\n  {line}\n", str(self.repo), "s1", "gate", run, lambda *_: None, "haiku", "none", "1",
                                                None, "", {})
                self.assertEqual(done, out.get("done", False))
                self.assertEqual(done, "finding" not in out)
                if not done:
                    self.assertIn("`grep -c exit scripts/validate.sh` fails", out["finding"])
                run.assert_not_called()

    def test_a_rebuild_with_an_unchanged_diff_reuses_the_pass_and_logs_the_reuse(self):
        self.story_commit("x = 1\n")
        first = Scripted(reply("built"), reply("PASS"))
        self.loop(first, [(True, "")])
        git(self.repo, "checkout", "-qb", "moved", "origin/main")  # the default branch moves on, as before a rebase conflict
        (self.repo / "a.py").write_text("x = 2\n")
        git(self.repo, "add", "a.py")
        git(self.repo, "commit", "-qm", "theirs")
        git(self.repo, "update-ref", "refs/remotes/origin/main", "HEAD")
        git(self.repo, "checkout", "-q", "-")
        again = Scripted(reply("nothing to add"))
        out = self.loop(again, [(True, "")])
        self.assertEqual((True, 1), (out["done"], len(again.prompts)))  # the builder only
        reviews = [r for r in agent_loop.run_log_rows() if "review" in r]
        self.assertEqual([("pass", False), ("pass", True)], [(r["review"], r.get("reused", False)) for r in reviews])
        self.assertEqual(reviews[0]["diff"], reviews[1]["diff"])

    def test_a_changed_diff_starts_a_fresh_reader_whose_verdict_decides(self):
        self.story_commit("x = 1\n")
        self.assertEqual(("pass", 1), self.read(reply("PASS")))
        self.story_commit("x = 2\n")
        self.assertEqual(("findings", 1), self.read(reply("a.py: wrong")))

    def test_a_change_past_the_cut_of_a_long_diff_starts_a_fresh_reader(self):
        long = "y" * agent_loop.DIFF_LIMIT + "\n"
        self.story_commit(long + "x = 1\n")
        self.assertEqual(("pass", 1), self.read(read_whole()))
        self.story_commit(long + "x = 2\n")
        self.assertEqual(("pass", 1), self.read(read_whole()))

    def test_a_pass_is_not_reused_for_another_story_or_another_repos_story_of_the_same_number(self):
        self.story_commit("x = 1\n")
        self.addCleanup(agent_loop.STORY_SLUG.pop, "s1", None)
        agent_loop.STORY_SLUG["s1"] = "o/one"
        self.assertEqual(("pass", 1), self.read(reply("PASS")))
        self.assertEqual(("pass", 1), self.read(reply("PASS"), story="s2"))
        agent_loop.STORY_SLUG["s1"] = "o/two"
        self.assertEqual(("pass", 1), self.read(reply("PASS")))
        self.assertEqual(("pass", 0), self.read())

    def test_a_restart_after_three_rounds_starts_the_next_build_one_level_up(self):
        run = Scripted(reply("built"), reply("fixed"), reply("again"), reply("once more"), reply("last"))
        out = self.loop(run, [(False, "a"), (False, "b"), (False, "c"), (False, "c"), (False, "c")], model_name="haiku")
        self.assertFalse(out["done"])
        self.assertEqual(["haiku", "haiku", "sonnet"], run.models[:3])
        self.assertEqual("sonnet", agent_loop.restart_model("s1", "haiku"))

    def test_a_restart_steps_up_only_after_three_rounds_of_the_same_story_and_repo(self):
        three = [{"story": "story-7", "round": r} for r in (1, 2, 3, 1)] + [{"story": "story-7", "round": 1, "resumed": True}, {"story": "story-7", "review": "none"}]
        cases = (("a reader failure keeps the step the build earned", three, "story-7", None, "sonnet"),
                 ("a build that stopped before its third round", [{"story": "story-7", "round": r, "model": "haiku"} for r in (1, 2, 1)], "story-7", None, "haiku"),
                 ("another story", [{"story": "story-7", "round": r} for r in (1, 2, 3)], "story-8", None, "haiku"),
                 ("another repo", [{"story": "story-12", "round": r, "slug": "o/a"} for r in (1, 2, 3)], "story-12", "o/b", "haiku"),
                 ("the same repo", [{"story": "story-12", "round": r, "slug": "o/a"} for r in (1, 2, 3)], "story-12", "o/a", "sonnet"))
        for name, rows, story, slug, expected in cases:
            with self.subTest(name):
                (self.home / "run-log.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
                with mock.patch.dict(agent_loop.STORY_SLUG, {story: slug} if slug else {}):
                    self.assertEqual(expected, agent_loop.restart_model(story, "haiku"))

    def test_a_builder_that_landed_and_removed_its_worktree_ends_the_loop_without_validation(self):
        def lands(prompt, cwd, **kw):
            shutil.rmtree(self.repo)  # the landed story's worktree is gone
            return reply("Landed.")

        out = agent_loop.run_loop("do it", self.repo, "s1", run=lands, say=lambda *_: None)  # the default check, which needs a command
        self.assertEqual((True, 1, "Landed."), (out["done"], out["rounds"], out["summary"]))
        self.assertEqual((False, agent_loop.NO_VALIDATION), agent_loop.validate(self.repo))

    def test_a_larger_story_gets_more_turns_per_round(self):
        for size, want, rewrite in (("S", agent_loop.BUILD_TURNS, False), ("M", 45, False), ("L", 60, False), ("XL", 90, False), ("S", 90, True), ("XL", 90, True)):
            seen = {}

            def run(prompt, cwd, **kw):
                if not kw["session"].endswith("-review"):
                    seen.setdefault("max_turns", kw["max_turns"])
                seen.setdefault("timeouts", set()).add(kw.get("timeout"))
                return reply("PASS") if kw["session"].endswith("-review") else reply()

            with self.subTest(size=size):
                task = f"Priority: P1. Size: {size}. Work type: Story."
                agent_loop.run_loop(task, self.repo, "s1",
                                    run=run, check=lambda cwd: (True, ""), say=lambda *_: None, rewrite=rewrite)
                self.assertEqual(want, seen["max_turns"])
                self.assertEqual({2700 if rewrite else None}, seen["timeouts"])

    def test_a_large_story_is_planned_and_the_plan_read_before_any_code_and_a_small_one_is_not(self):
        calls, posted = [], []

        def loop(size, *replies, story="s1"):
            calls.clear()
            queue = list(replies)

            def run(prompt, cwd, **kw):
                calls.append((prompt, kw["session"], kw.get("allowed_tools")))
                return queue.pop(0)

            return agent_loop.run_loop(f"Size: {size}.", self.repo, story, run=run, check=lambda cwd: (True, ""), say=lambda *_: None, post=posted.append)

        built = loop("L", reply("THE PLAN"), reply("a missed scenario"), reply(), reply("PASS"))
        self.assertEqual((True, 20), (built["done"], built["tokens"]))  # the plan call's tokens count with the round's
        read_only = agent_loop.READER_TOOLS
        self.assertEqual([("s1", read_only), ("s1-review", read_only), ("s1", None), ("s1-review", read_only)], [c[1:] for c in calls])
        self.assertIn("THE PLAN", calls[1][0])
        for part in ("THE PLAN", "a missed scenario"):
            self.assertIn(part, calls[2][0])
        self.assertIn("THE PLAN", posted[0])
        self.assertIn("a missed scenario", posted[1])
        self.assertTrue(loop("L", reply(), reply("PASS"))["done"])
        self.assertEqual("Size: L.", calls[0][0], "a story whose plan was read is not planned again")
        failed = reply("", code=1)
        self.assertIn("reader_failed", loop("XL", reply("THE PLAN"), failed, failed, story="s2"))
        self.assertEqual(3, len(calls), "an unread plan starts no build")
        for size in ("XS", "S", "M"):
            self.assertTrue(loop(size, reply(), reply("PASS"))["done"])
            self.assertEqual(f"Size: {size}.", calls[0][0])
        (self.repo / "built.py").write_text("")
        scratch_repo(self.repo, branch="story/3")
        (self.repo / "more.py").write_text("")
        self.assertTrue(loop("L", reply(), reply("PASS"), story="s3")["done"])
        self.assertEqual("Size: L.", calls[0][0], "a worktree that already holds code is not planned")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "base")
        git(self.repo, "update-ref", "refs/remotes/origin/main", "HEAD")
        count = []

        def commit_each(prompt, cwd, **kw):
            if kw["session"] == "s4-review":
                return reply("PASS")
            if kw.get("allowed_tools"):
                return reply("Commit 1: a\nCommit 2: b")
            git(self.repo, "commit", "-qm", "work", "--allow-empty")
            count.append((prompt, kw["session"], kw["resume"]))
            return reply()

        with mock.patch.object(agent_loop, "review", return_value={"verdict": "pass", "text": "PASS"}) as read:
            two = agent_loop.run_loop("Size: L.", self.repo, "s4", run=commit_each, check=lambda cwd: (True, ""), say=lambda *_: None)
        self.assertEqual((True, 2, 2), (two["done"], two["rounds"], read.call_count), "one plan read, then one read after the last planned commit")
        self.assertRegex(count[1][0], r"The commits so far:\n\w+ work")
        self.assertEqual("", count[1][2], "each planned commit starts a fresh session")

