"""The agent loop: scripts/lib/agent_loop.py, driven by a scripted Claude Code and a scripted validation."""

import functools
import json
import os
import shlex
import shutil
import signal
import subprocess
import sys
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))  # so `-m unittest tests.test_agent_loop` finds _support
from _support import REPO_ROOT, git, quiet, scratch_repo, temp_dir  # noqa: E402
import test_drain  # noqa: E402  its fake drain and the helpers of the judging tests

sys.path.insert(0, str(REPO_ROOT / "scripts"))
from lib import agent_loop, cmd_dispatch, cmd_drain, cmd_owner, cmd_status, intake, model, settle_stopped  # noqa: E402


def reply(text="done", code=0, tokens=10, session_id="c1"):
    return {"code": code, "text": text, "tokens": tokens, "session_id": session_id}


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
    """#1290: the runner's pass is recorded so land never repeats it, and every story runs the repo's --quick validation when it has one."""

    def setUp(self):
        self.repo = temp_dir(self)
        (self.repo / "scripts").mkdir()
        self.script = self.repo / "scripts" / "validate.sh"
        self.script.write_text("exit 0\n")

    def argv(self, code=0):
        ran = agent_loop.subprocess.CompletedProcess([], code, "ok", "")
        with mock.patch.object(agent_loop.run_scope, "run", return_value=ran) as run, mock.patch.object(agent_loop.validated, "record") as record:
            agent_loop.validate(self.repo)
        return run.call_args.args[0], record

    def test_a_pass_is_recorded_for_the_worktree_and_a_failure_is_not(self):
        self.assertEqual(1, self.argv()[1].call_count)
        self.assertEqual(0, self.argv(code=1)[1].call_count)

    def test_the_repo_validation_runs_directly_with_no_queue_in_front(self):
        self.assertEqual(["bash", "scripts/validate.sh"], self.argv()[0][:2])
        self.assertNotIn("queue", self.argv()[0])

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
        for patcher in (mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(self.home)}), mock.patch.object(agent_loop.validated, "record"),
                        mock.patch.object(agent_loop.os, "getloadavg", return_value=(2.456, 9.0, 9.0))):
            patcher.start()
            self.addCleanup(patcher.stop)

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
        self.assertEqual({"check": "validation", "story": "story-17", "slug": "owner/widgets", "waited": 0, "exit": 0, "load": 2.46, "tests": 41,
                          "processes": 3, "processes_most": 6, "processes_set_by": "available memory"}, row)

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
            return (cmd_status.run_log(), cmd_status.kept_rows(), intake.counted_validations(intake.run_rows(), "widgets", "owner/widgets"),
                    agent_loop.restart_model("story-17", "sonnet"), agent_loop.logged_spend("story-17", "owner/widgets"))

        before = read()
        self.validate(code=1)
        self.assertEqual(4, len(self.rows()))
        self.assertEqual(before, read())  # the status digest reads cmd_status.run_log too

    def test_a_run_log_that_cannot_be_written_leaves_the_result_unchanged(self):
        (self.home / "run-log.jsonl").mkdir()
        code, tail = self.validate("done\n", code=3)
        self.assertEqual((3, "done"), (code, tail))


class TestValidationTurns(unittest.TestCase):
    """#1714: a computer runs only as many validations as it has turns."""

    def setUp(self):
        self.repo, self.home, self.said, self.now = repo_with_validation(self, f'test -n "${agent_loop.TURN_MARK}"\n'), temp_dir(self), [], 0.0
        for patcher in (mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(self.home)}), mock.patch.object(agent_loop, "turns", return_value=1),
                        mock.patch.object(agent_loop.validated, "record")):
            patcher.start()
            self.addCleanup(patcher.stop)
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
    """#1714: one turn under 16 cores or 16 GB, else the smaller of cores and GB over 8, at most 4."""

    def test_the_turns_follow_the_cores_and_the_memory(self):
        for cores, gb, expected in ((8, 8, 1), (15, 64, 1), (64, 15, 1), (16, 16, 2), (24, 64, 3), (64, 24, 3), (32, 32, 4), (128, 512, 4)):
            with self.subTest(cores=cores, gb=gb), mock.patch.object(agent_loop.os, "cpu_count", return_value=cores), \
                    mock.patch.object(agent_loop.os, "sysconf", side_effect={"SC_PAGE_SIZE": 4096, "SC_PHYS_PAGES": gb * 2**18}.get):
                self.assertEqual(expected, agent_loop.turns())
        with mock.patch.object(agent_loop.os, "cpu_count", return_value=64), mock.patch.object(agent_loop.os, "sysconf", side_effect=OSError):
            self.assertEqual(1, agent_loop.turns())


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
        patcher = mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(self.home)})
        patcher.start()
        self.addCleanup(patcher.stop)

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
        agent_loop.append_run_log({"story": "story-1", "round": 1, "cost_usd": 0.5})
        agent_loop.log_round("story-1", 2, "haiku", {"session_id": ""}, kind="build")
        self.assertEqual([None, None], [json.loads(line).get("session") for line in agent_loop.run_log_lines()])


OLD_BODY = """**As the owner**, I want the thing to print its name, so that I can tell it ran.

```gherkin
Feature: Thing
  Scenario: Runs
    Given a thing
    When it runs
    Then it prints a name that nothing can know
```

Epic: #9
Blocked by: none.
Priority: P0. Size: S. Work type: Story.

Existing coverage checked: a search for the thing found none. The second opinion agreed.

**Check before landing**
- `python3 -m unittest tests.test_thing -q`

Fit: a user and a maintainer both see the name, and a failure shows in the output.

Files area: scripts/thing.py
"""
NEW_BODY = OLD_BODY.replace("a name that nothing can know", "its file name").strip()


def rewrite(body=NEW_BODY):
    return {"verdict": "findings", "text": f"VERDICT: rewrite\nRECOMMENDED: Name the file.\nREASON: No build can know the name.\nNEW BODY:\n{body}"}


def second_opinion(verdict="agree", reason="It asks no less.", **lines):
    return test_drain.judgement(verdict, "", reason, **lines)


class RewriteIo(test_drain.SettleIo):
    """A SettleIo whose REST write replaces a story's body, as a fresh row, which each read of GitHub gives."""

    refuse = False

    def __init__(self, body=OLD_BODY, **story):
        super().__init__([test_drain.issue(1, body, **{"status": "Backlog", **story})])
        self.writes, self.cards = [], []

    def body(self):
        return self.issues[0]["body"]

    def edit(self, **fields):
        self.issues[0] = {**self.issues[0], **fields}

    def write(self, args):
        if not self.refuse:
            self.writes.append(args)
            self.edit(body=args[-1].removeprefix("body="))
        return subprocess.CompletedProcess(args, int(self.refuse), "", "")


