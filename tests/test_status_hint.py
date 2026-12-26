"""The prompt hook: a handed-back story, a costly day and the daily digest."""

import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import unittest
from datetime import date, datetime, timedelta, timezone
from unittest import mock

from _support import REPO_ROOT, load_script, looked, temp_dir  # noqa: E402

hint = load_script("scripts/hooks/status_hint.py")
from lib import health_checks, owner_queue, usage_sessions  # noqa: E402  (the hint's load puts scripts/ on the path)
import audit  # noqa: E402  (the hint's load puts skills/audit/scripts on the path too)

def run_in_process(case, data, **env):
    """Call the hook's main in process on `data` as stdin and return the additionalContext text it printed, or '' for none. `env` is set
    for the call; stdin, the environment and the output are restored after it. The exit code, error output and a "decision" that would
    block the owner's prompt are asserted, as the real hook's run must never hold one."""
    out, err = io.StringIO(), io.StringIO()
    with mock.patch.dict(os.environ, env), mock.patch.object(sys, "stdin", io.StringIO(json.dumps(data))), \
            contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = hint.main()
    case.assertEqual((0, ""), (code, err.getvalue()))
    printed = out.getvalue()
    found = json.loads(printed) if printed else {}
    case.assertNotIn("decision", found)
    return found.get("hookSpecificOutput", {}).get("additionalContext", "")


class DailySpend(unittest.TestCase):
    """#1815: one warning a day when the sessions on this computer record more than the daily cap since local midnight."""

    def setUp(self):
        self.tmp = temp_dir(self)
        self.config = self.tmp / "local.json"
        self.config.write_text("{}", encoding="utf-8")
        self.enterContext(mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(self.tmp), "HOME": str(self.tmp), "OLIVERCODE_LOCAL_CONFIG": str(self.config)}))
        os.environ.pop("OLIVERCODE_HEADLESS", None)  # restored with the patch
        self.enterContext(mock.patch.object(hint, "UPTIME_LIMIT", 10**12))
        self.enterContext(mock.patch.object(hint, "digest", return_value=""))
        self.enterContext(mock.patch.object(hint, "SPEND_WALK_EVERY", 0))  # each prompt walks, unless a test says otherwise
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
        return run_in_process(self, {"prompt": prompt, "session_id": session, "cwd": str(self.tmp)})

    def test_the_first_prompt_past_the_cap_names_chat_and_build_spend_once_a_day_and_keeps_its_mark_private(self):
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
                named = ", leaving out unknown-model, which has no price" if case == "unpriced" else ""
                self.assertIn(f"$6.00 (a partial total{named}), past the daily cap of $5.00", self.added())

    def test_a_prompt_stops_reading_at_its_time_limit_and_the_next_reads_only_what_is_new(self):
        path = self.reply("chat", "a", 101)
        os.utime(self.reply("earlier", "z", 1), (self.midnight - 1,) * 2)  # skipped by its age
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
        with mock.patch.object(hint, "SPEND_WALK_EVERY", 300), mock.patch.object(usage_sessions, "day_spend") as walk:
            self.added("s2")  # walked just now, so no folder is walked again
        walk.assert_not_called()


