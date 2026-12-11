"""The agent loop: scripts/lib/agent_loop.py, driven by a scripted Claude Code and a scripted validation."""

import functools
import json
import os
import shlex
import shutil
import signal
import subprocess
import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock
from zoneinfo import ZoneInfo

from _support import REPO_ROOT, git, quiet, scratch_repo, temp_dir  # noqa: E402

sys.path.insert(0, str(REPO_ROOT / "scripts"))
from lib import agent_loop, bug_speed, cmd_status, drain_io, drain_story, health_machine, model, placement, settle_stopped, standard  # noqa: E402


def reply(text="done", code=0, tokens=10, session_id="c1"):
    answer = {"structured": {"verdict": "pass"}} if text == "PASS" else {}  # a reader's pass is a field of its reply, not its text
    return {"code": code, "text": text, "tokens": tokens, "session_id": session_id, **answer}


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


class TestValidateOnce(unittest.TestCase):
    """The runner's pass is recorded so land never repeats it."""

    def setUp(self):
        self.repo = temp_dir(self)
        (self.repo / "scripts").mkdir()
        self.script = self.repo / "scripts" / "validate.sh"
        self.script.write_text("exit 0\n")

    def argv(self, code=0, tests=()):
        ran = agent_loop.subprocess.CompletedProcess([], code, "ok", "")
        with mock.patch.object(agent_loop.run_scope, "run", return_value=ran) as run, mock.patch.object(agent_loop.validated, "record") as record:
            agent_loop.validate_code(self.repo, tests=tests)
        return run.call_args.args[0], record

    def test_a_pass_is_recorded_for_the_worktree_and_a_failure_is_not(self):
        self.assertEqual(1, self.argv()[1].call_count)
        self.assertEqual(0, self.argv(code=1)[1].call_count)
        with self.subTest("touched tests alone run through the runner and record no pass, so landing runs the full suite"):
            command, record = self.argv(tests=["tests/test_a.py"])
            self.assertEqual([".", "tests/test_a.py"], command[-2:])
            record.assert_not_called()

    def test_the_repo_validation_runs_as_bash_scripts_validate_sh(self):
        self.assertEqual(["bash", "scripts/validate.sh"], self.argv()[0][:2])

    def test_a_timeout_exit_and_a_runner_timeout_both_report_the_timed_out_code(self):
        """#1436: exit 124 from the gates and a runner timeout are the same code, and neither records a pass."""
        ran = agent_loop.subprocess.CompletedProcess([], 124, "", "gate stopped")
        with mock.patch.object(agent_loop.run_scope, "run", return_value=ran), mock.patch.object(agent_loop.validated, "record") as record:
            self.assertEqual(agent_loop.TIMED_OUT, agent_loop.validate_code(self.repo)[0])
        with mock.patch.object(agent_loop.run_scope, "run", side_effect=agent_loop.subprocess.TimeoutExpired("x", 1)):
            self.assertEqual(agent_loop.TIMED_OUT, agent_loop.validate_code(self.repo)[0])
            self.assertIn("ran past", agent_loop.validate(self.repo)[1])
        record.assert_not_called()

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

    def rows(self):
        return [json.loads(line) for line in agent_loop.run_log_lines()]

    def test_a_passing_story_run_adds_one_row_with_every_figure(self):
        self.validate()
        [row] = self.rows()
        self.assertRegex(row.pop("at"), r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        row.pop("commit")
        self.assertIsInstance(row.pop("seconds"), int)
        self.assertEqual({"check": "validation", "story": "story-17", "slug": "owner/widgets", "waited": 0, "exit": 0, "holder": "session", "load": 2.46, "tests": 41,
                          "processes": 3, "processes_most": 6, "processes_set_by": "available memory"}, row)

    def test_a_holder_is_named_and_a_recorded_pass_takes_no_turn_unless_fresh(self):
        with agent_loop.holding("builder"):
            self.validate()
        self.assertEqual("builder", self.rows()[0]["holder"])
        with mock.patch.object(agent_loop.validated, "recorded_pass", return_value={"time": "t"}), mock.patch.object(agent_loop.run_scope, "run") as ran:
            git(self.repo, "add", "-A")
            git(self.repo, "commit", "-qm", "all")
            result, said = quiet(agent_loop.validate_code, self.repo)
            self.assertEqual((0, ""), result)
            self.assertIn("already passed, so it takes no turn", said)
            ran.assert_not_called()
            with agent_loop.holding("drain", fresh=True):
                ran.return_value = agent_loop.subprocess.CompletedProcess([], 0, self.OUTPUT, None)
                agent_loop.validate_code(self.repo)
            ran.assert_called_once()

    def test_a_failed_run_adds_its_failing_line_cut_to_300_characters_and_skips_quoted_runner_lines(self):
        quoted = "--- test_smoke_runner ---\n  Test processes at once: 99, set by the core count\n  Ran 1 tests across 1 modules, all passed\n"
        self.validate(self.OUTPUT.replace("  Ran 41", quoted + "  Ran 41") + "FAIL " + "x" * 400 + "\n", code=1)
        [row] = self.rows()
        self.assertEqual((1, "FAIL " + "x" * 295, 6, 41), (row["exit"], row["failing_line"], row["processes_most"], row["tests"]))

    def test_a_folder_on_no_story_branch_names_no_story(self):
        git(self.repo, "checkout", "-q", "-b", "feature/17")
        self.validate()
        self.assertNotIn("story", self.rows()[0])

    def test_a_figure_that_cannot_be_read_is_left_out(self):
        stopped = agent_loop.subprocess.TimeoutExpired("x", 1, output="started\n")
        with mock.patch.object(agent_loop.os, "getloadavg", side_effect=OSError):
            self.validate("  Ran 0 tests across 1 modules, 1 failed: test_x\n")
            self.validate(raises=stopped)
        for row in self.rows():
            self.assertFalse({"load", "tests", "processes", "processes_most", "processes_set_by"} & set(row), row)
        self.assertEqual(agent_loop.TIMED_OUT, self.rows()[1]["exit"])

    def test_status_intake_the_next_model_and_spend_read_the_same_with_the_rows(self):
        agent_loop.log_stage("story-17", "widgets", "validating")
        agent_loop.log_round("story-17", agent_loop.RESTART_ROUND, "sonnet", {"cost_usd": 1.5})
        agent_loop.log_stage("story-17", "widgets", "landing")

        def read():
            return (cmd_status.run_log(), cmd_status.kept_rows(), bug_speed.counted_validations(agent_loop.run_log_rows(), "widgets", "owner/widgets"),
                    agent_loop.restart_model("story-17", "sonnet"), agent_loop.logged_spend("story-17", "owner/widgets"))

        before = read()
        self.validate(code=1)
        self.assertEqual(4, len(self.rows()))
        self.assertEqual(before, read())

    def test_a_run_log_that_cannot_be_written_leaves_the_result_unchanged(self):
        (self.home / "run-log.jsonl").mkdir()
        code, tail = self.validate("done\n", code=3)
        self.assertEqual((3, "done"), (code, tail))


class TestBusiest(unittest.TestCase):
    def test_a_landings_validation_in_a_story_worktree_is_oliver_codes_own(self):
        """#2422: the landing's validation is no descendant of this run, but PWD names an OliverCode story worktree."""
        self.enterContext(mock.patch.object(placement, "main_checkout", return_value=Path("/r/OliverCode")))
        for folder, own in (("/r/_worktrees/OliverCode-7", "are among them"), ("/r/_worktrees.noindex/OliverCode-7", "are among them"),
                            ("/r/_worktrees/Other-7", "are not among them")):
            tables = [mock.Mock(stdout="50 1 400.0 /usr/bin/python3\n9 1 20.0 /Apps/Chrome\n"), mock.Mock(stdout=f"50 python3 -m unittest PWD={folder}\n")]
            with self.subTest(folder=folder), mock.patch.object(agent_loop.subprocess, "run", side_effect=tables):
                self.assertEqual(f"python3 400%, Chrome 20%; OliverCode's own processes {own}", agent_loop.busiest())


class TestValidationTurns(unittest.TestCase):
    """#1714: a computer runs only as many validations as it has turns."""

    def setUp(self):
        self.repo, self.home, self.said, self.now = repo_with_validation(self, f'test -n "${agent_loop.TURN_MARK}"\n'), temp_dir(self), [], 0.0
        self.enterContext(mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(self.home)}))
        self.enterContext(mock.patch.object(agent_loop, "turns", return_value=1))
        self.enterContext(mock.patch.object(agent_loop, "_tune"))
        self.enterContext(mock.patch.object(agent_loop.validated, "record"))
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
        self.assertTrue(said.startswith("Validation is waiting: every validation turn on this computer is held."))
        self.assertEqual(1, said.count("\n"))
        with mock.patch.object(agent_loop.os, "getloadavg", return_value=(99.0, 0, 0)), mock.patch.object(agent_loop, "busiest", return_value="Chrome 190%; OliverCode's own processes are not among them"):  # #2091
            release = self.hold()
            with self.clock(release):
                _, said = quiet(agent_loop.validate_code, self.repo)
        self.assertIn("The load is above the core count. Busiest: Chrome 190%; OliverCode's own processes are not among them.", said)

    def test_a_long_hold_queues_one_owner_line_naming_outside_load_or_the_drain_itself(self):
        rows = [("python3", 400.0, True), ("Chrome", 190.0, False), ("mdworker", 80.0, False), ("Zoom", 60.0, False), ("kernel", 5.0, False)]
        for load, expect in ((9.0, "Chrome 190%, mdworker 80%, Zoom 60%"), (4.0, "OliverCode's own validations make most")):
            release, lines, self.now = self.hold(), [], 0.0
            with self.subTest(load=load), mock.patch.object(agent_loop.os, "getloadavg", return_value=(load, 0, 0)), \
                    mock.patch.object(agent_loop.os, "cpu_count", return_value=4), mock.patch.object(agent_loop, "processes", return_value=rows), \
                    mock.patch.object(agent_loop, "HOLD_NOTICE", 300), mock.patch.object(agent_loop.cmd_owner, "close_key") as closed, \
                    mock.patch.object(agent_loop.cmd_owner, "add", side_effect=lambda *a, **k: lines.append(a[1])):
                with self.clock(lambda: release() if self.now >= 500 else None), agent_loop.turn(lambda *a, **k: None):
                    pass
                self.assertEqual(1, len(lines))
                self.assertIn(expect, lines[0])
                closed.assert_called_once()

    def test_two_turns_run_together_and_the_third_waits_holding_one_each(self):
        with mock.patch.object(agent_loop, "turns", return_value=2):
            first = self.hold()
            self.hold()
            with self.clock(first), agent_loop.turn(lambda line, **_: self.said.append(line)) as (waited, _):
                self.assertEqual((100, 1), (waited, len(self.said)))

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

    def test_a_validation_inside_a_validation_takes_no_turn(self):
        self.hold()
        with mock.patch.dict(os.environ, {agent_loop.TURN_MARK: "1"}), self.clock(lambda: self.fail("it waited")):
            self.assertEqual(((0, ""), ""), quiet(agent_loop.validate_code, self.repo))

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
                self.assertEqual(expected, agent_loop.default_turns())
        with mock.patch.object(agent_loop.os, "cpu_count", return_value=64), mock.patch.object(agent_loop.os, "sysconf", side_effect=OSError):
            self.assertEqual(1, agent_loop.default_turns())
            pins = ((3, 3), (1, 1), (4, 4), (0, 1), (6, 6), (True, 1), ("3", 1), (None, 1))
            for pinned, expected in pins:  # a value that does not fit is unset
                with self.subTest(pinned=pinned), mock.patch.object(agent_loop, "setting", return_value=pinned):
                    self.assertEqual(expected, agent_loop.turns())