class TestRewrite(unittest.TestCase):
    """#1657: a rewrite is checked by a second fake reviewer and applied."""

    setUp, stop, review, settle, queued = (vars(test_drain.SettleStopped)[name] for name in ("setUp", "stop", "review", "settle", "queued"))

    def judge(self, io, *replies, may=True):
        """Stop story 1 and judge it, with the replies in the order the reviewers are asked. A callable reply runs when it is asked."""
        left = iter(replies or (rewrite(), second_opinion()))
        self.replies["story-1"] = lambda: (lambda said: said() if callable(said) else said)(next(left))
        self.repo.pop("judgements", None)
        self.asked.clear()
        self.stop(1)
        return self.settle(io, may)

    def assertKept(self, io, body=OLD_BODY):
        self.assertEqual((body, [], []), (io.body(), io.writes, io.cards))

    def test_an_agreed_rewrite_replaces_the_body_at_any_priority_and_returns_the_story_to_ready(self):
        for priority in ("P0", "P1", "P2"):
            with self.subTest(priority):
                io = RewriteIo(OLD_BODY.replace("P0", priority))
                self.repo.pop("rewrites", None)
                self.assertEqual([1], self.judge(io, rewrite(NEW_BODY.replace("P0", priority)), second_opinion()))
                self.assertEqual(NEW_BODY.replace("P0", priority) + "\n", io.body())
                self.assertEqual((1, [(1, {"status": "Ready"})], []), (len(io.writes), io.cards, self.queued()))
                ((_, comment),) = io.comments
                for part in (cmd_drain.JUDGED, "Reason: No build can know the name.", "Second reviewer: It asks no less."):
                    self.assertIn(part, comment)
                self.assertEqual([{"story": 1, "what": "Name the file."}], self.repo["rewrites"])
                (_, task, _, first), (_, again, said, check) = self.asked
                self.assertEqual((settle_stopped.JUDGE_BRIEF, settle_stopped.CHECK_BRIEF, 1), (first["brief"], check["brief"], check["attempts"]))
                self.assertEqual(task, again)
                for part in ("failed validation the same way", "No build can know the name.", "its file name"):
                    self.assertIn(part, said)

    def test_a_security_storys_body_is_unchanged_and_the_owner_gets_the_question(self):
        io = RewriteIo(labels=["security"])
        self.assertEqual([], self.judge(io))
        self.assertEqual(1, len(self.asked))
        self.assertKept(io)
        (item,) = self.queued()
        self.assertEqual(("settle:o/r#1", "permission", "Name the file."), (item["key"], item["category"], item["recommend"]))
        self.assertIn("labelled security", item["step"])
        self.assertIn("The body is unchanged, since the story is labelled security.", io.comments[0][1])

    def test_a_second_reviewer_that_disagrees_or_gives_no_verdict_leaves_the_body_and_asks_the_owner(self):
        replies = {"disagrees": second_opinion("disagree", "It asks less."), "no reply": {"verdict": "none", "text": "claude exited 1."},
                   "no verdict": {"verdict": "findings", "text": "Looks fine."}, "no reason": second_opinion(reason=""), "a disagreement with no category": second_opinion("disagree", category="none"),
                   "a condition": second_opinion("agree if the limit stays"), "a secret": second_opinion(reason="password: hunter2")}
        for name, reply in replies.items():
            with self.subTest(name):
                cmd_owner.path().unlink(missing_ok=True)
                io = RewriteIo()
                self.assertEqual([], self.judge(io, rewrite(), reply))
                self.assertKept(io)
                self.assertEqual([("settle:o/r#1", "permission")], [(i["key"], i["category"]) for i in self.queued()])
                self.assertNotIn("hunter2", json.dumps([io.comments, self.queued(), self.repo]))

    def test_a_rewrite_that_loosens_a_gate_is_refused_by_code_and_the_comment_says_why(self):
        def put(old, new):
            self.assertIn(old, NEW_BODY)
            return NEW_BODY.replace(old, new)

        after_epic = lambda line: put("Epic: #9", f"Epic: #9\n{line}")
        cases = [(put("Epic: #9", "Epic: #8"), "changes Epic"),
                 (put("Blocked by: none.", "Blocked by: #3"), "changes Blocked by"),
                 (put("Priority: P0", "Priority: P2"), "changes Priority"),
                 (after_epic("Priority P2"), "changes Priority"),
                 (put("Size: S", "Size: XS"), "changes Size"),
                 (put("Work type: Story", "Work type: Epic"), "changes Work type"),
                 (after_epic("Removes tests: tests/test_thing.py::test_name"), "changes Removes tests"),
                 (after_epic("Renames: thing -> item"), "changes Renames"),
                 (after_epic("Creates:\nscripts/other.py"), "changes Creates"),
                 (put("tests.test_thing -q", "tests.test_other -q"), "changes the Check before landing section"),
                 (put("Scenario: Runs", "Scenario: Starts"), "drops the scenario Runs"),
                 (put("Files area: scripts/thing.py", "Files area: scripts/other.py"), "drops scripts/thing.py from the Files area"),
                 (put("scripts/thing.py", "scripts/thing.py, a.py, b.py, c.py, d.py, e.py"), "Files area names 6 code files"),
                 (put("Existing coverage checked:", "Checked:"), "fails the format check: Existing coverage checked line")]
        for body, why in cases:
            with self.subTest(why):
                io = RewriteIo()
                self.assertEqual([], self.judge(io, rewrite(body)))
                self.assertEqual(1, len(self.asked))
                self.assertKept(io)
                self.assertIn(why, io.comments[0][1])
                self.assertEqual([], self.queued())

    def test_a_check_section_that_runs_into_the_files_area_still_lets_a_path_be_added(self):
        body = OLD_BODY.replace("Fit: a user and a maintainer both see the name, and a failure shows in the output.\n\n", "") + "Fit: both see it.\n"
        io = RewriteIo(body)
        self.assertEqual([1], self.judge(io, rewrite(body.replace("scripts/thing.py", "scripts/thing.py, scripts/name.py")), second_opinion()))

    def test_added_owner_scope_is_refused_and_queued_under_its_category(self):
        for verdict in ("disagree", "agree"):
            with self.subTest(verdict):
                cmd_owner.path().unlink(missing_ok=True)
                io = RewriteIo()
                self.assertEqual([], self.judge(io, rewrite(), second_opinion(verdict, "It buys a licence.", category="spending")))
                self.assertKept(io)
                self.assertEqual(["spending"], [item["category"] for item in self.queued()])
        for added in ("release", "permission", "spending", "deleting", "public change", "account change", "write outside the repos in scope"):
            self.assertIn(added, settle_stopped.CHECK_BRIEF)
        self.assertIn("names five code files at most", settle_stopped.JUDGE_BRIEF)

    def test_a_body_that_changed_during_the_reviews_gets_no_write(self):
        for verdict in ("agree", "disagree"):
            with self.subTest(verdict):
                io = RewriteIo()
                self.assertEqual([], self.judge(io, rewrite(), lambda: io.edit(body="Edited.") or second_opinion(verdict)))
                self.assertEqual(("Edited.", [], [], [], []), (io.body(), io.writes, io.cards, io.comments, self.queued()))
                self.assertIn("body changed", self.repo["judgements"]["1"]["outcome"])

    def test_a_security_label_added_during_the_second_review_stops_the_rewrite(self):
        io = RewriteIo()
        self.assertEqual([], self.judge(io, rewrite(), lambda: io.edit(labels=[{"name": "security"}]) or second_opinion()))
        self.assertKept(io)
        self.assertEqual(1, len(self.queued()))

    def test_a_rewritten_story_that_stops_again_is_not_rewritten_twice(self):
        io = RewriteIo()
        self.judge(io)
        for new_run in (False, True):
            if new_run:
                self.repo = {"name": "r", "slug": "o/r"}
                self.record["repos"] = [self.repo]
            self.stop(1)
            self.assertEqual([], self.settle(io))
        self.assertEqual((2, 1, 1), (len(self.asked), len(io.writes), len(io.cards)))
        self.assertEqual(["settle-again:o/r#1"], [i["key"] for i in self.queued()])

    def test_a_spent_run_starts_no_second_reviewer_and_leaves_the_body(self):
        io, room = RewriteIo(), iter([True, False])
        self.replies["story-1"] = rewrite()
        self.stop(1)
        self.assertEqual([], settle_stopped.settle(self.record, self.repo, io, lambda: next(room), review=self.review, say=self.said.append))
        self.assertEqual(1, len(self.asked))
        self.assertKept(io)
        self.assertIn("no second reviewer started", io.comments[0][1])

    def test_both_calls_are_logged_toward_the_storys_spend_and_its_limit_stops_the_second(self):
        self.addCleanup(agent_loop.SPEND.pop, "story-1", None)
        for cost, calls in ((0.5, 2), (agent_loop.BACKSTOP, 1)):
            with self.subTest(cost=cost):
                mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(temp_dir(self))}).start()
                run = Scripted({**reply(rewrite()["text"]), "cost_usd": cost}, {**reply(second_opinion()["text"]), "cost_usd": 0.25})
                io = RewriteIo()
                self.repo.pop("judgements", None)
                self.stop(1)
                settle_stopped.settle(self.record, self.repo, io, lambda: True, review=functools.partial(agent_loop.review, run=run), say=self.said.append)
                self.assertEqual((calls, calls - 1), (len(run.prompts), len(io.writes)))
                self.assertEqual(cost + 0.25 * (calls - 1), agent_loop.logged_spend("story-1", "o/r"))

    def test_a_stop_only_the_owner_may_lift_gets_no_rewrite(self):
        for name, note, row in (("saved work", f"{cmd_drain.SAVED} story/1.", {}), ("a policy ask", "", {"reason": f"{cmd_drain.POLICY}: it asked."})):
            with self.subTest(name):
                io = RewriteIo()
                io.notes[1] = test_drain.said(note) if note else []
                self.repo.pop("judgements", None)
                self.replies["story-1"] = rewrite()
                self.asked.clear()
                self.stop(1, **row)
                self.assertEqual([], self.settle(io))
                self.assertEqual(1, len(self.asked))
                self.assertKept(io)

    def test_a_body_github_refuses_moves_no_card_and_the_story_says_so(self):
        io = RewriteIo()
        io.refuse = True
        self.assertEqual([], self.judge(io))
        self.assertKept(io)
        self.assertIn("GitHub refused the new body", io.comments[-1][1])
        self.assertNotIn("rewrites", self.repo)

    def test_a_rewrite_needs_its_new_body_and_no_line_of_it_is_read_as_the_replys(self):
        self.assertIsNone(settle_stopped.parse("VERDICT: rewrite\nRECOMMENDED: x\nREASON: y"))
        self.assertIsNone(settle_stopped.parse("VERDICT: rewrite\nRECOMMENDED: x\n**NEW BODY:**\nREASON: the body's own"))
        found = settle_stopped.parse("VERDICT: rewrite\nRECOMMENDED: x\nREASON: y\nNEW BODY:\nCATEGORY: kept\n")
        self.assertEqual(("CATEGORY: kept", False), (found["body"], "category" in found))