class LongChat(unittest.TestCase):
    """#2577: a long chat and a long uptime are named on the user's prompt until they act."""

    def setUp(self):
        self.tmp = temp_dir(self, resolve=True)
        self.enterContext(mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(self.tmp)}))
        os.environ.pop("OLIVERCODE_HEADLESS", None)  # restored with the patch
        self.now = datetime(2026, 12, 9, tzinfo=timezone.utc).timestamp()
        self.transcript = self.tmp / "t.jsonl"

    def write(self, summaries, hours_old):
        first = datetime.fromtimestamp(self.now - hours_old * 3600, timezone.utc).isoformat()
        rows = [{"type": "user", "timestamp": first}] + [{"type": "system", "subtype": "compact_boundary", "compactMetadata": {"trigger": "auto"}}] * summaries
        self.transcript.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")

    def handoff(self, hours_later=0, session="s1"):
        data = {"prompt": "fix the parser", "session_id": session, "transcript_path": str(self.transcript)}
        return hint.handoff_note(data, self.now + hours_later * 3600)

    def test_handoff_note_waits_for_five_summaries_and_repeats_only_every_six_hours(self):
        self.write(4, 2)
        self.assertEqual("", self.handoff())  # a few summaries and young
        self.write(5, 2)
        self.assertIn("5 time(s) by auto-compaction and its first entry is 2 hours old", self.handoff())
        self.write(6, 2)
        seen, real = [], usage_sessions.json_objects
        with mock.patch.object(usage_sessions, "json_objects", side_effect=lambda lines: seen.extend(lines) or real(lines)):
            self.assertEqual("", self.handoff(1))  # a new summary alone asks nothing
        self.assertIn("6 time(s)", self.handoff(7))
        self.assertEqual(1, len(seen))  # only the line added since the last prompt is read
        self.write(0, 25)
        note = self.handoff(0, session="s2")  # a day old with no summary
        self.assertIn("25 hours old", note)
        self.assertIn("Copy this, run /clear, then paste it", note)

    def test_handoff_note_answers_a_request_for_a_handoff_and_nothing_else_in_a_young_chat(self):
        self.write(0, 1)
        for prompt, asked in (("write me a handoff", True), ("hand-off please", True),
                              ("there are no remnants of the handoff, right?", False),("fix the parser", False),
                              ("This session is being continued from a previous conversation. Summary: " + "the owner asked the assistant to write a handoff. " * 5, False),
                              ("Handoff, 2026-12-24. Please check my work and judgment so far, then continue.\n- parser fixed\n- tests pass\n- docs next\n" * 2, False)):
            data = {"prompt": prompt, "session_id": "s3", "transcript_path": str(self.transcript)}
            self.assertEqual(asked, "Copy this, run /clear, then paste it" in hint.handoff_note(data, self.now), prompt)

    def test_restart_note_fires_once_a_day_past_the_uptime_limit(self):
        data = {"prompt": "fix the parser", "session_id": "s1"}
        self.assertEqual("", hint.restart_note(data, self.now))  # UPTIME_LIMIT is not reached yet
        # the faked clock may precede the real boot
        limit = mock.patch.object(hint, "UPTIME_LIMIT", -10**12)
        with limit, mock.patch.object(hint, "uptime", wraps=hint.uptime) as up:
            self.assertIn("recommend a restart", hint.restart_note(data, self.now))
            self.assertEqual("", hint.restart_note(data, self.now))
            self.assertEqual("", hint.restart_note({**data, "session_id": "s2"}, self.now))
        self.assertEqual(1, up.call_count)  # a shown day reads no uptime


