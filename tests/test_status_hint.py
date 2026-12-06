"""The prompt hook: a handed-back story, a costly day and a new chat's clean start."""

import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import unittest
from datetime import date, datetime, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))  # so `-m unittest tests.test_status_hint` finds _support
from _support import REPO_ROOT, load_script, quiet, temp_dir  # noqa: E402

hint = load_script("scripts/hooks/status_hint.py")
from lib import cmd_owner, health_checks, usage_sessions  # noqa: E402  (the hint's load puts scripts/ on the path)

STARTED = "Background (from the session that started this one):\nThe parser fails on an empty file.\n\nfix the parser"


def run_in_process(case, data, **env):
    """Call the hook's main in process on `data` as stdin and return its stdout. `env` is set for the call; stdin, the environment
    and the output are restored after it. The exit code and error output are asserted, as the real hook's run must have them."""
    out, err = io.StringIO(), io.StringIO()
    with mock.patch.dict(os.environ, env), mock.patch.object(sys, "stdin", io.StringIO(json.dumps(data))), \
            contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = hint.main()
    case.assertEqual((0, ""), (code, err.getvalue()))
    return out.getvalue()


def run_as_process(case, data, **env):
    """Start the real hook script as its own process on `data` (a str is sent as it is, anything else as JSON) and return its stdout,
    asserting its exit code and error output."""
    script = str(REPO_ROOT / "scripts" / "hooks" / "status_hint.py")
    text = data if isinstance(data, str) else json.dumps(data)
    done = subprocess.run([sys.executable, script], input=text, capture_output=True, text=True, env=dict(os.environ, **env))
    case.assertEqual((0, ""), (done.returncode, done.stderr))
    return done.stdout


class NewThread(unittest.TestCase):
    """#1962: a new chat gets no title, pin or detach step and writes no thread state."""

    def test_a_new_or_started_chat_gets_no_steps_and_writes_no_thread_files(self):
        home = temp_dir(self)
        os.environ.pop("OLIVERCODE_HEADLESS", None)
        with mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(home)}):
            for prompt in ("we need to go back to olivercode", STARTED):
                data = {"prompt": prompt, "session_id": "B", "cwd": str(REPO_ROOT), "transcript_path": str(home / "absent.jsonl")}
                self.assertEqual("", run_as_process(self, data, CLAUDE_CODE_HOST_SESSION_ID="app-B"), prompt)
            self.assertEqual("", run_as_process(self, "not json"), "bad input fails open")
        self.assertEqual([], [p.name for p in home.glob("thread-*")])


class LongThread(unittest.TestCase):
    """A long chat is carried by compaction alone: no prompt asks it for a handoff."""

    def setUp(self):
        self.tmp = temp_dir(self)
        self.transcript = self.tmp / "t.jsonl"
        env = mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(self.tmp)})
        env.start()
        self.addCleanup(env.stop)
        for key in ("OLIVERCODE_HEADLESS", "CLAUDE_CODE_SESSION_ID", "CLAUDE_CODE_HOST_SESSION_ID"):  # restored with the patch
            os.environ.pop(key, None)

    def size(self, tokens):
        usage = {"input_tokens": 10, "cache_read_input_tokens": tokens - 10, "cache_creation_input_tokens": 0}
        self.transcript.write_text(json.dumps({"message": {"usage": {"input_tokens": 1}}}) + "\n"
                                   + json.dumps({"message": {"usage": usage}}) + "\n", encoding="utf-8")

    def run_hook(self, prompt="fix the parser", session="s1", headless=False):
        script = str(REPO_ROOT / "scripts" / "hooks" / "status_hint.py")
        env = dict(os.environ, OLIVERCODE_HEADLESS="1") if headless else None
        data = {"prompt": prompt, "session_id": session, "cwd": str(REPO_ROOT), "transcript_path": str(self.transcript)}
        done = subprocess.run([sys.executable, script], input=json.dumps(data), capture_output=True, text=True, env=env)
        self.assertEqual((0, ""), (done.returncode, done.stderr))
        return done.stdout

    def added(self, prompt="fix the parser", session="s1"):
        out = json.loads(self.run_hook(prompt, session) or "{}")
        self.assertNotIn("decision", out)
        return out.get("hookSpecificOutput", {}).get("additionalContext", "")

    def test_a_chat_past_200_000_tokens_gets_no_handoff_line_and_a_headless_builder_nothing(self):
        for size in (210_000, 260_000, 400_000):
            self.size(size)
            self.assertEqual("", self.added(), size)
            self.assertEqual("", self.run_hook(headless=True), size)