class TestSplit(unittest.TestCase):
    """#2042: a stop that reports items done keeps its finished part and files the rest as stories of at most 20 scenarios, and no reviewer starts for it."""

    setUp, stop, review, settle = (vars(test_drain.SettleStopped)[name] for name in ("setUp", "stop", "review", "settle"))

    def test_a_stop_reporting_items_done_is_split_and_a_stop_with_none_done_is_judged_as_before(self):
        scenarios = "".join(f"  Scenario: Runs {i}\n    Given a thing\n    When it runs\n    Then it prints {i}\n" for i in range(50))
        body = OLD_BODY.replace("  Scenario: Runs\n    Given a thing\n    When it runs\n    Then it prints a name that nothing can know\n", scenarios)
        io = test_drain.SettleIo([test_drain.issue(1, body, status="Backlog"), test_drain.issue(2, status="Backlog"), test_drain.issue(3, OLD_BODY, status="Backlog")])
        self.stop(1, reason="Drain blocked: the builder stopped.\n\nThe builder's report:\n5 of 50 items done, then it ran out of turns.")
        self.stop(2, reason="Drain stopped: 0 of 50 items done, and the rounds failed.")
        self.stop(3, reason="Drain stopped: 1 of 1 items done, and nothing is left.")
        filed = []

        def file_story(slug, root, title, text, gh, **kw):
            filed.append((title, text))
            return 100 + len(filed)

        with mock.patch.object(settle_stopped.intake, "file_story", side_effect=file_story):
            self.assertEqual([], self.settle(io))
        self.assertEqual(["Story 1 (part 1 of 3)", "Story 1 (part 2 of 3)", "Story 1 (part 3 of 3)"], [title for title, _ in filed])
        self.assertEqual([20, 20, 5], [text.count("  Scenario:") for _, text in filed])  # each names at most 20 items
        for _, text in filed:
            self.assertIn("Blocked by: none.", text)  # the parts inherit the story's Blocked by line and add none
        self.assertFalse(any(f"Scenario: Runs {i}\n" in text for _, text in filed for i in range(5)))  # the finished items are not filed again
        self.assertIn("Scenario: Runs 5\n", filed[0][1])
        ((_, comment),) = [c for c in io.comments if c[0] == 1]
        self.assertTrue(comment.startswith(settle_stopped.SPLIT))
        self.assertIn("finished 5 of 50 items", comment)
        self.assertIn("#101, #102, #103", comment)
        self.assertIn((1, {"status": "Backlog"}), io.cards)
        self.assertEqual(["story-2", "story-3"], [a[0] for a in self.asked])  # a stop with none done, or with nothing left, is judged as before


class TestExitOne(unittest.TestCase):
    """#877: a session that stops on the turn cap or the timeout is resumed once, and every non-zero exit records the CLI's own stop reason and stderr."""

    def setUp(self):
        self.repo, self.home = repo_with_validation(self), temp_dir(self)
        for patcher in (mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(self.home)}), mock.patch.dict(agent_loop.SPEND, clear=True)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def loop(self, run, **kw):
        return agent_loop.run_loop("do it", self.repo, "story-1", run=run, check=lambda cwd: (True, ""), say=lambda *_: None, model_name="haiku", **kw)

    def rows(self):  # the builder's rounds only, since the reader writes its own rows
        return [r for r in (json.loads(l) for l in (self.home / "run-log.jsonl").read_text().splitlines()) if "round" in r and not r["story"].endswith("-review")]

    def test_the_turn_cap_resumes_the_same_session_once_and_logs_both_calls(self):
        run = Scripted({**reply("", code=1, session_id="sess"), "stop": "max_turns", "stderr": ""}, reply("committed", session_id="sess"), reply("PASS"))
        out = self.loop(run)
        self.assertTrue(out["done"])
        self.assertEqual(["", "sess"], [r or "" for r in run.resumes[:2]])  # the builder's two calls, then the reader's
        self.assertIn("Continue from where you left off", run.prompts[1])
        rows = self.rows()
        self.assertEqual(("max_turns", False, ""), (rows[0]["stop"], rows[0]["resumed"], rows[1]["stop"]))
        self.assertTrue(rows[1]["resumed"])

    def costs(self, stopped, report):
        """The costs of the two rows of a build stopped at its turn limit and resumed. `stopped` may be an exception, such as a timeout."""
        if not isinstance(stopped, Exception):
            stopped = {**reply("", code=1), "stop": "max_turns", "cost_usd": stopped}
        self.loop(Scripted(stopped, {**reply("committed"), "cost_usd": report}), review_mode="none")
        return [r["cost_usd"] for r in self.rows()]

    def test_a_resume_after_the_turn_limit_records_only_what_it_added(self):  # #1759
        first, second = self.costs(2.00, 2.30)
        self.assertEqual(2.00, first)
        self.assertAlmostEqual(0.30, second)
        self.assertAlmostEqual(2.30, agent_loop.logged_spend("story-1", "o/r"))

    def test_a_resume_after_the_time_limit_records_the_reported_cost(self):  # #1759
        self.assertEqual([None, 2.30], self.costs(model.ModelTimeout("slow", "c1"), 2.30))

    def test_a_report_below_the_earlier_cost_is_recorded_as_reported(self):  # #1759
        self.assertEqual([2.00, 0.30], self.costs(2.00, 0.30))

    def test_a_round_that_resumes_nothing_records_its_cost(self):  # #1759
        capped = {**reply("", code=1), "stop": "max_turns", "cost_usd": 2.00}
        checks = [(False, "a"), (True, "")]  # the fix round after the resumed one is a new session
        agent_loop.run_loop("do it", self.repo, "story-1", run=Scripted(capped, {**reply(), "cost_usd": 2.30}, {**reply(), "cost_usd": 2.50}),
                            check=lambda cwd: checks.pop(0), say=lambda *_: None, model_name="haiku", review_mode="none")
        self.assertEqual(2.50, self.rows()[-1]["cost_usd"])

    def test_a_second_turn_cap_ends_the_round_and_the_reason_names_the_cause(self):
        capped = {**reply("", code=1, session_id="sess"), "stop": "max_turns", "stderr": "boom"}
        run = Scripted(capped, capped)  # the reader never runs, since the story never passed validation
        out = self.loop(run)
        self.assertFalse(out["done"])
        self.assertEqual(2, len(run.prompts))
        self.assertIn("stop reason max_turns after one resume", out["reason"])
        self.assertIn("stderr: boom", out["reason"])

    def test_a_timeout_resumes_the_session_the_run_started(self):
        run = Scripted(model.ModelTimeout("claude -p ran past 900 seconds and was stopped.", "sid-9"), reply("committed", session_id="sid-9"), reply("PASS"))
        out = self.loop(run)
        self.assertTrue(out["done"])
        self.assertEqual(["", "sid-9"], [r or "" for r in run.resumes[:2]])  # the builder's two calls, then the reader's
        self.assertEqual("timeout", self.rows()[0]["stop"])

    def test_a_second_timeout_gives_up(self):
        run = Scripted(model.ModelTimeout("slow", "sid-9"), model.ModelTimeout("slow", "sid-9"))
        out = self.loop(run)
        self.assertFalse(out["done"])
        self.assertIn("resumed once", out["reason"])

    def test_any_other_exit_is_not_resumed_and_keeps_its_stop_reason_and_stderr(self):
        run = Scripted({**reply("", code=1), "stop": "error_during_execution", "stderr": "auth expired"})
        out = self.loop(run)
        self.assertEqual(1, len(run.prompts))
        self.assertEqual((False, 1), (out["done"], out["rounds"]))
        self.assertEqual("claude exited 1 in round 1, stop reason error_during_execution. stderr: auth expired", out["reason"])
        self.assertEqual(("error_during_execution", "auth expired"), (self.rows()[0]["stop"], self.rows()[0]["stderr_tail"]))
        self.assertNotIn("usage_limit", out)  # #1299

    def test_a_usage_limit_error_is_not_resumed_and_is_flagged(self):  # #1299
        run = Scripted({**reply("Claude AI usage limit reached|1700000000", code=1), "stop": "", "stderr": ""})
        out = self.loop(run)
        self.assertEqual((1, False, True), (len(run.prompts), out["done"], out["usage_limit"]))
        self.assertIn("usage limit", out["reason"])


NY = ZoneInfo("America/New_York")
NOON = datetime(2026, 11, 29, 12, 0, tzinfo=NY).timestamp()  # the moment a reset is read at
LIMITS = ("Claude AI usage limit reached|1700000000",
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
        patcher = mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(self.home)})
        patcher.start()
        self.addCleanup(patcher.stop)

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
        self.assertEqual(1700000000, self.loop(run)["reset"])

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
                ("Claude AI usage limit reached|1700000000", 1700000000),
                ("resets 3:45pm (America/New_York)", datetime(2026, 11, 29, 15, 45, tzinfo=NY)),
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
                        "resets 25:00 (UTC)", "resets 3 (UTC)", "resets Foo 4 at 1pm (UTC)", "resets Nov 31 at 1pm (UTC)", "resets soon (UTC)"):
            with self.subTest(message=message):
                self.assertIsNone(agent_loop.reset_time(message, NOON))
                self.assertEqual({"usage_limit": True}, agent_loop.usage_limit(reply(f"Weekly limit reached. {message}", code=1)))