class TestTurnGrowth(unittest.TestCase):
    """An unpinned limit starts at 1, rises one step after 2 minutes of room up to its ceiling,
    and drops one step when something else loads the machine."""

    def test_the_level_grows_with_room_stops_at_the_ceiling_and_drops_on_load(self):
        home = temp_dir(self)
        self.enterContext(mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(home)}))
        self.enterContext(mock.patch.object(agent_loop, "setting", side_effect={"maxBuilders": 3}.get))
        self.enterContext(mock.patch.object(agent_loop, "default_turns", return_value=4))
        load, pressure, clock = mock.Mock(return_value=(1.0, 0, 0)), mock.Mock(return_value=(1, "", 0)), mock.Mock(return_value=1000.0)
        for target, name, value in ((agent_loop.os, "getloadavg", load), (agent_loop.os, "cpu_count", mock.Mock(return_value=8)),
                                    (health_machine, "memory_pressure", pressure), (agent_loop.time, "monotonic", clock)):
            self.enterContext(mock.patch.object(target, name, value))
        self.enterContext(mock.patch.object(agent_loop.local_config, "default_builders",
                                            return_value=12))
        chrome = [("Chrome", 900.0, False)]
        busy = self.enterContext(mock.patch.object(agent_loop, "processes", return_value=chrome))
        note = lambda: agent_loop.limit_note("maxBuilders")  # noqa: E731
        self.assertEqual((1, 3), (agent_loop.turns(), agent_loop.builders()))  # a pin
        calm = agent_loop._tune(None)
        clock.return_value += agent_loop.GROW_AFTER - 1
        calm = agent_loop._tune(calm)
        self.assertEqual(1, agent_loop.turns())  # not yet 2 minutes
        for expected in (2, 3, 3):  # the saved maxBuilders of 3 is the ceiling
            clock.return_value += agent_loop.GROW_AFTER
            calm = agent_loop._tune(calm)
            self.assertEqual(expected, agent_loop.turns())
        self.assertEqual(6, agent_loop.builders())  # the pin rose a step each time, past 4
        self.assertIn("pinned at 3 and 6 is used this run because of the machine having", note())
        load.return_value = (9.0, 0, 0)
        busy.return_value = [("python3", 800.0, True)]
        clock.return_value += agent_loop.GROW_AFTER
        calm = agent_loop._tune(calm)
        both = (agent_loop.turns(), agent_loop.builders())
        self.assertEqual((3, 7), both)  # OliverCode's own load cuts nothing and holds no rise
        mixed = [*chrome, *chrome, ("python3", 50.0, True)]
        busy.return_value = mixed
        for _ in range(2):  # others alone are above the cores
            clock.return_value += agent_loop.GROW_AFTER
            calm = agent_loop._tune(calm)
        self.assertEqual(7, agent_loop.builders())
        busy.return_value = chrome
        self.assertIs(False, agent_loop._tune(calm))
        self.assertEqual((2, 6), (agent_loop.turns(), agent_loop.builders()))
        self.assertIn("because of the load was above the core count", note())
        for dropped in (False, "hard"):  # one step for the whole overload
            busy.return_value = mixed  # OliverCode among the busiest, others still above the cores
            calm = agent_loop._tune(dropped)
            busy.return_value = chrome
            agent_loop._tune(calm)
            self.assertEqual((2, 6), (agent_loop.turns(), agent_loop.builders()))
        for _ in range(4):  # separate overloads
            agent_loop._tune(None)
        self.assertEqual(3, agent_loop.builders())  # load stops at the pin
        pressure.return_value = (2, "", 0)  # memory pressure at warning, after a load drop
        agent_loop._tune(False)
        self.assertEqual((1, 2), (agent_loop.turns(), agent_loop.builders()))  # under the pin
        spent, said = {"remaining": 10, "limit": 100}, []  # under half the points: said once
        with mock.patch("lib.gh_budget.points_reading", return_value=spent):
            agent_loop._tune(None, lambda line, **_: said.append(line))
        self.assertIn("GitHub budget", "".join(said))
        fixed = {"maxBuilders": 3, "fixedLimits": ["maxBuilders"]}  # used as it stands
        agent_loop.setting.side_effect = fixed.get
        self.assertEqual(3, agent_loop.builders())
        self.assertIn("pinned at 3 and fixed", note())


