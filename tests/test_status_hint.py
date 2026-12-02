"""#1000: a status-only message is blocked with the digest lines as the reason, a mixed one goes through with context, and "ask:" passes unchanged."""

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
from _support import REPO_ROOT, git, load_script, quiet, scratch_repo, temp_dir  # noqa: E402

hint = load_script("scripts/hooks/status_hint.py")
from lib import cmd_handoff, cmd_owner, health_checks, usage_sessions  # noqa: E402  (the hint's load puts scripts/ on the path)

DIGEST = """# Status digest
Written 2026-11-23 13:00 UTC.
Board: owner/OliverCode: 3 open stories.

## Open, 2 in priority order
- #991 P1 The guide teaches efficient use
- #979 P1 Stories build one at a time

## Landed, the last five
- #985 A new thread starts from the digest
"""


FOLLOW = ("`olivercode watch REPO` prints each story's stage live with its time, tokens and API-price equivalent, at no model cost.\n"
          "`olivercode status` shows the open count, pace and what is next, at no model cost.")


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
    """Start the real hook script as its own process on `data` and return its stdout, asserting its exit code and error output."""
    script = str(REPO_ROOT / "scripts" / "hooks" / "status_hint.py")
    done = subprocess.run([sys.executable, script], input=json.dumps(data), capture_output=True, text=True, env=dict(os.environ, **env))
    case.assertEqual((0, ""), (done.returncode, done.stderr))
    return done.stdout


class StatusOnly(unittest.TestCase):
    def setUp(self):
        self.tmp = temp_dir(self)
        self.digest = self.tmp / "status-digest.md"
        self.digest.write_text(DIGEST, encoding="utf-8")

    def run_hook(self, prompt, process=False, cwd=""):
        run = run_as_process if process else run_in_process
        return run(self, {"prompt": prompt, "cwd": cwd or str(REPO_ROOT)}, OLIVERCODE_HOME=str(self.tmp))

    def test_a_status_only_message_is_status_only(self):
        for prompt in ("what's building right now?", "when will it finish?", "what's the status?", "status?"):
            self.assertTrue(hint.is_status_only(prompt), prompt)
        self.assertFalse(hint.is_status_only("what's building and also fix the parser"))

    def test_a_mixed_message_goes_through_with_the_status_lines_as_context(self):
        prompt = "what's building right now? and fix the parser bug in cmd_land"
        self.assertFalse(hint.is_status_only(prompt))
        text = hint.context(prompt, self.digest)
        self.assertIn("Board: owner/OliverCode: 3 open stories.", text)
        self.assertTrue(text.endswith(f"End your answer with these two lines:\n{FOLLOW}"), text)

    def test_a_digest_older_than_an_hour_says_how_old_it_is_and_points_to_olivercode_status(self):
        now = self.digest.stat().st_mtime
        self.assertEqual("", hint.age_note(self.digest, now + 600))
        self.assertIn("5 hours old. Run `olivercode status`", hint.age_note(self.digest, now + 5 * 3600 + 60))
        self.assertIn("3 days old", hint.age_note(self.digest, now + 3 * 86400))
        os.utime(self.digest, (now - 7200, now - 7200))
        stale = hint.context("what is building?", self.digest)
        self.assertIn("2 hours old", stale)
        self.assertIn("Run `olivercode status` before answering", stale)
        self.assertNotIn("Board:", stale)

    def test_a_fresh_digest_is_added_with_its_time_and_never_says_to_skip_a_check(self):
        text = hint.context("what is building?", self.digest)
        self.assertIn("Board: owner/OliverCode: 3 open stories.", text)
        self.assertRegex(text, r"written \d{4}-\d\d-\d\d \d\d:\d\d UTC")
        self.assertIn("Confirm any figure", text)
        self.assertNotIn("no tool call", text)

    def test_a_status_only_prompt_over_a_stale_digest_goes_through(self):
        old = self.digest.stat().st_mtime - 7200
        os.utime(self.digest, (old, old))
        out = json.loads(self.run_hook("what is building?"))
        self.assertNotIn("decision", out)
        self.assertIn("stale", out["hookSpecificOutput"]["additionalContext"])
        self.assertNotIn("Board:", out["hookSpecificOutput"]["additionalContext"])

    def test_an_ask_prefix_passes_a_status_question_through_unchanged(self):
        for prompt in ("ask: what is building?", "Ask: status?"):
            self.assertFalse(hint.is_status_only(prompt), prompt)
            self.assertEqual("", hint.context(prompt, self.digest), prompt)

    def test_the_hook_blocks_a_status_only_message_and_adds_context_for_a_mixed_one(self):
        blocked = json.loads(self.run_hook("what is building?", process=True))
        self.assertEqual("block", blocked["decision"])
        self.assertIn("Board: owner/OliverCode: 3 open stories.", blocked["reason"])
        self.assertTrue(blocked["reason"].endswith(f"#979 P1 Stories build one at a time\n{FOLLOW}\nStart your message with `ask:` to send it to the model."), blocked["reason"])
        self.assertIn("additionalContext", self.run_hook("what is building? and fix the parser", process=True))
        self.assertEqual("", self.run_hook("ask: what is building?", process=True))
        self.assertEqual("", self.run_hook("fix the parser bug", process=True))
        self.assertNotIn("decision", json.loads(self.run_hook("what is building?", cwd=str(self.tmp))))  # outside the digest's repo, it goes to the model
        self.digest.unlink()
        self.assertNotIn("decision", json.loads(self.run_hook("what is building?")))  # no digest written