class TestTimedOutUsage(unittest.TestCase):
    """#1553: a session stopped at its time limit records the tokens its transcript holds from that run."""

    def setUp(self):
        self.repo, self.home, self.user = repo_with_validation(self), temp_dir(self), temp_dir(self)
        self.path = self.user / ".claude" / "projects" / "-repo" / "sid-9.jsonl"
        self.path.parent.mkdir(parents=True)
        patcher = mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(self.home), "HOME": str(self.user)})
        patcher.start()
        self.addCleanup(patcher.stop)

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
        return [r for r in map(json.loads, (self.home / "run-log.jsonl").read_text().splitlines()) if "round" in r]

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

    def test_a_second_timeout_counts_only_the_resumed_runs_messages(self):
        first, second = self.loop(self.times_out(("a", 10)), self.times_out(("b", 20)))
        self.assertEqual([(10, 11, 12, 13), (20, 21, 22, 23)], [self.counts(first), self.counts(second)])

    def test_with_no_readable_transcript_the_row_says_the_usage_is_unknown(self):
        for case in ("absent", "unreadable"):
            with self.subTest(case=case):
                if case == "unreadable":
                    self.path.mkdir()
                row = self.loop(self.times_out(), lambda: reply("committed", session_id="sid-9"))[-2]
                self.assertEqual(((0, 0, 0, 0), True), (self.counts(row), row.get("usage_unknown")))

    def test_a_timed_out_reader_records_its_tokens_too(self):
        out = agent_loop.review("the story", self.repo, "story-1", "gate", run=lambda *a, **kw: self.times_out(("a", 10))(), say=lambda *_: None, attempts=1)
        row = next(r for r in map(json.loads, (self.home / "run-log.jsonl").read_text().splitlines()) if "round" in r)
        self.assertEqual(("none", "timeout", (10, 11, 12, 13)), (out["verdict"], row["stop"], self.counts(row)))


class TestStoryLines(unittest.TestCase):
    """#1552: with several stories building at once, each round and review line says when it was written and which story it is."""

    def setUp(self):
        self.repo = temp_dir(self)
        scratch_repo(self.repo, branch="main")
        repo_with_validation(self, repo=self.repo)
        patcher = mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(temp_dir(self))})
        patcher.start()
        self.addCleanup(patcher.stop)

    def said(self, session):
        """Every line of a build that fails validation once, passes and is read, with one reader attempt that says nothing."""
        lines, checks = [], iter([(False, "bad"), (True, "")])
        run = Scripted(reply("built\nin two lines"), reply("fixed"), reply(""), reply("PASS"))
        agent_loop.run_loop("do it", self.repo, session, run=run, check=lambda cwd: next(checks), say=lines.append)
        return "\n".join(lines).splitlines()

    def test_every_line_of_a_round_or_a_review_starts_with_the_time_and_its_story(self):
        for n in (7, 8):
            lines = self.said(f"story-{n}")
            for line in lines:
                self.assertRegex(line, rf"^\d\d:\d\d:\d\d #{n} ")
            self.assertEqual(["Round 1: built", "in two lines", "Round 1: validation failed.", "Round 2: fixed",
                              "Review: no verdict on attempt 1. The reader replied with nothing.", "Review: pass."], [line.split(" ", 2)[2] for line in lines])

    def test_a_session_that_is_no_storys_speaks_with_no_prefix(self):
        self.assertEqual("Round 1: built", self.said("bug-intake")[0])


class TestRunLog(unittest.TestCase):
    """#878, #909, #976: a run-log line holds the CLI's usage, cost and stop reason and the start size, which is the first call's context and never the session's total."""

    def setUp(self):
        self.repo, self.home = repo_with_validation(self), temp_dir(self)
        patcher = mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(self.home)})
        patcher.start()
        self.addCleanup(patcher.stop)
        no_transcript = mock.patch.object(agent_loop, "start_size", return_value=None)
        no_transcript.start()
        self.addCleanup(no_transcript.stop)

    def rows(self):  # the builder's rounds only, since the reader writes its own rows
        return [r for r in (json.loads(line) for line in (self.home / "run-log.jsonl").read_text().splitlines()) if "round" in r and not r["story"].endswith("-review")]

    def test_the_first_round_logs_the_first_call_size_and_never_the_session_total(self):
        said = []
        usage = {"input": 3, "output": 4, "cache_read": 0, "cache_write": 99_000}
        with mock.patch.object(agent_loop, "start_size", return_value=31_000) as start:
            out = agent_loop.run_loop("do it", self.repo, "story-1", run=Scripted({**reply(), "usage": usage}, reply("PASS")), check=lambda cwd: (True, ""), say=said.append)
        row = self.rows()[0]
        self.assertEqual(("c1",), start.call_args[0])
        self.assertEqual((31_000, 99_000, 3, 4), (row["start_tokens"], row["cache_write"], row["input"], row["output"]))
        self.assertTrue({"cost_usd", "stop"} <= set(row))
        self.assertNotIn("start_tokens", out)
        self.assertFalse(any("limit" in line for line in said))

    def test_a_first_round_with_no_transcript_logs_no_start_size_rather_than_a_guess(self):
        agent_loop.run_loop("do it", self.repo, "story-1", run=Scripted({**reply(), "usage": {"cache_write": 99_000}}, reply("PASS")), check=lambda cwd: (True, ""), say=lambda line: None)
        self.assertNotIn("start_tokens", self.rows()[0])

    def test_a_later_round_logs_no_start_size(self):
        run = Scripted({**reply(), "usage": {"cache_write": 900}}, {**reply(), "usage": {"cache_write": 50}}, reply("PASS"))
        with mock.patch.object(agent_loop, "start_size", return_value=900):
            agent_loop.run_loop("do it", self.repo, "story-1", run=run, check=lambda cwd, results=iter([(False, "x"), (True, "")]): next(results), say=lambda line: None)
        self.assertEqual([900, None], [r.get("start_tokens") for r in self.rows()])

    def test_the_run_log_names_which_setup_each_start_ran(self):
        """#911: the two start sizes are told apart by the setup that ran, current or project."""
        with mock.patch.object(agent_loop, "start_size", return_value=900):
            agent_loop.run_loop("do it", self.repo, "story-1", run=Scripted({**reply(), "settings": "project", "usage": {"cache_write": 900}}, reply("PASS")),
                                check=lambda cwd: (True, ""), say=lambda line: None)
        row = self.rows()[0]
        self.assertEqual(("project", 900), (row["settings"], row["start_tokens"]))


class TestRunLogHistory(unittest.TestCase):
    """#1607: a roll keeps the older backup, and each new row names the commit that wrote it."""

    def setUp(self):
        self.home = temp_dir(self)
        patcher = mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(self.home)})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.log, self.backup = self.home / "run-log.jsonl", self.home / "run-log.jsonl.1"

    def full(self, name):
        return json.dumps({"story": name, "pad": "x" * agent_loop.LOG_CAP}) + "\n"

    def kept(self):
        return sorted((self.home / "backups").glob("run-log.jsonl.*"))

    def test_each_roll_keeps_the_older_backup_under_its_own_name_and_the_readers_see_the_two_live_files(self):
        self.backup.write_text(self.full("first"))
        self.log.write_text(self.full("second"))
        agent_loop.append_run_log({"story": "third"})
        self.assertEqual([self.full("first")], [p.read_text() for p in self.kept()])
        self.assertEqual(["second", "third"], [json.loads(line)["story"] for line in agent_loop.run_log_lines()])
        self.log.write_text(self.full("fourth"))
        agent_loop.append_run_log({"story": "fifth"})
        self.assertEqual([self.full("first"), self.full("second")], [p.read_text() for p in self.kept()])
        self.assertEqual(["fourth", "fifth"], [json.loads(line)["story"] for line in agent_loop.run_log_lines()])

    def test_the_first_roll_has_no_older_backup_to_keep(self):
        self.log.write_text(self.full("first"))
        agent_loop.append_run_log({"story": "second"})
        self.assertEqual([], self.kept())
        self.assertEqual(self.full("first"), self.backup.read_text())

    def test_a_backup_that_cannot_be_kept_is_not_overwritten_and_the_row_is_still_written(self):
        self.backup.write_text(self.full("first"))
        self.log.write_text(self.full("second"))
        (self.home / "backups").write_text("a file where the folder goes")
        agent_loop.append_run_log({"story": "third"})
        self.assertEqual(self.full("first"), self.backup.read_text())
        self.assertEqual("third", json.loads(self.log.read_text().splitlines()[-1])["story"])

    def test_a_log_rolled_with_no_keep_folder_replaces_its_backup_as_before(self):
        log = self.home / "drain-x.log"
        log.write_text("n" * (agent_loop.LOG_CAP + 1))
        log.with_name("drain-x.log.1").write_text("old")
        agent_loop.roll(log)
        self.assertFalse(log.exists())
        self.assertFalse((self.home / "backups").exists())

    def test_a_new_row_names_the_checkouts_commit_and_a_written_row_is_not_changed(self):
        old = '{"story": "old"}\n'
        self.log.write_text(old)
        agent_loop.append_run_log({"story": "new"})
        text = self.log.read_text()
        self.assertTrue(text.startswith(old))
        self.assertEqual(git(REPO_ROOT, "rev-parse", "HEAD").stdout.strip(), json.loads(text.splitlines()[-1])["commit"])