class TestValidationCommand(unittest.TestCase):
    """#1012: the repo's own validation runs, whatever it is called."""

    def test_an_npm_script_stands_in_for_validate_sh(self):
        repo = temp_dir(self)
        self.assertIsNone(agent_loop.validation_command(repo))
        (repo / "package.json").write_text('{"scripts": {"check": "true"}}')
        self.assertEqual(["npm", "run", "check"], agent_loop.validation_command(repo))
        (repo / "package.json").write_text('{"scripts": {"check": "true", "verify": "true"}}')
        (repo / "CLAUDE.md").write_text("Before committing run `npm run verify`.")
        self.assertEqual(["npm", "run", "verify"], agent_loop.validation_command(repo))


class TestRunLogRounds(unittest.TestCase):
    """What a headless run costs (docs/REFERENCE.md), #878: one JSON line per round under the OliverCode home folder."""

    def test_each_round_appends_one_line_with_story_round_model_tokens_and_cost(self):
        home, repo = temp_dir(self), repo_with_validation(self)
        usage = {"input": 3, "output": 4, "cache_read": 100, "cache_write": 50}
        replies = Scripted({**reply("one"), "usage": usage, "cost_usd": 0.5}, {**reply("two"), "usage": usage, "cost_usd": None}, reply("PASS"))
        checks = iter([(False, "bad"), (True, "")])
        with mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(home)}):
            agent_loop.run_loop("do it", repo, "story-878", run=replies, check=lambda cwd: next(checks), say=lambda *_: None, model_name="sonnet")
        rows = [json.loads(line) for line in (home / "run-log.jsonl").read_text().splitlines()]
        self.assertEqual([1, 2, 1, None], [r.get("round") for r in rows])  # the reader's own round, then its verdict row
        self.assertEqual(("story-878", "sonnet", 3, 4, 100, 50, 0.5), tuple(rows[0][k] for k in ("story", "model", "input", "output", "cache_read", "cache_write", "cost_usd")))
        self.assertIsNone(rows[1]["cost_usd"])

    def test_a_log_that_cannot_be_written_never_stops_the_loop(self):
        repo = repo_with_validation(self)
        with mock.patch.object(agent_loop.failure_log, "home", side_effect=OSError("read-only")):
            out = agent_loop.run_loop("do it", repo, "s", run=Scripted(reply(), reply("PASS")), check=lambda cwd: (True, ""), say=lambda *_: None)
        self.assertTrue(out["done"])


class TestRunLogKinds(unittest.TestCase):
    """#1660: every call's row holds its session id and its kind."""

    def setUp(self):
        self.repo, self.home = temp_dir(self), temp_dir(self)
        scratch_repo(self.repo, branch="main")
        repo_with_validation(self, repo=self.repo)
        self.enterContext(mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(self.home)}))

    def calls(self):
        rows = (json.loads(line) for line in agent_loop.run_log_lines())
        return [(r["story"], r["kind"], r.get("session")) for r in rows if "round" in r]

    def test_a_builder_and_a_reader_round_name_their_session_and_whether_they_built_or_read(self):
        run = Scripted(model.ModelTimeout("too slow", "b1"), reply(session_id="b1"), model.ModelTimeout("too slow", "r1"), reply("PASS", session_id="r2"))
        agent_loop.run_loop("do it", self.repo, "story-1", run=run, check=lambda cwd: (True, ""), say=lambda *_: None)
        self.assertEqual([("story-1", "build", "b1")] * 2 + [("story-1-review", "read", "r1"), ("story-1-review", "read", "r2")], self.calls())

    def test_a_judgement_or_any_other_question_is_drain_overhead(self):
        for session, brief in (("bug-intake", "Is this a bug? {task}"), ("story-5", settle_stopped.JUDGE_BRIEF)):
            agent_loop.review("the task", self.repo, session, "", run=Scripted(reply("answer", session_id=session)), say=lambda *_: None, brief=brief)
        self.assertEqual([("bug-intake-review", "overhead", "bug-intake"), ("story-5-review", "overhead", "story-5")], self.calls())

    def test_a_row_from_before_the_change_or_with_no_id_has_an_unknown_session(self):
        agent_loop.log_round("story-1", 2, "haiku", {"session_id": ""}, kind="build")
        self.assertEqual([None], [json.loads(line).get("session") for line in agent_loop.run_log_lines()])