class DailySpend(unittest.TestCase):
    """#1815: one warning a day when the sessions on this computer record more than the daily cap since local midnight."""

    def setUp(self):
        self.tmp = temp_dir(self)
        self.config = self.tmp / "local.json"
        self.config.write_text("{}", encoding="utf-8")
        env = mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(self.tmp), "HOME": str(self.tmp), "OLIVERCODE_LOCAL_CONFIG": str(self.config)})
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("OLIVERCODE_HEADLESS", None)  # restored with the patch
        self.midnight = datetime.combine(date.today(), datetime.min.time()).timestamp()

    def reply(self, session, mid, dollars, model="claude-sonnet-5-5", at=None, end="\n"):
        """Append a reply costing DOLLARS at Sonnet's output rate to SESSION's transcript, a subagent's when SESSION holds a slash."""
        path = self.tmp / ".claude" / "projects" / "p" / f"{session}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        when = datetime.fromtimestamp(self.midnight if at is None else at, timezone.utc).isoformat()
        usage = {"input_tokens": 0, "output_tokens": dollars * 100_000}
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps({"type": "assistant", "timestamp": when, "message": {"id": mid, "model": model, "usage": usage}}) + end)
        return path

    def added(self, session="s1", prompt="fix the parser"):
        out = json.loads(run_in_process(self, {"prompt": prompt, "session_id": session, "cwd": str(self.tmp)}) or "{}")
        self.assertNotIn("decision", out)
        return out.get("hookSpecificOutput", {}).get("additionalContext", "")

    def test_the_first_prompt_past_the_cap_names_chat_and_build_spend_once_a_day(self):
        self.reply("chat", "a", 50)
        self.reply("chat/subagents/helper", "b", 20)
        self.reply("resumed", "a", 50)  # a copy counts once
        self.reply("chat", "old", 500, at=self.midnight - 1)
        self.reply("logged", "c", 20)
        (self.tmp / "run-log.jsonl").write_text(json.dumps({"round": 1, "session": "logged"}) + "\n", encoding="utf-8")
        self.assertEqual("", self.added())
        with mock.patch.dict(os.environ, {"OLIVERCODE_HEADLESS": "1"}):
            self.assertEqual("", self.added("running"))
        self.assertEqual(0o600, (self.tmp / "marks" / "build-sessions").stat().st_mode & 0o777)
        self.reply("running", "d", 10)
        self.assertEqual("", self.added())  # exactly the cap of 100
        self.reply("chat", "e", 1)
        self.assertEqual("Tell the user in one line: today's total on this computer is $101.00, past the daily cap of $100.00. Chats and their "
                         "helpers spent $71.00 and builds $30.00. The figure is at API prices and is not a bill, and nothing is stopped.",
                         self.added())
        self.reply("chat", "f", 400)
        for session in ("s1", "s2"):
            self.assertEqual("", self.added(session), session)

    def test_a_users_own_cap_applies_and_an_unpriced_or_unreadable_part_says_partial(self):
        self.config.write_text('{"dailyCapDollars": 5}', encoding="utf-8")
        self.reply("chat", "a", 6)
        for case in ("unpriced", "unreadable"):
            with self.subTest(case):
                shutil.rmtree(self.tmp / "marks", ignore_errors=True)
                if case == "unpriced":
                    other = self.reply("other", "b", 1, model="unknown-model")
                else:
                    other.unlink()
                    other.symlink_to(self.tmp / "gone")  # a transcript that cannot be read
                self.assertIn("$6.00 (a partial total), past the daily cap of $5.00", self.added())

    def test_a_prompt_stops_reading_at_its_time_limit_and_the_next_reads_only_what_is_new(self):
        path = self.reply("chat", "a", 101)
        with mock.patch.object(hint, "SPEND_SECONDS", 0):
            self.assertEqual("", self.added())
        self.reply("chat", "b", 1, end="")  # still being written
        state, partial = usage_sessions.day_spend({}, self.midnight, 5)
        self.assertEqual(({"chat": 101}, False), (state["sessions"], partial))
        with path.open("a", encoding="utf-8") as handle:
            handle.write("\n")
        state["seen"].clear()  # a line read twice would now count twice
        self.assertEqual({"chat": 102}, usage_sessions.day_spend(state, self.midnight, 5)[0]["sessions"])
        self.assertIn("$102.00, past", self.added())