class DailyDigest(unittest.TestCase):
    """The day's first typed prompt says what waits on the owner and what is slipping."""

    def setUp(self):
        self.tmp = temp_dir(self, resolve=True)
        home = str(self.tmp)
        self.enterContext(mock.patch.dict(os.environ, {"OLIVERCODE_HOME": home, "HOME": home}))
        os.environ.pop("OLIVERCODE_HEADLESS", None)  # restored with the patch
        self.enterContext(mock.patch.object(hint, "UPTIME_LIMIT", 10**12))

    def added(self, session="s1"):
        return run_in_process(self, {"prompt": "fix the parser", "session_id": session})

    def log(self, building):
        """Log a landed story per build time in BUILDING, one closed and one stopped."""
        at = datetime.now(timezone.utc).isoformat()
        rows = []
        for n, seconds in enumerate(building):
            stages = (("claimed", 0), ("building", 0), ("validating", seconds), ("landing", 30),
                      ("landed", 10))
            rows += [{"story": str(n), "repo": "o", "stage": stage, "seconds": took, "size": "S",
                      "at": at} for stage, took in stages]
        rows += [{"story": "900", "repo": "o", "stage": "closed", "at": at},
                 {"story": "901", "repo": "o", "stage": "stopped", "reason": "the reader failed",
                  "at": at}]
        text = "".join(json.dumps(row) + "\n" for row in rows)
        (self.tmp / "run-log.jsonl").write_text(text, encoding="utf-8")

    def spend(self):
        """A reply of $3 at Sonnet's output rate written yesterday."""
        path = self.tmp / ".claude" / "projects" / "p" / "chat.jsonl"
        path.parent.mkdir(parents=True)
        yesterday = date.today() - timedelta(days=1)
        when = datetime.combine(yesterday, datetime.min.time()).astimezone().isoformat()
        message = {"id": "a", "model": "claude-sonnet-5-5", "usage": {"output_tokens": 300_000}}
        row = {"type": "assistant", "timestamp": when, "message": message}
        path.write_text(json.dumps(row) + "\n", encoding="utf-8")

    def test_the_first_prompt_of_the_day_names_what_waits_and_slips_in_five_lines_once(self):
        self.log([240] * 15 + [480] * 15)
        self.spend()
        first = owner_queue.add("maintain", "maintain branches: delete one?",
                              extra={"recommend": "delete it"}, decision="permission")
        for step in ("branches: two?", "branches: three?", "tidy: a?", "tidy: b?", "hooks: c?",
                     "hooks: d?", "backups: e?"):
            owner_queue.add("maintain", f"maintain {step}", decision="permission")
        lines = self.added().split("\n")
        self.assertEqual(["Tell the owner this daily digest. 8 open decisions, the largest kinds "
                          "3 maintain-branches, 2 maintain-tidy, 2 maintain-hooks; the oldest, "
                          f"#{first['id']}, is 0 days old, recommendation: delete it",
                          "Stories in the last day: 30 landed, 1 closed.",
                          "Top stop reason: reader failed, 1 time(s).",
                          "Spend since yesterday: $3.00 at API prices."],
                         lines)
        self.assertEqual("", self.added("s2"))