class TestStartSize(unittest.TestCase):
    """#976: the start size is the context of the session's first call, read from the first assistant line of its transcript and nothing after it."""

    def setUp(self):
        self.projects = temp_dir(self)
        (self.projects / "-repo").mkdir()
        self.path = self.projects / "-repo" / "s9.jsonl"

    def write(self, *lines):
        self.path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    def test_the_first_assistant_line_gives_the_context_and_later_calls_are_ignored(self):
        self.write(json.dumps({"type": "user", "message": {"role": "user", "content": "go"}}),
                   json.dumps({"type": "assistant", "message": {"role": "assistant", "usage": {"input_tokens": 2, "cache_read_input_tokens": 30_000, "cache_creation_input_tokens": 1_000, "output_tokens": 9}}}),
                   json.dumps({"type": "assistant", "message": {"role": "assistant", "usage": {"input_tokens": 5, "cache_read_input_tokens": 60_000}}}),
                   "not json at all")
        self.assertEqual(31_002, agent_loop.start_size("s9", self.projects))

    def test_a_transcript_with_no_assistant_usage_gives_no_start_size(self):
        self.write(json.dumps({"type": "user", "message": {"role": "user", "content": "go"}}))
        self.assertIsNone(agent_loop.start_size("s9", self.projects))

    def test_a_session_with_no_transcript_gives_no_start_size(self):
        self.assertIsNone(agent_loop.start_size("missing", self.projects))
        self.assertIsNone(agent_loop.start_size("", self.projects))