class TestExitOne(unittest.TestCase):
    """A session that stops on the turn cap or the timeout is resumed up to RESUME_LIMIT times, and
    every non-zero exit records the CLI's own stop reason and stderr."""

    def setUp(self):
        self.repo, self.home = repo_with_validation(self), temp_dir(self)
        self.enterContext(mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(self.home)}))
        self.enterContext(mock.patch.dict(agent_loop.SPEND, clear=True))

    def loop(self, run, **kw):
        return agent_loop.run_loop("do it", self.repo, "story-1", run=run, check=lambda cwd: (True, ""), say=lambda *_: None, model_name="haiku", **kw)

    def rows(self):  # the builder's rounds only, since the reader writes its own rows
        return [r for r in (json.loads(l) for l in agent_loop.run_log_lines()) if "round" in r and not r["story"].endswith("-review")]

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

    def test_a_resume_records_only_what_it_added_or_the_report_as_reported(self):  # #1759
        cases = (
            # stopped cost, report, the two rows' costs: a turn limit records what the resume added, a time limit (no cost) the report, a lower report as reported
            (2.00, 2.30, [2.00, 0.30]),
            (model.ModelTimeout("slow", "c1"), 2.30, [None, 2.30]),
            (2.00, 0.30, [2.00, 0.30]),
        )
        for stopped, report, expected in cases:
            with self.subTest(report=report):
                (self.home / "run-log.jsonl").unlink(missing_ok=True)  # an earlier case's rows would count
                self.assertEqual(expected, [None if c is None else round(c, 2) for c in self.costs(stopped, report)])
                self.assertAlmostEqual(2.30, agent_loop.logged_spend("story-1", "o/r"))

        # a second resume subtracts the session's total, not what the first resume added
        capped = {**reply("", code=1), "stop": "max_turns"}
        (self.home / "run-log.jsonl").unlink()
        self.loop(Scripted({**capped, "cost_usd": 2.00}, {**capped, "cost_usd": 3.00},
                           {**reply(), "cost_usd": 3.50}), review_mode="none")
        self.assertEqual([2.00, 1.00, 0.50], [r["cost_usd"] for r in self.rows()])

    def test_a_round_that_resumes_nothing_records_its_cost(self):  # #1759
        capped = {**reply("", code=1), "stop": "max_turns", "cost_usd": 2.00}
        checks = [(False, "a"), (True, "")]  # the fix round after the resumed one is a new session
        agent_loop.run_loop("do it", self.repo, "story-1", run=Scripted(capped, {**reply(), "cost_usd": 2.30}, {**reply(), "cost_usd": 2.50}),
                            check=lambda cwd: checks.pop(0), say=lambda *_: None, model_name="haiku", review_mode="none")
        self.assertEqual(2.50, self.rows()[-1]["cost_usd"])

    def test_a_turn_cap_or_timeout_resumes_up_to_the_limit_then_stops_and_names_the_cause(self):
        limit = agent_loop.RESUME_LIMIT
        capped = {**reply("", code=1, session_id="sess"), "stop": "max_turns", "stderr": "boom"}
        slow = model.ModelTimeout("slow", "sid-9")
        for stopped, named in ((capped, (f"stop reason max_turns after {limit} resumes", "boom")),
                               (slow, (f"resumed {limit} times",))):
            with self.subTest(stop=named[0]):
                run = Scripted(*([stopped] * (limit + 1)))  # the reader never runs
                out = self.loop(run)
                self.assertFalse(out["done"])
                self.assertEqual(limit + 1, len(run.prompts))
                for text in named:
                    self.assertIn(text, out["reason"])

    def test_any_other_exit_is_not_resumed_and_keeps_its_stop_reason_and_stderr(self):
        run = Scripted({**reply("", code=1), "stop": "error_during_execution", "stderr": "auth expired"})
        out = self.loop(run)
        self.assertEqual(1, len(run.prompts))
        self.assertEqual((False, 1), (out["done"], out["rounds"]))
        self.assertEqual("claude exited 1 in round 1, stop reason error_during_execution. stderr: auth expired", out["reason"])
        self.assertEqual(("error_during_execution", "auth expired"), (self.rows()[0]["stop"], self.rows()[0]["stderr_tail"]))
        self.assertNotIn("usage_limit", out)  # #1299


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

    def test_a_reply_that_succeeded_marks_no_limit(self):
        self.assertEqual({}, agent_loop.usage_limit(reply(LIMITS[0])))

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

    def test_no_message_is_counted_in_both_rows_of_a_resumed_session(self):
        def finishes():  # the CLI reports the resumed run's own usage, while the transcript holds both runs
            self.say_in_transcript("b", 20)
            return {**reply("committed", session_id="sid-9"), "usage": {"input": 20, "output": 21, "cache_read": 22, "cache_write": 23}}

        first, second = self.loop(self.times_out(("a", 10)), finishes)
        self.assertEqual([(10, 11, 12, 13), (20, 21, 22, 23)], [self.counts(first), self.counts(second)])

    def test_every_resumed_timeout_counts_only_its_own_runs_messages(self):
        sizes = [10 * n for n in range(1, agent_loop.RESUME_LIMIT + 2)]
        rows = self.loop(*[self.times_out((f"m{size}", size)) for size in sizes])
        self.assertEqual([(s, s + 1, s + 2, s + 3) for s in sizes], [self.counts(r) for r in rows])

    def test_with_no_readable_transcript_the_row_says_the_usage_is_unknown(self):
        for case in ("absent", "unreadable"):
            with self.subTest(case=case):
                if case == "unreadable":
                    self.path.mkdir()
                row = self.loop(self.times_out(), lambda: reply("committed", session_id="sid-9"))[-2]
                self.assertEqual(((0, 0, 0, 0), True), (self.counts(row), row.get("usage_unknown")))

    def test_a_timed_out_reader_records_its_tokens_too(self):
        out = agent_loop.review("the story", self.repo, "story-1", "gate", run=lambda *a, **kw: self.times_out(("a", 10))(), say=lambda *_: None, attempts=1)
        row = next(r for r in map(json.loads, agent_loop.run_log_lines()) if "round" in r)
        self.assertEqual(("none", "timeout", (10, 11, 12, 13)), (out["verdict"], row["stop"], self.counts(row)))


class TestRunLogHistory(unittest.TestCase):
    """A roll keeps one backup, and each new row names the commit that wrote it."""

    def setUp(self):
        self.home = temp_dir(self)
        self.enterContext(mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(self.home)}))
        self.log, self.backup = self.home / "run-log.jsonl", self.home / "run-log.jsonl.1"

    def full(self, name):
        return json.dumps({"story": name, "pad": "x" * agent_loop.RUN_LOG_CAP}) + "\n"

    def test_the_first_roll_has_no_older_backup_to_keep(self):
        self.log.write_text(self.full("first"))
        agent_loop.append_run_log({"story": "second"})
        self.assertEqual(self.full("first"), self.backup.read_text())

    def test_a_replaced_backup_is_summed_by_repo_and_window_and_no_copy_is_kept(self):
        row = {"story": "story-1", "slug": "o/App", "stage": "landed", "size": "L", "at": "2026-12-01T01:00:00Z"}
        self.backup.write_text(json.dumps(row) + "\n")
        self.log.write_text(self.full("second"))
        agent_loop.append_run_log({"story": "third"})
        [summed] = (self.home / "run-summary.jsonl").read_text().splitlines()
        want = ("app", "2026-12-01T00:00:00Z", 1)
        self.assertEqual(want, tuple(json.loads(summed)[k] for k in ("repo", "window", "landed")))
        self.assertEqual(1, json.loads(summed)["sizes"]["L"])
        self.assertFalse((self.home / "backups").exists())

    def test_a_log_rolled_with_no_keep_folder_replaces_its_backup(self):
        log = self.home / "drain-x.log"
        log.write_text("n" * (agent_loop.LOG_CAP + 1))
        log.with_name("drain-x.log.1").write_text("old")
        agent_loop.roll(log)
        self.assertEqual("n" * (agent_loop.LOG_CAP + 1), log.with_name("drain-x.log.1").read_text())
        self.assertFalse(log.exists())
        self.assertFalse((self.home / "backups").exists())

    def test_a_new_row_names_the_checkouts_commit_and_a_written_row_is_not_changed(self):
        old = '{"story": "old"}\n'
        self.log.write_text(old)
        agent_loop.append_run_log({"story": "new"})
        text = self.log.read_text()
        self.assertTrue(text.startswith(old))
        self.assertEqual(git(REPO_ROOT, "rev-parse", "HEAD").stdout.strip(), json.loads(text.splitlines()[-1])["commit"])


NAMED = "tests/test_guide.py::test_the_guide_names_every_command"  # a test the story removes, named on its Removes tests line