class HandedBack(unittest.TestCase):
    """#1532: the owner's next prompt in an OliverCode chat names each story the drain handed back, once."""

    def setUp(self):
        self.tmp = temp_dir(self, resolve=True)
        gh = self.tmp / "gh"  # answers the title read with the path it was asked for, so no test calls GitHub
        gh.write_text('#!/bin/sh\necho "Title of $2"\n', encoding="utf-8")
        gh.chmod(0o755)
        self.enterContext(mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(self.tmp), "PATH": f"{self.tmp}{os.pathsep}{os.environ['PATH']}"}))
        os.environ.pop("OLIVERCODE_HEADLESS", None)  # restored with the patch
        self.enterContext(mock.patch.object(hint, "UPTIME_LIMIT", 10**12))
        self.enterContext(mock.patch.object(hint, "digest", return_value=""))
        (self.tmp / "t.jsonl").write_text(json.dumps({"message": {"usage": {"input_tokens": 50}}}) + "\n", encoding="utf-8")

    def hand_back(self, n):
        return owner_queue.add("drain", f"Story #{n} waits on you: its rounds changed nothing.", extra={"key": f"policy-stop:o/r#{n}", "story": n}, decision="permission")

    def added(self, prompt="fix the parser", session="s1", cwd=REPO_ROOT):
        data = {"prompt": prompt, "session_id": session, "cwd": str(cwd), "transcript_path": str(self.tmp / "t.jsonl")}
        return run_in_process(self, data)  # the fake gh is on the PATH that setUp patched into os.environ, so the call finds it

    def line(self, n):
        return f'Tell the owner the drain handed back story #{n} "Title of repos/o/r/issues/{n}". Stop reason: its rounds changed nothing.'

    def test_a_new_item_adds_one_line_per_story_and_is_not_repeated(self):
        self.hand_back(7)
        self.hand_back(8)
        owner_queue.add("maintain", "a step that names no story", decision="permission")
        self.assertEqual(f"{self.line(7)}\n{self.line(8)}", self.added())
        self.assertEqual("", self.added())
        self.assertEqual("", self.added(session="s2"))
        owner_queue.close(self.hand_back(9)["id"])
        self.assertEqual("", self.added())
        self.hand_back(10)  # a live run holding the repo keeps the notice back, unmarked, until it ends
        with mock.patch.object(hint.cmd_status, "live_run", return_value={"pid": 1}) as live:
            self.assertEqual("", self.added())
            self.assertEqual("o/r", live.call_args.args[0])
        with mock.patch.object(hint.cmd_status, "live_run", return_value={}):
            self.assertEqual(self.line(10), self.added())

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
        self.assertEqual((1, 0, 0, 0), looked(health_checks._check_state_folder, self.tmp, limits)[0])

    def test_a_headless_builder_and_a_message_the_owner_did_not_type_get_nothing(self):
        self.hand_back(7)
        self.assertEqual("", self.added(prompt="<task-notification>done</task-notification>"))
        with mock.patch.dict(os.environ, {"OLIVERCODE_HEADLESS": "1"}):
            self.assertEqual("", self.added())
        self.assertEqual(self.line(7), self.added())

    def test_a_chat_prompt_with_no_session_id_shows_an_unshown_item_once(self):
        self.hand_back(7)
        self.assertEqual(self.line(7), self.added(session=""))
        self.assertEqual("", self.added(session=""))

    def test_a_title_that_cannot_be_read_still_names_the_story(self):
        (self.tmp / "gh").write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
        self.hand_back(7)
        self.assertIn("story #7 (title not read). Stop reason:", self.added())

    def test_a_prompt_that_is_not_json_fails_open(self):
        done = subprocess.run([sys.executable, str(REPO_ROOT / "scripts" / "hooks" / "status_hint.py")], input="not json", capture_output=True, text=True)
        self.assertEqual((0, ""), (done.returncode, done.stderr), "bad input fails open")
        self.assertEqual("", done.stdout)


class AuditTrigger(unittest.TestCase):
    """Each of the five wordings opens the audit for the session and tells it to load the skill."""

    def setUp(self):
        self.tmp = temp_dir(self, resolve=True)
        self.enterContext(mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(self.tmp)}))
        os.environ.pop("OLIVERCODE_HEADLESS", None)  # restored with the patch
        self.enterContext(mock.patch.object(hint, "UPTIME_LIMIT", 10**12))
        self.enterContext(mock.patch.object(hint, "digest", return_value=""))

    def added(self, prompt, session="s1"):
        return run_in_process(self, {"prompt": prompt, "session_id": session})

    def test_each_wording_opens_the_audit_and_tells_the_session_to_load_the_skill(self):
        for prompt, session in (("audit", "s1"), ("Run the audit!", "s2"), ("run an audit", "s3"),
                                 ("run a audit", "s4"), ("run the OliverCode audit", "s5")):
            with self.subTest(prompt=prompt):
                self.assertIn("Load the audit skill", self.added(prompt, session))
                self.assertTrue(audit.is_open(session))

    def test_a_prompt_that_is_not_one_of_the_five_wordings_opens_nothing(self):
        self.assertEqual("", self.added("audit my skills"))
        self.assertFalse(audit.is_open("s1"))
        for prompt in ("ok, heads down on this repo", "Drain to 0 please", "drain to zero"):  # the run note, in any message
            self.assertIn("end your turn", self.added(prompt, "s2"))
        self.assertEqual("", self.added("my head is down", "s3"))

    def test_a_second_trigger_for_an_already_open_audit_keeps_its_progress(self):
        self.added("audit")
        audit.mark("s1", "map")
        self.added("audit")
        self.assertEqual(audit.due("s1"), "read")