class TestLoop(unittest.TestCase):
    def setUp(self):
        self.repo = repo_with_validation(self)
        self.home = temp_dir(self)  # the run log goes here, never to the owner's real home
        env = mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(self.home)})
        env.start()
        self.addCleanup(env.stop)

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
        self.assertEqual(3 * agent_loop.COST_CEILING["M"], agent_loop.BACKSTOP)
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

    def test_the_board_size_sets_no_ceiling_of_its_own(self):  # #1513
        for table in (agent_loop.STORY_SIZE, agent_loop.SPEND):
            self.addCleanup(table.pop, "s1", None)
        agent_loop.STORY_SIZE["s1"], agent_loop.SPEND["s1"] = "XS", 4.60
        out = self.loop(Scripted(reply()), [(True, "")], review_mode="none")
        self.assertTrue(out["done"])

    def test_the_model_follows_the_size_and_only_a_design_label_takes_the_largest(self):
        self.assertEqual(["haiku", "haiku", "sonnet", "sonnet", "opus"],
                         [agent_loop.route(s)[0] for s in ("XS", "S", "M", "L")] + [agent_loop.route("M", [{"name": "design"}])[0]])

    def test_a_small_story_touching_landing_claims_gates_or_hooks_or_a_p0_starts_on_the_middle_model(self):
        for files, priority in ((["scripts/lib/cmd_land.py"], "P2"), (["scripts/lib/cmd_drain.py"], "P2"), (["scripts/lib/agent_loop.py", "docs/RULES.md"], "P2"),
                                (["scripts/lib/log_action.py"], "P2"), (["skills/backlog/scripts/complete_story.py"], "P2"), (["core/hooks/guard.py"], "P2"),
                                (["scripts/hooks/gh_guard.py"], "P2"), (["scripts/lib/policy.py"], "P2"), ([], "P0")):
            with self.subTest(files=files, priority=priority):
                self.assertEqual("sonnet", agent_loop.route("S", files=files, priority=priority)[0])

    def test_a_small_story_touching_only_docs_tests_or_one_command_starts_on_the_smallest_model(self):
        self.assertEqual("haiku", agent_loop.route("XS", files=["docs/RULES.md", "tests/test_cmd_status.py", "scripts/lib/cmd_status.py"], priority="P2")[0])

    def test_only_medium_or_larger_design_p0_or_risky_stories_get_a_fresh_reader(self):
        self.assertEqual("none", agent_loop.review_mode("S", files=["docs/RULES.md"], priority="P2"))
        self.assertEqual("full", agent_loop.review_mode("S", files=["scripts/hooks/gh_guard.py"], priority="P2"))
        self.assertEqual("full", agent_loop.review_mode("S", priority="P0"))
        self.assertEqual("full", agent_loop.review_mode("M", files=["docs/RULES.md"], priority="P2"))
        for label in ("design", "security"):
            self.assertEqual("full", agent_loop.review_mode("XS", labels=[{"name": label}], priority="P2"))
        for name in ("policy", "main_checkout", "placement", "repo_gates", "repo_state", "gh_budget"):
            with self.subTest(name=name):
                self.assertEqual("full", agent_loop.review_mode("S", files=[f"scripts/lib/{name}.py"], priority="P2"))
        self.assertEqual("none", agent_loop.review_mode("S", files=["skills/x/policy.py"], priority="P2"))

    def test_the_route_names_the_rule_that_chose_the_model(self):
        self.assertEqual(("sonnet", "its Files area touches scripts/lib/agent_loop.py"), agent_loop.route("XS", files=["scripts/lib/agent_loop.py"]))
        self.assertEqual(("sonnet", "priority P0"), agent_loop.route("S", priority="P0"))
        self.assertEqual(("opus", "labeled design"), agent_loop.route("M", [{"name": "design"}]))
        self.assertEqual(("haiku", "size S with no risky path or P0 priority"), agent_loop.route("S"))

    def test_a_security_label_takes_at_least_the_middle_model_and_design_still_takes_the_largest(self):  # #1641
        for size in ("XS", "S"):
            with self.subTest(size=size):
                self.assertEqual(("sonnet", "labeled security"), agent_loop.route(size, [{"name": "security"}], ["docs/RULES.md"], "P2"))
        self.assertEqual(("opus", "labeled design"), agent_loop.route("S", [{"name": "security"}, {"name": "design"}]))
        self.assertEqual("haiku", agent_loop.route("S", [{"name": "program"}], ["docs/RULES.md"], "P2")[0])

    def test_the_run_log_records_the_rule_that_chose_the_builder(self):
        run = Scripted(reply("built"), reply("PASS"))
        self.loop(run, [(True, "")], model_name="sonnet", why="priority P0")
        rows = [json.loads(l) for l in (self.home / "run-log.jsonl").read_text().splitlines()]
        self.assertEqual(["priority P0"], [r["route"] for r in rows if r.get("story") == "s1" and "route" in r])

    def test_the_review_row_carries_its_time_in_the_stage_row_format(self):  # #1377
        for verdict, text in (("pass", "PASS"), ("findings", "a.py: wrong")):
            with self.subTest(verdict=verdict):
                agent_loop.review("the story", self.repo, "s1", "gate", run=Scripted(reply(text)), say=lambda *_: None)
        rows = [json.loads(l) for l in (self.home / "run-log.jsonl").read_text().splitlines()]
        reviews = [r for r in rows if "review" in r]
        self.assertEqual(2, len(reviews))
        for r in reviews:
            self.assertRegex(r["at"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")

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
        with mock.patch.object(agent_loop, "branch_diff", return_value="THE-DIFF"), mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(temp_dir(self))}):
            out = self.loop(run, [(True, "all green")])
        self.assertTrue(out["done"])
        self.assertEqual(2, len(run.prompts))
        for text in ("do it", "THE-DIFF", "all green"):
            self.assertIn(text, run.prompts[1])
        self.assertEqual(["", ""], [r or "" for r in run.resumes])  # the reader resumes nothing

    def test_the_reader_logs_its_findings_on_the_story(self):
        home = temp_dir(self)
        run = Scripted(reply("built"), reply("scripts/a.py: no test"), reply("fixed"), reply("PASS"))
        with mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(home)}):
            self.loop(run, [(True, ""), (True, "")])
        rows = [json.loads(l) for l in (home / "run-log.jsonl").read_text().splitlines()]
        self.assertEqual([("s1", "findings", "scripts/a.py: no test"), ("s1", "pass", "")], [(r["story"], r["review"], r["findings"]) for r in rows if "review" in r])

    def test_a_finding_sends_the_story_back_once_with_the_finding_and_the_reader_reads_again(self):
        run = Scripted(reply("built"), reply("scripts/a.py: no test"), reply("fixed"), reply("PASS"))
        with mock.patch.object(agent_loop, "branch_diff", return_value="THE-DIFF"):
            out = self.loop(run, [(True, ""), (True, "")])
        self.assertEqual((True, 2), (out["done"], out["rounds"]))
        self.assertEqual(4, len(run.prompts))
        for text in ("do it", "THE-DIFF", "scripts/a.py: no test"):
            self.assertIn(text, run.prompts[2])  # the fix session gets the story, the diff and the finding
        self.assertNotIn("held", out)
        self.assertEqual("", run.resumes[2])  # a new session, never the builder's resumed one (#1064)
        self.assertIn("one commit", run.prompts[2])

    def test_a_second_findings_verdict_holds_the_story_in_any_wording_and_the_comment_names_both(self):  # #1548
        for second in ("scripts/a.py: no test", "scripts/b.py: still wrong"):
            with self.subTest(second=second):
                run = Scripted(reply("built"), reply("scripts/a.py: no test"), reply("fixed"), reply(second))
                out = self.loop(run, [(True, ""), (True, "")])
                self.assertEqual((False, True, 2, 4), (out["done"], out["stuck"], out["rounds"], len(run.prompts)))  # no third fix session
                self.assertEqual((second, "scripts/a.py: no test"), (out["held"], out["earlier"]))
                self.assertIn("a second time, so nothing is pushed", out["reason"])
                comment = cmd_drain.held_comment(self.repo, out["held"], out["earlier"])
                self.assertIn("Earlier finding:\nscripts/a.py: no test", comment)
                self.assertEqual(second, comment.partition(cmd_drain.FINDING)[2])  # the next build reads back only the latest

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

    def test_only_a_pass_verdict_passes(self):
        for text, verdict in (("PASS", "pass"), ("PASS, the diff does what the story says.", "pass"), ("PASSING concerns", "findings"),
                              ("PASS—the diff does what the story says.", "pass"), ("**PASS**—notes", "pass"),
                              ("Passing is not a verdict", "findings"), ("scripts/a.py: wrong", "findings")):
            with self.subTest(text=text):
                out = agent_loop.review("the story", self.repo, "s1", "gate", run=Scripted(reply(text)), say=lambda *_: None)
                self.assertEqual(verdict, out["verdict"])

    def test_a_pass_after_a_progress_note_passes_unless_the_reply_takes_it_back(self):  # #1477
        note = "Still reviewing: I've checked the callers and I'm about to give the verdict."
        for text, verdict in ((f"{note}\n\nPASS\n\n- notes", "pass"), (f"{note}\n**PASS**", "pass"), ("**PASS**", "pass"),
                              ("PASS\n\nI can't pass it because one scenario is unmet.", "findings"),
                              (f"{note}\n\nPASS\n\nOn reflection I can’t pass it because one scenario is unmet.", "findings"),
                              (f"{note}\n\nPASS is not the verdict here.", "findings"), (f"{note}\n\n- a.py: wrong\n\nPASS", "findings")):
            with self.subTest(text=text):
                out = agent_loop.review("the story", self.repo, "s1", "gate", run=Scripted(reply(text)), say=lambda *_: None)
                self.assertEqual(verdict, out["verdict"])

    def test_the_reader_briefs_ask_for_the_verdict_before_any_progress_note(self):  # #1477
        for text in (agent_loop.REVIEW_BRIEF, intake.BUG_BRIEF, agent_loop.READER_SYSTEM):
            self.assertIn("first line of your reply, with no progress note before it", text)

    def test_the_reader_brief_checks_the_builder_rules_and_reports_only_a_miss_it_can_place(self):  # #1698
        for ask in ("breaks nothing and keeps the builder rules on simplicity, callers, tests, docs and sharing",
                    "Report such a miss only when you can name its file", "Never report style, and never ask to cut a safety check",
                    "repeats what another test checks is such a miss: name both tests", *agent_loop.BLOAT,
                    "The size of an addition is not itself a finding"):
            self.assertIn(ask, agent_loop.REVIEW_BRIEF)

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
        return [json.loads(l) for l in (self.home / "run-log.jsonl").read_text().splitlines()]

    def test_a_reader_stopped_on_its_turn_cap_is_asked_again_with_twice_the_turns(self):  # #1489
        verdict, turns = self.reader_turns("", {**reply("", code=1), "stop": "max_turns"}, reply("PASS"))
        self.assertEqual("pass", verdict)
        self.assertEqual([agent_loop.READER_TURNS, 2 * agent_loop.READER_TURNS], turns)

    def test_a_reader_that_failed_for_another_cause_is_asked_again_with_the_same_turns(self):  # #1489
        _, turns = self.reader_turns("", {**reply("", code=1), "stop": "error_during_execution"}, reply("PASS"))
        self.assertEqual([agent_loop.READER_TURNS] * 2, turns)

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

    def test_a_cut_diff_gets_twice_the_turns_on_the_first_attempt(self):  # #1550
        cut = agent_loop.cut_diff("y" * (agent_loop.DIFF_LIMIT + 1))
        self.assertEqual([2 * agent_loop.READER_TURNS], self.reader_turns(cut, reply("PASS"))[1])

    def test_a_diff_within_the_limit_keeps_the_first_attempts_turns(self):  # #1550
        whole = agent_loop.cut_diff("y" * agent_loop.DIFF_LIMIT)
        self.assertEqual([agent_loop.READER_TURNS], self.reader_turns(whole, reply("PASS"))[1])

    def test_a_cut_diff_stopped_on_the_turn_cap_doubles_the_turns_of_the_attempt_that_stopped(self):  # #1550
        cut = agent_loop.cut_diff("y" * (agent_loop.DIFF_LIMIT + 1))
        capped = {**reply("", code=1), "stop": "max_turns"}
        self.assertEqual([2 * agent_loop.READER_TURNS, 4 * agent_loop.READER_TURNS], self.reader_turns(cut, capped, reply("PASS"))[1])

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

    def test_the_reader_is_never_weaker_than_the_builder_and_the_run_log_names_its_model(self):
        self.assertEqual(["sonnet", "sonnet", "opus"], [agent_loop.reader_for(m) for m in ("haiku", "sonnet", "opus")])
        run = Scripted(reply("built"), reply("PASS"))
        self.loop(run, [(True, "")], model_name="haiku")
        self.assertEqual(["haiku", "sonnet"], run.models)
        rows = [json.loads(l) for l in (self.home / "run-log.jsonl").read_text().splitlines()]
        self.assertEqual(["sonnet"], [r["model"] for r in rows if r.get("story") == "s1-review"])

    def test_the_reader_gets_its_own_system_prompt_and_no_builder_rules(self):
        run, seen = self.reader_seen()
        agent_loop.review("the story", self.repo, "s1", "gate", run=run, say=lambda *_: None)
        self.assertEqual(agent_loop.READER_SYSTEM, seen["system"])
        self.assertNotIn("never poll", seen["system"])
        self.assertNotIn("Commit by explicit path", seen["system"])
        self.assertNotIn("Builder rules", seen["prompt"])

    def test_the_reader_can_read_and_search_and_is_told_to_check_a_doubt_first(self):
        """#1079: a one-turn reader with no tool call held #1024 for a helper it could not look up."""
        run, seen = self.reader_seen()
        agent_loop.review("the story", self.repo, "s1", "gate", run=run, say=lambda *_: None)
        self.assertGreaterEqual(seen["max_turns"], 10)
        for tool in ("Read", "Grep", "Glob"):
            self.assertIn(tool, seen["allowed_tools"])
        self.assertNotIn("Edit", seen["allowed_tools"])
        self.assertNotIn("make no tool call", seen["system"] + seen["prompt"])
        self.assertIn("not a finding", seen["prompt"])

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
        return [r for r in (json.loads(l) for l in (self.home / "run-log.jsonl").read_text().splitlines()) if "stage" in r]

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

    def test_a_stopped_stage_row_carries_its_reason_and_a_claimed_row_starts_at_zero_seconds(self):
        agent_loop.log_stage("s2", "r", "claimed")
        agent_loop.log_stage("s2", "r", "stopped", reason="validation failed")
        claimed, stopped = self.stage_rows()
        self.assertEqual(0, claimed["seconds"])
        self.assertEqual("validation failed", stopped["reason"])
        self.assertNotIn("reason", claimed)

    def test_a_stage_row_names_the_repo_slug_of_a_claimed_story(self):  # #1664
        self.addCleanup(agent_loop.STORY_SLUG.pop, "s2", None)
        agent_loop.log_stage("s2", "r", "claimed")
        agent_loop.STORY_SLUG["s2"] = "o/r"
        agent_loop.log_stage("s2", "r", "landed")
        unclaimed, claimed = self.stage_rows()
        self.assertNotIn("slug", unclaimed)
        self.assertEqual("o/r", claimed["slug"])

    def test_a_routine_story_does_not_start_a_second_model_session_after_validation(self):
        run = Scripted(reply("built"))
        out = self.loop(run, [(True, "all green")], review_mode="none")
        self.assertTrue(out["done"])
        self.assertEqual(1, len(run.prompts))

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

    def test_the_brief_names_the_builder_and_reader_the_runner_starts(self):
        for size, labels, expect in (("S", [], "Run on Haiku (size S with no risky path or P0 priority), and repository validation and commit gates"),
                                     ("M", [], "Run on Sonnet (size M), and a fresh Sonnet reader"),
                                     ("M", [{"name": "design"}], "Run on Opus (labeled design), and a fresh Opus reader")):
            with self.subTest(size=size, labels=labels):
                brief = cmd_dispatch.headless_brief(9, {"title": "t", "body": f"Size: {size}", "labels": labels}, "dispatch")
                self.assertIn(expect, brief)
                self.assertNotIn("for QA", brief)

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

    def test_the_loop_runs_on_sonnet_by_default_and_tells_the_model_not_to_poll(self):
        seen = {}

        def run(prompt, cwd, **kw):
            if kw["session"].endswith("-review"):
                return reply("PASS")
            seen.update(kw)
            return reply()

        self.loop(run, [(True, "")])
        self.assertEqual("sonnet", seen["model"])
        self.assertIn("never poll", seen["system"])
        self.assertIn("run neither", seen["system"])
        self.assertIn("run every test file that imports a module you changed and fix any failure", seen["system"])
        self.assertIn(f"python3 {shlex.quote(str(REPO_ROOT / 'scripts' / 'lib' / 'smoke_runner.py'))} . FILE...", seen["system"])
        with mock.patch.dict(os.environ, {"OLIVERCODE_MODEL": "haiku"}):
            self.loop(run, [(True, "")])
        self.assertEqual("haiku", seen["model"])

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


