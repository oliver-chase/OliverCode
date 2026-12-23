"""The agent loop: scripts/lib/agent_loop.py, driven by a scripted Claude Code and a scripted validation."""

import functools
import json
import os
import shutil
import signal
import subprocess
import sys
import unittest
from datetime import datetime, timezone
from unittest import mock
from zoneinfo import ZoneInfo

from _support import REPO_ROOT, git, quiet, scratch_repo, temp_dir  # noqa: E402

from lib import agent_loop, cmd_status, drain_io, drain_story, failure_log, health_machine, limits, model, settle_stopped, slowdowns  # noqa: E402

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

class TestValidationCommand(unittest.TestCase):
    """The audit's done check and fleet check run this same rule, so its order is pinned here."""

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
            return (cmd_status.run_log(), cmd_status.kept_rows(), slowdowns.counted_validations(agent_loop.run_log_rows(), "widgets", "owner/widgets"),
                    agent_loop.restart_model("story-17", "sonnet"), agent_loop.logged_spend("story-17", "owner/widgets"))

        before = read()
        self.validate(code=1)
        self.assertEqual(4, len(agent_loop.run_log_rows()))
        self.assertEqual(before, read())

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

class TestTurnCount(unittest.TestCase):
    """The ceiling is the smaller of cores over 3 and GB over 5, at least 1."""

class TestTurnGrowth(unittest.TestCase):
    """An unpinned limit starts at 1, rises one step after 2 minutes of room up to its ceiling,
    and drops one step when something else loads the machine."""

class TestEasedLoad(unittest.TestCase):
    pass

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

class TestLoop(unittest.TestCase):
    CHECK_TASK = "Scenario: x\n  Then `grep -c match data.txt` prints 29\n"  # #3359: a count check that states its value

    def setUp(self):
        self.repo = repo_with_validation(self)
        self.home = temp_dir(self)  # the run log goes here, never to the owner's real home
        self.enterContext(mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(self.home)}))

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
        rows = agent_loop.run_log_rows()
        self.assertEqual(["sonnet"], [r["model"] for r in rows if r.get("story") == "s1-review"])

    def test_passing_checks_are_listed_and_a_story_naming_none_starts_the_reader_as_before(self):  # #2964
        cases = (("Scenario: x\n  Then `test -f scripts/validate.sh` exists\n", "`test -f scripts/validate.sh` passes"),
                 ("Scenario: x\n  Then it works\n", None))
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