class HandedBack(unittest.TestCase):
    """#1532: the owner's next prompt in an OliverCode chat names each story the drain handed back, once."""

    def setUp(self):
        self.tmp = temp_dir(self, resolve=True)
        gh = self.tmp / "gh"  # answers the title read with the path it was asked for, so no test calls GitHub
        gh.write_text('#!/bin/sh\necho "Title of $2"\n', encoding="utf-8")
        gh.chmod(0o755)
        env = mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(self.tmp), "PATH": f"{self.tmp}{os.pathsep}{os.environ['PATH']}"})
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("OLIVERCODE_HEADLESS", None)  # restored with the patch
        (self.tmp / "t.jsonl").write_text(json.dumps({"message": {"usage": {"input_tokens": 50}}}) + "\n", encoding="utf-8")

    def hand_back(self, n):
        return cmd_owner.add("drain", f"Story #{n} waits on you: its rounds changed nothing.", extra={"key": f"policy-stop:o/r#{n}", "story": n})

    def run_hook(self, prompt="fix the parser", session="s1", cwd=REPO_ROOT):
        script = str(REPO_ROOT / "scripts" / "hooks" / "status_hint.py")
        data = {"prompt": prompt, "session_id": session, "cwd": str(cwd), "transcript_path": str(self.tmp / "t.jsonl")}
        done = subprocess.run([sys.executable, script], input=json.dumps(data), capture_output=True, text=True)
        self.assertEqual((0, ""), (done.returncode, done.stderr))
        return json.loads(done.stdout) if done.stdout else {}

    def added(self, **kw):
        out = self.run_hook(**kw)
        self.assertNotIn("decision", out)
        return out.get("hookSpecificOutput", {}).get("additionalContext", "")

    def line(self, n):
        return f'Tell the owner the drain handed back story #{n} "Title of repos/o/r/issues/{n}". Stop reason: its rounds changed nothing.'

    def test_a_new_item_adds_one_line_per_story_and_is_not_repeated(self):
        self.hand_back(7)
        self.hand_back(8)
        cmd_owner.add("maintain", "a step that names no story")
        self.assertEqual(f"{self.line(7)}\n{self.line(8)}", self.added())
        self.assertEqual("", self.added())
        self.assertEqual("", self.added(session="s2"))
        cmd_owner.close(self.hand_back(9)["id"])
        self.assertEqual("", self.added())

    def test_two_chats_and_two_shown_stories_add_only_the_marks_folder_and_health_passes(self):  # #1726
        self.hand_back(7)
        self.hand_back(8)
        before = set(os.listdir(self.tmp))
        first = self.added(session="s1")
        self.added(session="s2")
        self.assertIn(self.line(7), first)
        self.assertIn(self.line(8), first)
        self.assertEqual({"marks"}, set(os.listdir(self.tmp)) - before)
        limits = {"stateEntries": len(before) + 1, "stateBytes": None, "stateLogBytes": None}
        self.assertEqual((1, 0, 0), quiet(health_checks._check_state_folder, self.tmp, limits)[0])

    def test_a_slowdown_line_is_said_once_with_its_figures_and_fix_and_names_no_handed_back_story(self):  # #1695
        step = "Slowdown in o/r, S stories, building minutes: 4.0 minutes before, 6.0 minutes now. Filed as story #77. Proposed fix: read it once."
        cmd_owner.add("bug-intake", step, extra={"key": "slowdown:o/r:S:building minutes", "slowdown": True})
        (self.tmp / "gh").write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")  # no title is read for it
        out = self.added(cwd=self.tmp)
        self.assertEqual(f"Tell the user the figures and the proposed fix of this confirmed slowdown: {step}", out)
        self.assertNotIn("handed back", out)
        self.assertEqual("", self.added())
        self.assertEqual("", self.added(session="s2"))

    def test_a_headless_builder_and_a_message_the_owner_did_not_type_get_nothing(self):
        self.hand_back(7)
        self.assertEqual("", self.added(prompt="<task-notification>done</task-notification>"))
        with mock.patch.dict(os.environ, {"OLIVERCODE_HEADLESS": "1"}):
            self.assertEqual("", self.added())
        self.assertEqual(self.line(7), self.added())

    def test_a_title_that_cannot_be_read_still_names_the_story(self):
        (self.tmp / "gh").write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
        self.hand_back(7)
        self.assertIn("story #7 (title not read). Stop reason:", self.added())


if __name__ == "__main__":
    unittest.main()