class TestLoop(unittest.TestCase):
    def setUp(self):
        self.repo = repo_with_validation(self)
        self.home = temp_dir(self)  # the run log goes here, never to the owner's real home
        self.enterContext(mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(self.home)}))

    def loop(self, run, results, **kw):
        checks = iter(results)
        return agent_loop.run_loop("do it", self.repo, "s1", run=run, check=lambda cwd: next(checks), say=lambda *_: None, **kw)

    def test_each_changed_failure_starts_another_fix_session_on_the_same_worktree(self):  # #1513
        seen, replies = [], [reply() for _ in range(5)]

        def run(prompt, cwd, **kw):
            seen.append(cwd)
            return replies.pop(0)

        out = self.loop(run, [(False, "a"), (False, "b"), (False, "a"), (False, "c"), (True, "")], review_mode="none")
        self.assertEqual((True, 5, [str(self.repo)] * 5), (out["done"], out["rounds"], seen))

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

    def test_a_round_with_no_commit_on_the_branch_starts_no_reader_and_returns_to_the_drain(self):  # #1547
        run, calls = self.repo_run(lambda: (self.repo / "half.py").write_text("x = 1\n"))  # changed and never committed
        git(self.repo, "update-ref", "refs/remotes/origin/main", "HEAD")
        out = self.loop(run, [(True, "")])
        self.assertEqual((True, 1, ["s1"]), (out["done"], out["rounds"], calls))  # done sends it to the drain's landing step
        self.assertIn("no commit on the branch", out["reason"])

    def test_a_builder_with_no_commit_and_no_changed_file_is_stopped_before_any_validation(self):  # #1582
        run, calls = self.repo_run(self.nothing)
        git(self.repo, "update-ref", "refs/remotes/origin/main", "HEAD")
        checks = []
        out = agent_loop.run_loop("do it", self.repo, "s1", run=run, check=lambda cwd: checks.append(cwd) or (True, ""), say=lambda *_: None)
        self.assertEqual(([], False, True, True, 1, ["s1"]), (checks, out["done"], out["stuck"], out["no_commit"], out["rounds"], calls))  # no_commit sends it to the report's reader (#1793)
        self.assertIn("reply 1", out["reason"])  # the builder's own reason

    def test_a_round_with_a_commit_on_the_branch_starts_the_reader(self):  # #1547
        run, calls = self.repo_run(lambda: git(self.repo, "commit", "-qm", "work", "--allow-empty"))  # an empty diff, yet a commit that could land
        git(self.repo, "update-ref", "refs/remotes/origin/main", "HEAD")
        with mock.patch.object(agent_loop, "review", return_value={"verdict": "pass", "text": "PASS"}) as read:
            out = self.loop(run, [(True, "")])
        self.assertEqual((True, 1, ["s1"]), (out["done"], read.call_count, calls))
        self.assertIn("The commit messages:\nwork", read.call_args.args[3])  # the reader sees a quoted sweep row (#2555)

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

    def gated(self, refused):
        """One committed round behind a gate that answers `refused`. Returns (outcome, the stubbed reader, sessions run)."""
        run, calls = self.repo_run(lambda: git(self.repo, "commit", "-qm", "work", "--allow-empty"))
        git(self.repo, "update-ref", "refs/remotes/origin/main", "HEAD")
        with mock.patch.object(agent_loop, "review", return_value={"verdict": "pass", "text": "PASS"}) as read:
            out = self.loop(run, [(True, "")], gate=lambda cwd: refused)
        return out, read, calls

    def test_a_refusal_from_the_gate_ends_the_loop_with_no_reader(self):  # #1551
        out, read, calls = self.gated("Refused: weak.")
        self.assertEqual((False, "Refused: weak.", 0, ["s1"]), (out["done"], out["refused"], read.call_count, calls))

    def test_a_commit_the_gate_passes_starts_the_reader(self):  # #1551
        out, read, calls = self.gated("")
        self.assertEqual((True, 1, ["s1"]), (out["done"], read.call_count, calls))

    def test_a_round_that_commits_edits_or_adds_a_file_is_progress_and_resets_the_count(self):  # #1531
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

    def test_the_same_failing_test_names_twice_in_a_row_stop_the_builder_whatever_the_timestamps_and_line_order(self):  # #1513
        first = "2026-11-27T01:00:00Z start\nFAIL: test_b (m.T.test_b)\n  line 4\nERROR: test_a (m.T.test_a)\nRan 2 tests in 0.512s"
        second = "ERROR: test_a (m.T.test_a)\n  line 9, another message\nFAIL: test_b (m.T.test_b)\nRan 3 tests in 12.1s"
        out = self.loop(Scripted(reply(), reply()), [(False, first), (False, second)])
        self.assertEqual((False, True, 2), (out["done"], out["stuck"], out["rounds"]))
        self.assertIn("rounds 1 and 2 failed validation the same way", out["reason"])
        self.assertIn("test_a (m.T.test_a); test_b (m.T.test_b)", out["reason"])
        self.assertNotIn("capped", out)

    def test_output_that_names_no_test_is_compared_by_its_lines_without_timestamps_order_or_gate_progress(self):  # #1513
        first = (f"{agent_loop.PROGRESS}'refs' passed in 3s ===\n10:01:02 BLOCKED: broken link in docs/a.md\n"
                 "log at /var/folders/ab/T/tmp1x/out after 4.2s\nvalidate: gates took 9s in all, load 3.1")
        second = (f"log at /var/folders/cd/T/tmp9z/out after 11s\n2026-11-27 10:09:59 BLOCKED: broken link in docs/a.md\n"
                  f"{agent_loop.PROGRESS}'docs' started (2 running, 1 waiting) ===")
        out = self.loop(Scripted(reply(), reply()), [(False, first), (False, second)])
        self.assertTrue(out["stuck"])
        self.assertIn("BLOCKED: broken link in docs/a.md", out["reason"])

    def test_a_different_test_name_or_a_different_line_is_a_changed_failure(self):  # #1513
        for first, second in (("FAIL: test_a (m.T.test_a)", "FAIL: test_b (m.T.test_b)"), ("FAILED t.py::test_a - boom", "FAILED t.py::test_b - boom"),
                              ("line 4: boom", "line 9: boom")):
            with self.subTest(first=first):
                self.assertNotEqual(agent_loop.failure_key(first), agent_loop.failure_key(second))
        self.assertEqual(agent_loop.failure_key("FAILED t.py::test_a - boom"), agent_loop.failure_key("FAILED t.py::test_a - another"))

    def test_a_failing_test_named_above_the_tail_still_counts_as_a_change(self):  # #1513
        noise = "\n" + "x\n" * agent_loop.TAIL_LINES
        z = "FAIL: test_z (m.T.test_z)" + noise
        first, second = agent_loop.gate_tail("FAIL: test_a (m.T.test_a)\n" + z), agent_loop.gate_tail(z)
        self.assertEqual(first, second)  # the fix session sees the same tail both times
        out = self.loop(Scripted(reply(), reply(), reply()), [(False, first), (False, second), (True, "")], review_mode="none")
        self.assertEqual((True, 3), (out["done"], out["rounds"]))

    def test_a_last_line_longer_than_the_tail_is_compared_whole(self):  # #1513
        long = "x" * agent_loop.TAIL_CHARS
        first, second = agent_loop.gate_tail("boom " + long), agent_loop.gate_tail("bang " + long)
        self.assertNotEqual(first.key, second.key)
        self.assertTrue(first.key)

    def test_lines_cut_by_length_or_shifted_by_gate_progress_compare_the_same(self):  # #1513
        body = "\n".join(f"line {i} " + "x" * 200 for i in range(agent_loop.TAIL_LINES))
        progress = f"\n{agent_loop.PROGRESS}'docs' passed in 3s ==="
        self.assertEqual(agent_loop.gate_tail(body + "\nafter 1s").key, agent_loop.gate_tail(body + "\nafter 12.5s" + progress * 3).key)

    def test_a_story_whose_failures_keep_changing_stops_at_the_backstop_and_names_it(self):  # #1513
        self.addCleanup(agent_loop.SPEND.pop, "s1", None)
        agent_loop.SPEND["s1"] = 10.90  # carried from earlier drains
        costly = {**reply(), "cost_usd": 0.60}
        agent = Scripted(costly, costly, costly)
        out = self.loop(agent, [(False, "a"), (False, "b")])
        self.assertEqual((True, 2), (out["capped"], len(agent.prompts)))  # $11.50 is under it, $12.10 has reached it
        self.assertEqual("Spend $12.10 (API-price equivalent, not billed) reached the backstop of $12.00, so no further round starts.", out["reason"])  # #1527
        again = self.loop(agent, [])
        self.assertEqual((True, 0, 2), (again["capped"], again["rounds"], len(agent.prompts)))

    def test_a_stop_under_the_backstop_names_no_backstop(self):  # #1527
        self.addCleanup(agent_loop.SPEND.pop, "s1", None)
        out = self.loop(Scripted({**reply(), "cost_usd": 0.60}, reply()), [(False, "a"), (False, "a")])
        self.assertTrue(out["stuck"])
        self.assertNotIn("backstop", out["reason"])
        self.assertNotIn("API-price", out["reason"])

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

    def test_an_m_story_gets_one_fresh_reader_that_sees_the_story_the_diff_and_the_test_output(self):
        run = Scripted(reply("built"), reply("PASS"))
        with mock.patch.object(agent_loop, "branch_diff", return_value="THE-DIFF"), mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(self.home)}):
            out = self.loop(run, [(True, "all green")])
        self.assertTrue(out["done"])
        self.assertEqual(2, len(run.prompts))
        for text in ("do it", "THE-DIFF", "all green"):
            self.assertIn(text, run.prompts[1])
        self.assertEqual(["", ""], [r or "" for r in run.resumes])  # the reader resumes nothing

    def test_a_finding_sends_the_story_back_once_with_the_finding_and_the_reader_reads_again(self):
        run = Scripted(reply("built"), reply("scripts/a.py: no test"), reply("fixed"), reply("PASS"))
        real = agent_loop.gitfiles.out
        head = lambda repo, *args, **kw: "held1\n" if args[:1] == ("rev-parse",) else real(repo, *args, **kw)  # the test's repo has no commit
        with mock.patch.object(agent_loop, "branch_diff", return_value="THE-DIFF") as diff, mock.patch.object(agent_loop.gitfiles, "out", head):
            out = self.loop(run, [(True, ""), (True, "")])
        self.assertEqual((True, 2), (out["done"], out["rounds"]))
        self.assertEqual(4, len(run.prompts))
        self.assertIn("scripts/a.py: no test", run.prompts[3])  # the second read gets the finding and the fix's diff, not the story
        self.assertNotIn("do it", run.prompts[3])
        self.assertEqual("held1", diff.call_args_list[-1].kwargs["since"])  # the diff since the held commit
        for text in ("do it", "THE-DIFF", "scripts/a.py: no test"):
            self.assertIn(text, run.prompts[2])  # the fix session gets the story, the diff and the finding
        self.assertNotIn("held", out)
        self.assertEqual("", run.resumes[2])  # a new session, never the builder's resumed one (#1064)
        self.assertIn("one commit", run.prompts[2])
        rows = self.rows()
        self.assertEqual([("s1", "findings", "scripts/a.py: no test"), ("s1", "pass", "")], [(r["story"], r["review"], r["findings"]) for r in rows if "review" in r])

    def test_a_second_findings_verdict_holds_the_story_in_any_wording_and_the_comment_names_both(self):  # #1548
        for second in ("scripts/a.py: no test", "scripts/b.py: still wrong"):
            with self.subTest(second=second):
                run = Scripted(reply("built"), reply("scripts/a.py: no test"), reply("fixed"), reply(second))
                out = self.loop(run, [(True, ""), (True, "")])
                self.assertEqual((False, True, 2, 4), (out["done"], out["stuck"], out["rounds"], len(run.prompts)))  # no third fix session
                self.assertEqual((second, "scripts/a.py: no test"), (out["held"], out["earlier"]))
                self.assertIn("a second time, so nothing is pushed", out["reason"])
                comment = drain_story.held_comment(self.repo, out["held"], out["earlier"])
                self.assertIn("Earlier finding:\nscripts/a.py: no test", comment)
                self.assertEqual(second, comment.partition(drain_io.FINDING)[2])  # the next build reads back only the latest

    def test_a_second_findings_verdict_holds_the_story_after_a_failed_validation_between_them(self):  # #1548
        run = Scripted(reply("built"), reply("scripts/a.py: no test"), reply("fixed"), reply("fixed again"), reply("scripts/b.py: wrong"))
        out = self.loop(run, [(True, ""), (False, "gate"), (True, "")])
        self.assertEqual(("scripts/b.py: wrong", 3), (out["held"], out["rounds"]))

    def test_the_same_validation_failure_on_both_sides_of_a_finding_is_not_repeated_in_a_row(self):
        run = Scripted(reply("built"), reply("fixed"), reply("scripts/a.py: no test"), reply("fixed"), reply("fixed again"), reply("PASS"))
        out = self.loop(run, [(False, "gate"), (True, ""), (False, "gate"), (True, "")])
        self.assertEqual((True, 4), (out["done"], out["rounds"]))

    def test_a_finding_after_a_failed_validation_still_gets_one_fix_session(self):
        run = Scripted(reply("built"), reply("fixed"), reply("scripts/a.py: no test"), reply("fixed again"), reply("PASS"))
        out = self.loop(run, [(False, "gate"), (True, ""), (True, "")])
        self.assertEqual((True, 5), (out["done"], len(run.prompts)))
        self.assertIn("scripts/a.py: no test", run.prompts[3])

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

    def test_a_brief_swaps_the_question_and_skips_the_diff_it_does_not_name(self):
        run = Scripted(reply("BUG\nroot cause"))
        out = agent_loop.review("the failure", self.repo, "s1", "", run=run, say=lambda *_: None, brief="Read this: {task}{diff}{tail}")
        self.assertEqual("Read this: the failure", run.prompts[0])
        self.assertEqual("findings", out["verdict"])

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

    def test_a_reader_that_fails_once_is_asked_again_and_its_pass_lands_the_story(self):
        run = Scripted(reply("built"), model.ModelError("no reader"), reply("PASS"))
        out = self.loop(run, [(True, "")])
        self.assertEqual((True, 3), (out["done"], len(run.prompts)))

    def test_a_reader_that_gives_no_verdict_twice_holds_the_story_and_nothing_is_pushed(self):
        run = Scripted(reply("built"), reply(""), reply("PASS", code=1))
        out = self.loop(run, [(True, "")])
        self.assertEqual((False, 3), (out["done"], len(run.prompts)))
        self.assertIn("nothing is pushed", out["reason"])
        self.assertEqual("claude exited 1 in attempt 2.", out["reader_failed"])
        self.assertNotIn("held", out)

    def rows(self):
        return [json.loads(l) for l in agent_loop.run_log_lines()]

    def test_the_turns_each_reader_attempt_gets_follow_its_stop_and_the_diff_size(self):  # #1489, #1550
        turns, capped = agent_loop.READER_TURNS, {**reply("", code=1), "stop": "max_turns"}
        cut, whole = agent_loop.cut_diff("y" * (agent_loop.DIFF_LIMIT + 1)), agent_loop.cut_diff("y" * agent_loop.DIFF_LIMIT)
        cases = (
            ("turn-cap stop", "", (capped, reply("PASS")), [turns, 2 * turns]),
            ("another failure", "", ({**reply("", code=1), "stop": "error_during_execution"}, reply("PASS")), [turns, turns]),
            ("cut diff", cut, (reply("PASS"),), [2 * turns]),
            ("diff within the limit", whole, (reply("PASS"),), [turns]),
            ("cut diff stopped on the cap", cut, (capped, reply("PASS")), [2 * turns, 4 * turns]),
        )
        for name, diff, replies, expected in cases:
            with self.subTest(name):
                (self.home / "run-log.jsonl").unlink(missing_ok=True)  # an earlier row's pass on the same diff would be reused
                verdict, got = self.reader_turns(diff, *replies)
                self.assertEqual("pass", verdict)
                self.assertEqual(expected, got)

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
        first, second = [r for r in self.rows() if r["story"] == "s1-review"]
        self.assertEqual((1, "api_error", "rate limited", 0.4), tuple(first[k] for k in ("round", "stop", "stderr_tail", "cost_usd")))
        self.assertEqual((2, "timeout", "too slow"), tuple(second[k] for k in ("round", "stop", "stderr_tail")))
        self.assertEqual(0.0, agent_loop.SPEND.get("s1", 0.0))
        self.assertEqual("too slow", out["text"])

    def test_the_failure_names_the_stop_reason(self):  # #1489
        capped = {**reply("", code=1), "stop": "max_turns", "stderr": "boom"}
        out = agent_loop.review("the story", self.repo, "s1", "gate", run=Scripted(capped, capped), say=lambda *_: None)
        self.assertEqual("claude exited 1 in attempt 2, stop reason max_turns. stderr: boom", out["text"])

    def test_a_build_the_reader_failed_on_steps_no_later_build_up(self):  # #1489
        self.loop(Scripted(reply(), reply(), reply(), reply(code=1), reply(code=1)), [(False, "a"), (False, "b"), (True, "")], model_name="haiku")
        self.assertEqual("haiku", agent_loop.restart_model("s1", "haiku"))

    def test_a_reader_failure_keeps_the_step_up_the_build_before_it_earned(self):  # #1489
        rows = [{"story": "story-7", "round": r} for r in (1, 2, 3, 1)] + [{"story": "story-7", "round": 1, "resumed": True}, {"story": "story-7", "review": "none"}]
        (self.home / "run-log.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
        self.assertEqual("sonnet", agent_loop.restart_model("story-7", "haiku"))

    def test_a_diff_over_the_limit_is_cut_and_the_marker_names_each_file_the_reader_did_not_see(self):
        full = ("diff --git a/scripts/a.py b/scripts/a.py\n+ok\n" "diff --git a/scripts/b.py b/scripts/b.py\n+" + "y" * agent_loop.DIFF_LIMIT + "\n"
                "diff --git a/scripts/c.py b/scripts/c.py\n+z\n")
        cut = agent_loop.cut_diff(full)
        self.assertTrue(cut.startswith(full[:agent_loop.DIFF_LIMIT]))
        self.assertIn("The reader did not see these files in full: scripts/b.py, scripts/c.py.", cut)
        self.assertEqual(full[:agent_loop.DIFF_LIMIT], agent_loop.cut_diff(full[:agent_loop.DIFF_LIMIT]))
        run, seen = self.reader_seen()
        with mock.patch.object(agent_loop, "branch_diff", return_value=full):
            agent_loop.review("the story", self.repo, "s1", "gate", run=run, say=lambda *_: None, rewrite=True)
        self.assertIn(full, seen["prompt"])

    def test_the_reader_is_never_weaker_than_the_builder_and_the_run_log_names_its_model(self):
        self.assertEqual(["sonnet", "sonnet", "opus"], [agent_loop.reader_for(m) for m in ("haiku", "sonnet", "opus")])
        run = Scripted(reply("built"), reply("PASS"))
        self.loop(run, [(True, "")], model_name="haiku")
        self.assertEqual(["haiku", "sonnet"], run.models)
        rows = self.rows()
        self.assertEqual(["sonnet"], [r["model"] for r in rows if r.get("story") == "s1-review"])

    def test_the_reader_can_read_and_search_and_is_told_to_check_a_doubt_first(self):
        """#1079: a one-turn reader with no tool call held #1024 for a helper it could not look up."""
        run, seen = self.reader_seen()
        agent_loop.review("the story", self.repo, "s1", "gate", run=run, say=lambda *_: None)
        self.assertEqual(agent_loop.READER_SYSTEM, seen["system"])
        self.assertGreaterEqual(seen["max_turns"], 10)
        for tool in ("Read", "Grep", "Glob"):
            self.assertIn(tool, seen["allowed_tools"])
        self.assertNotIn("Edit", seen["allowed_tools"])
        self.assertEqual(1, seen["prompt"].count(standard.text("read")))  # the rules and the reader's section, once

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

    def test_a_rebuild_with_an_unchanged_diff_reuses_the_pass_and_logs_the_reuse(self):  # #1549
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
        reviews = [r for r in self.rows() if "review" in r]
        self.assertEqual([("pass", False), ("pass", True)], [(r["review"], r.get("reused", False)) for r in reviews])
        self.assertEqual(reviews[0]["diff"], reviews[1]["diff"])

    def test_a_changed_diff_starts_a_fresh_reader_whose_verdict_decides(self):  # #1549
        self.story_commit("x = 1\n")
        self.assertEqual(("pass", 1), self.read(reply("PASS")))
        self.story_commit("x = 2\n")
        self.assertEqual(("findings", 1), self.read(reply("a.py: wrong")))

    def test_a_change_past_the_cut_of_a_long_diff_starts_a_fresh_reader(self):  # #1549
        long = "y" * agent_loop.DIFF_LIMIT + "\n"
        self.story_commit(long + "x = 1\n")
        self.assertEqual(("pass", 1), self.read(reply("PASS")))
        self.story_commit(long + "x = 2\n")
        self.assertEqual(("pass", 1), self.read(reply("PASS")))

    def test_a_findings_verdict_is_never_reused_even_after_a_pass_of_the_same_diff(self):  # #1549
        self.story_commit("x = 1\n")
        self.assertEqual(("findings", 1), self.read(reply("a.py: wrong")))
        self.assertEqual(("findings", 1), self.read(reply("a.py: still wrong")))
        rows = [r for r in self.rows() if "review" in r]
        agent_loop.append_run_log({**rows[0], "review": "pass"})
        agent_loop.append_run_log(rows[0])  # the last verdict for this diff is findings
        self.assertEqual(("pass", 1), self.read(reply("PASS")))

    def test_a_pass_is_not_reused_for_another_story_or_another_repos_story_of_the_same_number(self):  # #1549
        self.story_commit("x = 1\n")
        self.addCleanup(agent_loop.STORY_SLUG.pop, "s1", None)
        agent_loop.STORY_SLUG["s1"] = "o/one"
        self.assertEqual(("pass", 1), self.read(reply("PASS")))
        self.assertEqual(("pass", 1), self.read(reply("PASS"), story="s2"))
        agent_loop.STORY_SLUG["s1"] = "o/two"
        self.assertEqual(("pass", 1), self.read(reply("PASS")))
        self.assertEqual(("pass", 0), self.read())

    def stage_rows(self):
        return [r for r in map(json.loads, agent_loop.run_log_lines()) if "stage" in r]

    def test_a_loop_with_a_repo_logs_validating_and_one_building_row_per_fix_round_each_with_the_seconds_of_the_stage_before(self):
        """#1291: stage rows carry story, repo, stage, at and seconds, and the story id is the one the round rows use."""
        agent_loop.STAGE_START["s1"] = 1000.0
        with mock.patch.object(agent_loop.time, "time", return_value=1090.0):
            self.loop(Scripted(reply(), reply()), [(False, "a"), (True, "")], review_mode="none", repo="r")
        rows = self.stage_rows()
        self.assertEqual(["validating", "building", "validating"], [r["stage"] for r in rows])
        self.assertEqual({"s1"}, {r["story"] for r in rows})
        self.assertEqual({"r"}, {r["repo"] for r in rows})
        self.assertEqual(90, rows[0]["seconds"])
        self.assertRegex(rows[0]["at"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")

    def test_a_loop_with_no_repo_logs_no_stage_rows(self):
        self.loop(Scripted(reply()), [(True, "")], review_mode="none")
        self.assertEqual([], self.stage_rows())

    def test_a_stage_row_carries_its_reason_seconds_and_slug_and_a_claimed_row_starts_at_zero_seconds(self):  # #1664
        self.addCleanup(agent_loop.STORY_SLUG.pop, "s2", None)
        agent_loop.log_stage("s2", "r", "claimed")
        agent_loop.log_stage("s2", "r", "stopped", reason="validation failed")
        agent_loop.STORY_SLUG["s2"] = "o/r"
        agent_loop.log_stage("s2", "r", "landed")
        claimed, stopped, landed = self.stage_rows()
        self.assertEqual(0, claimed["seconds"])
        self.assertEqual("validation failed", stopped["reason"])
        self.assertNotIn("reason", claimed)
        self.assertNotIn("slug", claimed)
        self.assertEqual("o/r", landed["slug"])

    def test_a_restart_after_three_rounds_starts_the_next_build_one_level_up(self):
        run = Scripted(reply("built"), reply("fixed"), reply("again"), reply("once more"))
        out = self.loop(run, [(False, "a"), (False, "b"), (False, "c"), (False, "c")], model_name="haiku")
        self.assertFalse(out["done"])
        self.assertEqual(["haiku", "haiku", "sonnet"], run.models[:3])
        self.assertEqual("sonnet", agent_loop.restart_model("s1", "haiku"))

    def test_a_build_that_stopped_before_its_third_round_does_not_escalate_a_restart(self):
        rows = [{"story": "story-7", "round": r, "model": "haiku"} for r in (1, 2, 1)]
        (self.home / "run-log.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
        self.assertEqual("haiku", agent_loop.restart_model("story-7", "haiku"))
        self.assertEqual("haiku", agent_loop.restart_model("story-8", "haiku"))
        rows = [{"story": "story-12", "round": r, "slug": "o/a"} for r in (1, 2, 3)]  # #1860
        (self.home / "run-log.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
        self.addCleanup(agent_loop.STORY_SLUG.pop, "story-12", None)
        for slug, model in (("o/b", "haiku"), ("o/a", "sonnet")):
            agent_loop.STORY_SLUG["story-12"] = slug
            self.assertEqual(model, agent_loop.restart_model("story-12", "haiku"))

    def test_a_builder_that_landed_and_removed_its_worktree_ends_the_loop_without_validation(self):
        def lands(prompt, cwd, **kw):
            shutil.rmtree(self.repo)  # the landed story's worktree is gone
            return reply("Landed.")

        out = agent_loop.run_loop("do it", self.repo, "s1", run=lands, say=lambda *_: None)  # the default check, which needs a command
        self.assertEqual((True, 1, "Landed."), (out["done"], out["rounds"], out["summary"]))
        self.assertEqual((False, agent_loop.NO_VALIDATION), agent_loop.validate(self.repo))

    def test_a_worktree_that_lost_its_validate_script_is_not_read_as_done(self):
        """#1011: the directory is still there, so a missing script means nothing checked the result."""
        def deletes(prompt, cwd, **kw):
            (self.repo / "scripts" / "validate.sh").unlink(missing_ok=True)
            return reply("Done.")

        out = agent_loop.run_loop("do it", self.repo, "s1", run=deletes, say=lambda *_: None)
        self.assertFalse(out["done"])

    def test_a_passing_validation_ends_the_loop_in_one_round(self):
        out = self.loop(Scripted(reply("All done."), reply("PASS")), [(True, "")])
        self.assertEqual((True, 1, 10, "All done."), (out["done"], out["rounds"], out["tokens"], out["summary"]))

    def test_the_loop_tells_the_model_not_to_poll(self):
        seen = {}

        def run(prompt, cwd, **kw):
            if kw["session"].endswith("-review"):
                return reply("PASS")
            seen.update(kw)
            return reply()

        self.loop(run, [(True, "")])
        self.assertIn("never poll", seen["system"])
        self.assertIn("run neither", seen["system"])
        self.assertIn("run the test files that name a function you changed, found by grep",
                      seen["system"])
        self.assertEqual(1, seen["system"].count(standard.text("build")))  # the rules and the builder's section, once
        self.assertIn("`Removes tests: file::test`", seen["system"])  # declared up front
        self.assertEqual(agent_loop.BUILD_TURNS, seen["max_turns"])
        self.assertIn(f"python3 {shlex.quote(str(REPO_ROOT / 'scripts' / 'lib' / 'smoke_runner.py'))} . FILE...", seen["system"])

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

    def test_a_failing_gate_starts_one_short_fix_session_with_the_story_the_diff_and_the_last_60_lines(self):
        run = Scripted(reply(session_id="c1"), reply(session_id="c2"), reply("PASS"))
        tail = "\n".join(f"line {i}" for i in range(100))
        with mock.patch.object(agent_loop, "branch_diff", return_value="THE DIFF"):
            out = self.loop(run, [(False, agent_loop.gate_tail(tail)), (True, "")])
        self.assertEqual((True, 2), (out["done"], out["rounds"]))
        self.assertEqual(["", ""], run.resumes[:2])  # the fix session is fresh, so it does not carry the builder's context
        for part in ("do it", "THE DIFF", "line 99", "line 40"):
            self.assertIn(part, run.prompts[1])
        self.assertNotIn("line 39\n", run.prompts[1])

    def test_a_refused_call_stops_the_loop_with_its_reason(self):
        out = self.loop(Scripted(model.ModelError("The call was refused. Over its budget.")), [])
        self.assertEqual((False, 0), (out["done"], out["rounds"]))
        self.assertIn("Over its budget", out["reason"])

    def test_a_repo_with_no_validation_script_stops_after_one_round_unverified_and_says_nothing_checked_it(self):
        (self.repo / "scripts" / "validate.sh").unlink()
        out = self.loop(Scripted(reply()), [])
        self.assertFalse(out["done"])
        self.assertIn("nothing checked", out["reason"])

    def test_a_routine_story_that_removes_tests_is_read_and_the_brief_asks_about_each(self):  # #1484
        briefs = []

        def run(prompt, cwd, **kw):
            briefs.append(prompt)
            return {"code": 0, "text": "PASS", "structured": {"verdict": "pass"}, "tokens": 1, "session_id": "c1"}

        with mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(self.home)}), mock.patch.object(agent_loop, "validation_command", return_value=["true"]):
            for task in ("A routine story", f"A trim story\nRemoves tests: {NAMED}\n"):
                agent_loop.run_loop(task, self.home, "s1", run=run, check=lambda cwd: (True, ""), say=lambda *_: None, review_mode="none")
        self.assertEqual(3, len(briefs), "one build for the routine story, a build and a read for the other")
        self.assertIn(NAMED, briefs[2])