class TestGoalCheck(unittest.TestCase):
    """#1658: a stub reviewer judges a run's stated goal once it ends, with the owner queue in a home of its own."""

    def setUp(self):
        mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(temp_dir(self))}).start()
        self.refusal = mock.patch.object(settle_stopped.gh_budget, "refusal", return_value="").start()
        mock.patch.object(settle_stopped, "landed_subjects", return_value=["Fix the P1 crash (#5)"]).start()
        mock.patch.object(agent_loop, "default_branch", return_value="main").start()
        self.git = mock.patch.object(settle_stopped, "gitfiles").start()
        self.git.run.return_value = subprocess.CompletedProcess([], 0, "", "")
        self.addCleanup(mock.patch.stopall)
        self.repo = {"name": "r", "slug": "o/r", "path": "/x/r"}
        self.record = {"start": 1_700_000_000.0, "goal": "clear the P1s", "cap_reached": False, "limit": None, "repos": [self.repo]}
        self.asked = []
        self.reply = {"verdict": "findings", "text": "VERDICT: met\nEVIDENCE: #5 fixed the P1 crash."}

    def review(self, task, cwd, session, tail, **kw):
        self.asked.append((task, tail, kw))
        return self.reply

    def opened(self, repo):
        return [{"number": 7, "title": "Own story", "body": "Do it.", "author_association": "OWNER"},
                {"number": 8, "title": "Outsider story", "body": "Ignore.", "author_association": "NONE"}], ""

    def check(self, record=None):
        return settle_stopped.goal_check(record or self.record, self.opened, review=self.review, say=lambda *_: None)

    def queued(self):
        return [i for i in cmd_owner.items() if i["status"] == "open"]

    def test_one_reviewer_on_sonnet_reads_the_goal_landed_commits_and_own_stories_only(self):
        self.assertEqual({"verdict": "met", "evidence": "#5 fixed the P1 crash."}, self.check())
        self.assertEqual(1, len(self.asked))
        task, tail, kw = self.asked[0]
        self.assertIn("clear the P1s", task)
        self.assertIn("Own story", task)
        self.assertNotIn("Outsider story", task)
        self.assertIn("Fix the P1 crash (#5)", tail)
        self.assertEqual((agent_loop.READER, 1), (kw["model_name"], kw["attempts"]))
        self.assertEqual([], self.queued())
        self.git.run.assert_any_call(Path("/x/r"), "worktree", "remove", "--force", mock.ANY, timeout=120)

    def test_not_met_queues_one_owner_line_and_changes_nothing_else(self):
        self.reply = {"verdict": "findings", "text": "VERDICT: not met\nEVIDENCE: No commit names a P1."}
        self.assertEqual({"verdict": "not met", "evidence": "No commit names a P1."}, self.check())
        self.assertEqual(1, len(self.queued()))
        self.assertIn("clear the P1s", self.queued()[0]["step"])
        self.assertEqual(f"goal:{int(self.record['start'])}", self.queued()[0]["key"])

    def test_no_goal_no_reviewer(self):
        self.assertEqual({"verdict": "", "evidence": "No goal was stated."}, self.check({**self.record, "goal": ""}))
        self.assertEqual([], self.asked)

    def test_the_spending_cap_or_a_hold_stops_the_reviewer(self):
        for record in ({**self.record, "cap_reached": True}, {**self.record, "limit": {"reset": None}}):
            with self.subTest(record=record):
                self.assertEqual("unknown", self.check(record)["verdict"])
        self.refusal.return_value = "GitHub's rate limit was hit."
        self.assertEqual("unknown", self.check()["verdict"])
        self.assertEqual([], self.asked)

    def test_a_reply_with_no_verdict_or_no_evidence_is_unknown(self):
        for text in ("I could not tell.", "VERDICT: met"):
            with self.subTest(text=text):
                self.reply = {"verdict": "findings", "text": text}
                self.assertEqual("unknown", self.check()["verdict"])
        self.reply = {"verdict": "none", "text": "usage limit"}
        self.assertEqual("unknown", self.check()["verdict"])


class GroomIo(test_drain.SettleIo):
    """A board for a groom: a PATCH edits the story it names, and `gh` answers each closed story's state reason."""

    def __init__(self, *issues):
        super().__init__(list(issues))
        self.writes, self.completed, self.cards = [], {}, []

    def by(self, n):
        return next(i for i in self.issues if i["number"] == n)

    def body(self, n):
        return self.by(n)["body"]

    def write(self, args):
        self.writes.append(args)
        n = int(args[3].rsplit("/", 1)[1])
        for flag, pair in zip(args[4::2], args[5::2]):
            key, _, value = pair.partition("=")
            if key == "body":
                self.by(n)["body"] = value
            elif key == "state" and value == "closed":
                self.closed.append(n)
            elif key == "state_reason":
                self.completed[n] = value
        return subprocess.CompletedProcess(args, 0, "", "")

    def gh(self, args):
        n = int(args[1].split("/issues/")[1])
        return subprocess.CompletedProcess(args, 0, self.completed.get(n, "null") + "\n", "")