class NewThread(unittest.TestCase):
    """#1488: a new OliverCode chat takes the next thread number and the pin, once, however it starts."""

    def setUp(self):
        self.tmp = temp_dir(self, resolve=True)
        self.home = self.tmp / "home"
        self.home.mkdir()
        (self.home / cmd_handoff.THREAD_NUMBERS).write_text('{"OliverCode": 8}', encoding="utf-8")
        (self.home / cmd_handoff.THREAD_SESSIONS).write_text(
            json.dumps({"sessions": {"A": {"OliverCode": 8}}, "pinned": {"OliverCode": "A"}, "apps": {"A": "app-A"}}), encoding="utf-8")
        self.settings = self.tmp / "local.json"
        self.settings.write_text('{"engineBranch": "staging"}', encoding="utf-8")  # a maintainer's install; a test of a user's rewrites it
        env = mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(self.home), "OLIVERCODE_LOCAL_CONFIG": str(self.settings)})
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("OLIVERCODE_HEADLESS", None)  # restored with the patch
        os.environ.pop("CLAUDE_CODE_HOST_SESSION_ID", None)  # each hook run sets the app id of its own session

    def run_hook(self, prompt="we need to go back to olivercode", session="B", cwd=None, transcript="absent.jsonl", process=False):
        data = {"prompt": prompt, "session_id": session, "cwd": str(cwd or self.tmp), "transcript_path": str(self.tmp / transcript)}
        run = run_as_process if process else run_in_process
        out = run(self, data, CLAUDE_CODE_HOST_SESSION_ID=f"app-{session}")
        return json.loads(out)["hookSpecificOutput"]["additionalContext"] if out else ""

    def state(self):
        return json.loads((self.home / cmd_handoff.THREAD_SESSIONS).read_text(encoding="utf-8"))

    def last_number(self):
        return json.loads((self.home / cmd_handoff.THREAD_NUMBERS).read_text(encoding="utf-8"))["OliverCode"]

    def test_a_chat_opened_by_hand_that_names_olivercode_is_numbered_and_pinned(self):
        out = self.run_hook(process=True)  # the one test that starts the real script as its own process
        self.assertIn('call set_session_title for app-B with "OliverCode 9"', out)
        self.assertIn("call set_pinned for app-B with pinned=true", out)
        self.assertIn("call set_pinned for app-A with pinned=false", out)
        self.assertNotIn("set_session_model", out)
        self.assertNotIn("for B with", out)  # the calls name the app id, never the session key
        self.assertEqual({"OliverCode": 9}, self.state()["sessions"]["B"])
        self.assertEqual("B", self.state()["pinned"]["OliverCode"])

    def test_a_chat_in_the_olivercode_repo_is_numbered_whatever_the_prompt_says(self):
        for session, cwd in (("B", REPO_ROOT), ("C", REPO_ROOT / "scripts")):
            self.assertIn(f"call set_pinned for app-{session} with pinned=true", self.run_hook("fix the parser", session, cwd))
        self.assertEqual(10, self.last_number())

    def test_the_main_checkout_counts_when_the_hook_runs_from_a_worktree(self):
        main, worktree = scratch_repo(self.tmp / "OC", branch="main"), self.tmp / "oc-staging"
        git(main, "commit", "-q", "--allow-empty", "-m", "first")
        git(main, "worktree", "add", "-q", str(worktree))
        with mock.patch.object(hint, "OC_ROOT", worktree), mock.patch.dict(os.environ, {"CLAUDE_CODE_HOST_SESSION_ID": "app-B"}):
            out = hint.new_thread_note({"prompt": "fix the parser", "session_id": "B", "cwd": str(main)})
        self.assertIn("call set_pinned for app-B with pinned=true", out)

    def test_a_users_chat_that_only_mentions_olivercode_keeps_its_title(self):
        self.settings.write_text("{}", encoding="utf-8")  # #1699: no engineBranch
        self.assertEqual("", self.run_hook())
        self.assertNotIn("B", self.state()["sessions"])
        self.assertEqual(8, self.last_number())
        self.assertIn("call set_pinned for app-C with pinned=true", self.run_hook(session="C", cwd=REPO_ROOT))

    def test_a_chat_about_something_else_is_left_alone(self):
        self.assertEqual("", self.run_hook("fix the parser"))
        self.assertEqual(8, self.last_number())

    def test_a_session_is_numbered_once(self):
        self.run_hook()
        self.assertEqual("", self.run_hook("more olivercode work"))
        self.assertEqual({"OliverCode": 9}, self.state()["sessions"]["B"])
        self.assertEqual(9, self.last_number())

    def test_a_later_prompt_of_an_unnumbered_chat_takes_no_pin(self):
        (self.tmp / "t.jsonl").write_text(json.dumps({"message": {"usage": {"input_tokens": 50}}}) + "\n", encoding="utf-8")
        self.assertEqual("", self.run_hook(transcript="t.jsonl"))
        self.assertEqual(8, self.last_number())

    def test_a_handoff_thread_holds_the_one_number_handoff_read_gives_it(self):
        prompt = cmd_handoff.read_prompt("OliverCode", self.tmp)
        quoted = "Run '/a b/scripts/olivercode' handoff read OliverCode /tmp"
        for text in (prompt, quoted):
            self.assertEqual("", self.run_hook(text, cwd=REPO_ROOT), text)
        (self.tmp / "OliverCode-handoff-2026-11-27.md").write_text("next", encoding="utf-8")
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": "B"}):
            quiet(cmd_handoff.read, "OliverCode", self.tmp)
        self.assertEqual("", self.run_hook())
        self.assertEqual({"OliverCode": 9}, self.state()["sessions"]["B"])
        self.assertEqual(9, self.last_number())

    def test_an_open_owner_step_does_not_keep_the_old_pin_and_stays_open(self):
        cmd_owner.add("A", "approve the deploy")
        out = self.run_hook()
        self.assertIn("call set_pinned for app-A with pinned=false", out)
        self.assertNotIn("stays pinned", out)
        self.assertEqual(["approve the deploy"], [i["step"] for i in cmd_owner.open_items()])

    def test_a_headless_builder_and_a_message_from_another_session_are_left_alone(self):
        self.assertEqual("", self.run_hook("<cross-session-message>olivercode</cross-session-message>"))
        os.environ["OLIVERCODE_HEADLESS"] = "1"
        self.assertEqual("", self.run_hook(cwd=REPO_ROOT))
        self.assertEqual(8, self.last_number())

    def started(self, config=True, prompt=STARTED, session="B"):
        repo = scratch_repo(self.tmp / "app", branch="main")
        (repo / "docs").mkdir(exist_ok=True)
        if config:
            (repo / "docs" / "backlog-config.json").write_text('{"repoOwner": "o", "repoName": "App"}', encoding="utf-8")
        return self.run_hook(prompt, session, repo / "docs")

    def claim_as(self, session, project="App"):
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_HOST_SESSION_ID": f"app-{session}"}):
            return cmd_handoff.claim_thread(project, session)

    def test_a_started_session_in_a_backlog_repo_is_detached_numbered_and_pinned(self):
        self.claim_as("old")
        out = self.started()
        self.assertIn('call detach_session with "self"', out)
        self.assertIn('call set_session_title for app-B with "App 2"', out)
        self.assertIn("call set_pinned for app-B with pinned=true", out)
        self.assertIn("call set_pinned for app-old with pinned=false", out)
        self.assertNotIn("for A with", out)
        self.assertEqual(({"App": 2}, "B"), (self.state()["sessions"]["B"], self.state()["pinned"]["App"]))

    def test_a_started_session_outside_a_backlog_repo_is_only_detached(self):
        for out in (self.started(config=False), self.run_hook(STARTED, "C")):  # a repo with no config, and no repo
            self.assertIn('call detach_session with "self"', out)
            self.assertNotIn("set_session_title", out)
            self.assertNotIn("set_pinned", out)
        self.assertNotIn("B", self.state()["sessions"])

    def test_a_numbered_started_session_gets_no_more_steps(self):
        self.started()
        self.assertEqual("", self.run_hook(STARTED, cwd=self.tmp / "app"))
        (self.tmp / "t.jsonl").write_text(json.dumps({"message": {"usage": {"input_tokens": 50}}}) + "\n", encoding="utf-8")
        for prompt in (STARTED, "more olivercode work"):
            self.assertEqual("", self.run_hook(prompt, cwd=self.tmp / "app", transcript="t.jsonl"), prompt)
        self.assertEqual({"App": 1}, self.state()["sessions"]["B"])

    def test_a_started_builder_scheduled_task_or_handoff_thread_gets_no_steps(self):
        for prompt in (f"<scheduled-task>{STARTED}</scheduled-task>", f"{STARTED}\n{cmd_handoff.read_prompt('App', self.tmp)}"):
            self.assertEqual("", self.run_hook(prompt, cwd=REPO_ROOT), prompt)
        os.environ["OLIVERCODE_HEADLESS"] = "1"
        self.assertEqual("", self.run_hook(STARTED, cwd=REPO_ROOT))
        self.assertEqual(8, self.last_number())

    def test_the_session_map_keeps_its_newest_twenty(self):
        for number in range(25):
            cmd_handoff.claim_thread("OliverCode", f"s{number}")
        self.assertEqual([f"s{n}" for n in range(5, 25)], list(self.state()["sessions"]))