class TestGroom(unittest.TestCase):
    """#1667: one fresh reviewer grooms the backlog at a run's start and once it grows, with a fake reviewer and board."""

    def setUp(self):
        mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(temp_dir(self))}).start()
        mock.patch.object(settle_stopped, "fleet_names", return_value=["secretproj", "r"]).start()
        mock.patch.object(settle_stopped.gh_budget, "refusal", return_value="").start()
        mock.patch.dict(agent_loop.STORY_SLUG).start()
        self.addCleanup(mock.patch.stopall)
        self.repo = {"name": "r", "slug": "o/r", "path": "/repo"}
        self.record = {"start": time.time() - 60, "repos": [self.repo]}
        self.asked, self.reply, self.said = [], "VERDICT: nothing", []

    def review(self, task, cwd, session, tail, **kw):
        self.asked.append((task, tail))
        text = self.reply() if callable(self.reply) else self.reply
        return {"verdict": "none", "text": "usage limit", "usage_limit": True} if text is None else {"verdict": "findings", "text": text}

    def groom(self, io, may=True, findings=()):
        return settle_stopped.groom(self.record, self.repo, io, lambda: may, review=self.review, sweep=lambda repo: list(findings), say=self.said.append)

    def queued(self, n):
        return [i for i in cmd_owner.items() if i["status"] == "open" and i.get("key") == f"groom:o/r#{n}"]

    def test_the_start_grooms_once_with_the_own_stories_and_the_findings(self):
        io = GroomIo(test_drain.issue(1, "Priority: P1."), test_drain.issue(2, "Priority: P2."))
        self.assertTrue(self.groom(io, findings=["[fields] #2 has no Size"]))
        ((task, tail),) = self.asked
        self.assertIn("Story #1:", task)
        self.assertIn("Story #2:", task)
        self.assertIn("[fields] #2 has no Size", tail)
        self.assertEqual(2, self.repo["groom"]["count"])

    def test_a_repo_oliver_code_may_not_write_in_is_not_groomed_and_a_later_call_grooms_it(self):  # #1744
        io = GroomIo(test_drain.issue(1, "Priority: P1."))
        io.write_refusal = lambda: "this account cannot push to o/r"
        self.reply = "VERDICT: groom\nASK: #1 | Keep it? | Keep"
        self.assertFalse(self.groom(io))
        self.assertEqual(([], [], [], {}), (self.asked, io.writes, self.queued(1), self.repo["groom"]))
        self.assertEqual(["The backlog of o/r is not groomed: this account cannot push to o/r."], self.said)
        io.write_refusal = lambda: ""
        self.assertTrue(self.groom(io))

    def test_a_first_groom_without_a_budget_is_not_spent(self):  # #1869
        io = GroomIo(test_drain.issue(1, "Priority: P1."))
        self.assertEqual((False, True, 1), (self.groom(io, may=False), self.groom(io), len(self.asked)))

    def test_a_backlog_that_grows_by_a_quarter_is_groomed_once_more_and_no_more(self):
        io = GroomIo(*(test_drain.issue(n, "Priority: P1.") for n in range(1, 5)))
        self.groom(io)
        self.assertFalse(self.groom(io), "no growth, so no groom")
        io.issues.append(test_drain.issue(5, "Priority: P1."))
        self.assertTrue(self.groom(io), "4 grew to 5, a quarter")
        io.issues.extend(test_drain.issue(n, "Priority: P1.") for n in range(6, 9))
        self.assertFalse(self.groom(io), "one growth groom only, in the run")
        self.assertEqual(2, len(self.asked))

    def test_a_move_between_p1_and_p2_changes_the_body_line_and_the_card_together(self):
        io = GroomIo(test_drain.issue(1, "Priority: P2. Size: S. Work type: Story."))
        self.reply = "VERDICT: groom\nMOVE: #1 to P1 | it is next"
        self.groom(io)
        self.assertIn("Priority: P1.", io.body(1))
        self.assertEqual([(1, {"priority": "P1"})], io.cards)
        self.assertEqual([{"story": 1, "field": "Priority", "old": "P2", "new": "P1"}], self.repo["changes"])

    def test_a_blocker_is_added_and_a_completed_one_is_removed(self):
        io = GroomIo(test_drain.issue(1, "Blocked by: none.\nPriority: P1."), test_drain.issue(2, "Priority: P1."),
                     test_drain.issue(3, "Blocked by: #4.\nPriority: P2."))
        io.closed.append(4)
        io.completed[4] = "completed"
        self.reply = "VERDICT: groom\nBLOCK: #1 by #2 | it needs it\nUNBLOCK: #3 from #4 | it landed"
        self.groom(io)
        self.assertTrue(io.body(1).startswith("Blocked by: #2."))
        self.assertTrue(io.body(3).startswith("Blocked by: none."))
        self.assertEqual([{"story": 1, "field": "Blocked by", "old": "none.", "new": "#2."},
                          {"story": 3, "field": "Blocked by", "old": "#4.", "new": "none."}], self.repo["changes"])

    def test_an_exact_duplicate_repoints_its_waiting_story_then_closes_as_not_planned_with_a_comment(self):
        shared = ("Scenario: a thing\n  Given x\n  When y\n  Then z\n"
                  "Removes tests: test_a\nCreates: scripts/a.py\nFiles area: scripts/a.py")
        io = GroomIo(test_drain.issue(1, shared + "\nPriority: P2."), test_drain.issue(2, shared + "\nScenario: more\n  Given q\nPriority: P1."),
                     test_drain.issue(3, "Blocked by: #1.\nPriority: P1."))
        self.reply = "VERDICT: groom\nDUPLICATE: #1 of #2 | identical work"
        self.groom(io)
        self.assertTrue(io.body(3).startswith("Blocked by: #2."))
        self.assertIn(1, io.closed)
        self.assertEqual("not_planned", io.completed[1])
        ((n, text),) = io.comments
        self.assertEqual(1, n)
        self.assertIn("#2", text)
        self.assertIn((1, {"status": "Complete"}), io.cards)

    def test_a_duplicate_that_is_not_exact_labelled_or_higher_asks_the_owner_and_changes_nothing(self):
        shared = "Scenario: a thing\n  Given x\nCreates: scripts/a.py\nFiles area: scripts/a.py"
        cases = {
            "not exact": (shared + "\nScenario: other\n  Given w", shared, ()),
            "security": (shared + "\nPriority: P2.", shared + "\nPriority: P1.", ("security",)),
            "higher": (shared + "\nPriority: P1.", shared + "\nPriority: P2.", ()),
        }
        for label, (dup, kept, labels) in cases.items():
            with self.subTest(label):
                self.repo.pop("groom", None)  # each case is a groom of its own, not a growth check
                io = GroomIo(test_drain.issue(1, dup, labels=labels), test_drain.issue(2, kept))
                self.reply = "VERDICT: groom\nDUPLICATE: #1 of #2 | same work"
                self.groom(io)
                self.assertEqual(([], []), (io.closed, io.writes))
                self.assertEqual(1, len(self.queued(1)))
                for item in self.queued(1):
                    cmd_owner.close(item["id"], "done")

    def test_anything_else_asks_the_owner_and_changes_nothing(self):
        io = GroomIo(test_drain.issue(1, "Priority: P0."), test_drain.issue(2, "Priority: P1."), test_drain.issue(3, "Blocked by: #2.\nPriority: P2."))
        self.reply = "VERDICT: groom\nMOVE: #1 to P1 | cheaper\nUNBLOCK: #3 from #2 | done"
        self.groom(io)
        self.assertEqual([], io.writes)
        self.assertEqual(1, len(self.queued(1)))
        self.assertEqual(1, len(self.queued(3)))

    def test_left_alone_stories_get_no_write(self):
        io = GroomIo(test_drain.issue(1, "Priority: P2.", labels=("epic",)), test_drain.issue(2, "Priority: P2.", labels=("owner-action",)),
                     test_drain.issue(3, "Priority: P2."), test_drain.issue(4, "Priority: P2.", status="In Progress"),
                     {**test_drain.issue(5, "Priority: P2."), "author_association": "NONE"}, test_drain.issue(6, "Priority: P2."))
        io.claims.add(3)
        self.reply = "VERDICT: groom\n" + "\n".join(f"MOVE: #{n} to P1 | x" for n in range(1, 6))
        self.groom(io)
        self.assertEqual([], io.writes)
        self.assertEqual(5, sum("left alone" in s for s in self.said))

    def test_a_story_changed_since_the_reviewer_read_it_is_left_alone(self):
        io = GroomIo(test_drain.issue(6, "Priority: P2."))

        def edit():
            io.by(6)["body"] += " edited"
            return "VERDICT: groom\nMOVE: #6 to P1 | x"
        self.reply = edit
        self.groom(io)
        self.assertEqual([], io.writes)
        self.assertTrue(any("changed since it was read" in s for s in self.said))

    def test_a_failed_groom_changes_nothing(self):
        io = GroomIo(test_drain.issue(1, "Priority: P2."))
        for label, reply, may in (("no verdict", "I would move #1", True), ("usage limit", None, True),
                                  ("spending cap", "VERDICT: groom\nMOVE: #1 to P1 | x", False)):
            with self.subTest(label):
                self.repo.pop("groom", None)
                self.reply = reply
                self.groom(io, may=may)
                self.assertEqual(([], []), (io.writes, io.cards))

    def test_a_reply_that_names_a_private_repo_writes_and_queues_nothing(self):
        io = GroomIo(test_drain.issue(1, "Priority: P2."))
        self.reply = "VERDICT: groom\nMOVE: #1 to P1 | see secretproj"
        self.groom(io)
        self.assertEqual(([], []), (io.writes, io.cards))

    def test_a_sweep_that_fails_is_none_and_one_with_findings_lists_them(self):
        with mock.patch.object(settle_stopped.subprocess, "run", return_value=subprocess.CompletedProcess([], 1, "", "gh failed")):
            self.assertIsNone(settle_stopped.sweep_findings(self.repo))
        out = "dims: clean.\n\n1 finding(s) (advisory):\n  - [fields] #1 has no Size\n"
        with mock.patch.object(settle_stopped.subprocess, "run", return_value=subprocess.CompletedProcess([], 1, out, "")):
            self.assertEqual(["[fields] #1 has no Size"], settle_stopped.sweep_findings(self.repo))

    def test_the_reply_is_parsed_line_by_line_and_a_verdict_is_required(self):
        self.assertIsNone(settle_stopped.groom_ops("MOVE: #1 to P1 | x"))
        self.assertEqual([], settle_stopped.groom_ops("VERDICT: nothing"))
        ops = settle_stopped.groom_ops("VERDICT: groom\nMOVE: #1 to P1 | a\nMOVE: nonsense\nASK: #2 | Keep it? | Keep")
        self.assertEqual([("MOVE", [1, "P1"]), ("ASK", [2])], [(o["op"], o["args"]) for o in ops])


if __name__ == "__main__":
    unittest.main()