class LongThread(unittest.TestCase):
    """#1319, #1673, #1682: a chat is told to hand off at 200,000 tokens of context, again at each 50,000 more, and on each typed prompt past
    250,000 until another chat reads its handoff. A headless builder gets nothing."""

    def setUp(self):
        self.tmp = temp_dir(self)
        self.transcript = self.tmp / "t.jsonl"
        env = mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(self.tmp), "OLIVERCODE_HANDOFF_DIR": str(self.tmp / "handoffs")})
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

    def handoff(self, verb, session):
        argv = [verb, "OliverCode"]
        if verb == "write":
            draft = self.tmp / "draft.md"
            draft.write_text("Next steps: read the board.", encoding="utf-8")
            argv.append(str(draft))
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": session}):
            self.assertEqual(0, quiet(cmd_handoff.command_handoff, argv)[0])

    def test_a_chat_under_200_000_tokens_gets_no_line(self):
        self.size(199_999)
        self.assertEqual("", self.added())
        self.assertFalse((self.tmp / "marks").exists())

    def test_the_first_prompt_past_200_000_says_to_write_the_handoff_without_asking(self):
        self.size(200_000)
        out = self.added()
        self.assertIn("context is 200,000 tokens, past 200,000", out)
        self.assertIn("Hand off now, without asking the owner: run `olivercode handoff write PROJECT FILE` and make the calls it prints, "
                      "which start the next thread in the desktop app", out)
        self.assertIn("If the app refuses to start the session or would only propose it, keep reads narrow, carry on and ask the owner "
                      "nothing.", out)
        self.assertNotIn("helper", out)
        self.assertIn("The owner is never asked to start, type or approve a handoff.", out)
        self.assertNotIn("not written yet", out)
        self.assertNotIn("Remote Control", out)

    def test_each_session_is_flagged_on_its_own(self):
        self.size(205_000)
        self.assertIn("olivercode handoff write", self.added())
        self.assertEqual("", self.added())
        self.assertIn("olivercode handoff write", self.added(session="s2"))

    def test_under_250_000_the_line_comes_again_only_after_50_000_more_tokens(self):
        self.size(160_000)
        self.added()
        self.size(210_000)
        self.assertIn("past 200,000", self.added())
        self.size(249_999)
        self.assertEqual("", self.added())
        (self.tmp / "marks" / "long-thread-s1").write_text("190000", encoding="utf-8")  # a mark from the old limit holds nothing back
        self.assertIn("past 200,000", self.added())

    def test_a_prompt_the_owner_did_not_type_repeats_only_after_50_000_more_tokens(self):
        untyped = "<task-notification>done</task-notification>"
        self.size(260_000)
        first = self.added(untyped)
        self.assertIn("olivercode handoff write", first)
        self.assertNotIn("not written yet", first)
        self.size(309_999)
        self.assertEqual("", self.added(untyped))
        self.size(310_000)
        self.assertIn("context is 310,000 tokens", self.added(untyped))

    def test_every_typed_prompt_past_250_000_is_reminded_to_write_and_none_is_blocked(self):
        self.size(205_000)
        self.added()
        (self.tmp / "status-digest.md").write_text(DIGEST, encoding="utf-8")
        self.size(250_000)
        for prompt in ("fix the parser", "fix the parser", "ask: fix the parser", "what is building?"):
            out = self.added(prompt)
            self.assertIn("context is 250,000 tokens, past 250,000", out, prompt)
            self.assertIn("Hand off now, without asking the owner: run `olivercode handoff write PROJECT FILE` and make the calls it prints", out)
            self.assertIn("Tell the user in one line that the handoff is not written yet, asking them nothing.", out)

    def test_a_written_handoff_stops_the_line_under_250_000_and_for_untyped_prompts(self):
        self.handoff("write", "s1")
        self.size(210_000)
        self.assertEqual("", self.added())
        self.size(400_000)
        self.assertEqual("", self.added("<task-notification>done</task-notification>"))

    def test_a_typed_prompt_is_told_the_next_chat_has_not_started_until_it_has(self):
        self.handoff("write", "s1")
        (self.tmp / "status-digest.md").write_text(DIGEST, encoding="utf-8")
        self.size(260_000)
        for prompt in ("fix the parser", "what is building?"):
            out = self.added(prompt)
            self.assertIn("the next chat has not started", out, prompt)
            self.assertIn("Follow the start step `olivercode handoff write` printed.", out)
            self.assertIn("Tell the user in one line that the next chat has not started, asking them nothing.", out)
            self.assertIn("A refused call is not made again on that turn", out)

    def test_once_another_chat_reads_the_handoff_no_line_is_added(self):
        self.handoff("write", "s1")
        self.handoff("read", "s2")
        for size in (210_000, 400_000):
            self.size(size)
            self.assertEqual("", self.added(), size)
        self.assertEqual("block", json.loads(self.status_only())["decision"])

    def status_only(self):
        (self.tmp / "status-digest.md").write_text(DIGEST, encoding="utf-8")
        return self.run_hook("what is building?")

    def test_a_chat_that_reads_its_own_handoff_back_has_none_written(self):
        self.handoff("write", "s1")
        self.handoff("read", "s1")
        self.size(260_000)
        self.assertIn("the handoff is not written yet", self.added())

    def test_a_handoff_written_again_after_a_read_is_unread(self):
        self.handoff("write", "s1")
        self.handoff("read", "s2")
        self.handoff("write", "s1")
        self.size(260_000)
        self.assertIn("the next chat has not started", self.added())

    def test_the_written_state_outlives_twenty_later_handoffs(self):
        self.handoff("write", "s1")
        self.handoff("read", "s2")
        for number in range(25):
            self.handoff("write", f"w{number}")
        self.assertIs(True, cmd_handoff.stored_state()["written"]["s1"])

    def saved(self, value=True):
        """The user's own settings file with autoStartNextChat saved as `value`, or holding no value when None."""
        config = self.tmp / "local.json"
        config.write_text(json.dumps({} if value is None else {"autoStartNextChat": value}), encoding="utf-8")
        os.environ["OLIVERCODE_LOCAL_CONFIG"] = str(config)  # restored with the patch
        return config

    def test_no_later_prompt_repeats_the_start_step_even_with_an_old_saved_yes(self):
        for value in (True, None):
            self.saved(value)
            self.handoff("write", "s1")
            self.size(50_000)
            self.assertEqual("", self.added(), value)
            self.size(260_000)
            out = self.added()
            self.assertIn("Follow the start step `olivercode handoff write` printed.", out)
            self.assertNotIn("Start: call start_session", out)

    def settings(self, window, recorded=183_000):
        """A temporary HOME whose settings hold `window`, with install's record of `recorded`, or no record when None."""
        os.environ["HOME"] = str(self.tmp)  # restored with the patch
        (self.tmp / ".claude").mkdir(exist_ok=True)
        (self.tmp / ".claude" / "settings.json").write_text(json.dumps({} if window is None else {"autoCompactWindow": window}), encoding="utf-8")
        record = self.tmp / health_checks.AUTO_COMPACT_RECORD
        record.unlink(missing_ok=True)
        if recorded:
            record.write_text(json.dumps({"window": recorded, "at": 0}), encoding="utf-8")

    def held(self, session="s1"):
        return hint.held_note({"session_id": session, "transcript_path": str(self.transcript)})

    def test_while_settings_hold_the_window_install_recorded_each_size_comes_100_000_later(self):  # #1757
        self.settings(183_000)
        for size in (200_000, 250_000, 299_999):
            self.size(size)
            self.assertEqual(("", ""), (self.added(), self.held()), size)
        self.size(300_000)
        self.assertIn("context is 300,000 tokens, past 300,000", self.added())
        self.size(349_999)
        self.assertEqual(("", ""), (self.added(), self.held()))
        self.size(350_000)
        self.assertIn("context is 350,000 tokens, past 350,000", self.held())
        for _ in range(2):
            out = self.added()
            self.assertIn("context is 350,000 tokens, past 350,000", out)
            self.assertIn("the handoff is not written yet", out)
        self.handoff("write", "s1")
        self.assertIn("past 350,000, and the next chat has not started", self.added())

    def test_with_no_recorded_window_or_another_value_the_sizes_stay(self):  # #1757
        for number, (window, recorded) in enumerate(((None, None), (183_000, None), (400_000, 183_000), (None, 183_000))):
            self.settings(window, recorded)
            session = f"s{number}"
            self.size(200_000)
            self.assertIn("past 200,000", self.added(session=session), (window, recorded))
            self.size(250_000)
            self.assertIn("past 250,000", self.added(session=session), (window, recorded))
            self.assertIn("past 250,000", self.held(session), (window, recorded))

    def test_a_headless_builder_gets_nothing(self):
        for size in (210_000, 400_000):
            self.size(size)
            self.assertEqual("", self.run_hook(headless=True))
        self.assertEqual(["build-sessions"], os.listdir(self.tmp / "marks"))  # no long-thread mark, only its id as a build's

    def test_an_unreadable_transcript_counts_as_short(self):
        self.assertEqual(0, hint.context_tokens(self.tmp / "absent.jsonl"))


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
        (self.tmp / "status-digest.md").write_text(DIGEST, encoding="utf-8")
        self.assertEqual("Tell the user in one line: today's total on this computer is $101.00, past the daily cap of $100.00. Chats and their "
                         "helpers spent $71.00 and builds $30.00. The figure is at API prices and is not a bill, and nothing is stopped.",
                         self.added(prompt="status?").split("End your answer with these two lines:\n" + FOLLOW + "\n")[-1])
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

    def test_two_long_chats_and_two_shown_stories_add_only_the_marks_folder_and_health_passes(self):  # #1726
        self.hand_back(7)
        self.hand_back(8)
        (self.tmp / "t.jsonl").write_text(json.dumps({"message": {"usage": {"input_tokens": 210_000}}}) + "\n", encoding="utf-8")
        before = set(os.listdir(self.tmp))
        first, second = self.added(session="s1"), self.added(session="s2")
        for out in (first, second):
            self.assertIn("past 200,000", out)
        self.assertIn(self.line(7), first)
        self.assertIn(self.line(8), first)
        self.assertEqual({"marks"}, set(os.listdir(self.tmp)) - before)
        limits = {"stateEntries": len(before) + 1, "stateBytes": None, "stateLogBytes": None}
        self.assertEqual((1, 0, 0), quiet(health_checks._check_state_folder, self.tmp, limits)[0])

    def test_a_slowdown_line_is_said_once_with_its_figures_and_fix_and_names_no_handed_back_story(self):  # #1695
        step = "Slowdown in o/r, S stories, building minutes: 4.0 minutes before, 6.0 minutes now. Filed as story #77. Proposed fix: read it once."
        cmd_owner.add("bug-intake", step, extra={"key": "slowdown:o/r:S:building minutes", "slowdown": True})
        (self.tmp / "gh").write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")  # no title is read for it
        self.assertEqual("", self.added(cwd=self.tmp))
        out = self.added()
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

    def test_only_an_olivercode_chat_gets_the_line_wherever_it_runs(self):
        self.hand_back(7)
        self.assertEqual("", self.added(cwd=self.tmp))
        cmd_handoff.claim_thread("OliverCode", "s2")
        self.assertEqual(self.line(7), self.added(session="s2", cwd=self.tmp))

    def test_a_status_only_prompt_goes_through_to_carry_a_new_item_and_is_blocked_after(self):
        (self.tmp / "status-digest.md").write_text(DIGEST, encoding="utf-8")
        self.hand_back(7)
        self.assertIn(self.line(7), self.added(prompt="what is building?"))
        self.assertEqual("block", self.run_hook(prompt="what is building?")["decision"])

    def test_a_title_that_cannot_be_read_still_names_the_story(self):
        (self.tmp / "gh").write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
        self.hand_back(7)
        self.assertIn("story #7 (title not read). Stop reason:", self.added())


if __name__ == "__main__":
    unittest.main()
