"""Tests for scripts/hooks/early-stop-guard.py, the Claude Code Stop hook.

The guard sends a turn back to work when it ends by promising work it did not do. It must
not block a turn that ends waiting on the owner, including a finished turn whose question
sits in the turn's next-step tool call. Each case writes a real-shaped transcript and runs the hook as Claude Code does.
"""

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from _support import REPO_ROOT, load_script

GUARD = REPO_ROOT / "scripts" / "hooks" / "early-stop-guard.py"
guard = load_script(GUARD)
from lib import cmd_found  # noqa: E402
import audit  # noqa: E402  (the guard's load puts skills/audit/scripts on the path too)
REAL_CLOSING = ("Another session has an uncommitted edit to `shared/kanban-baseline.json` in OliverCode. "
                "It isn't mine, so I left it alone. Phase 2 rewrites that same file, so I'll check with "
                "whichever session made the edit before I start.")


def text(t):
    return {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": t}]}}


def tool(name, payload):
    return {"type": "assistant", "message": {"role": "assistant", "content": [
        {"type": "tool_use", "id": "t1", "name": name, "input": payload}]}}


def result(content="ok"):
    return {"type": "user", "message": {"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": "t1", "content": content}]}}


def denied():
    return {"type": "user", "message": {"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": "t1", "is_error": True, "content": "Permission denied"}]}}


def user(t):
    return {"type": "user", "message": {"role": "user", "content": t}}


SUMMARY = text("Everything is done; here is the summary of the work.")
WRAP_UP = "mcp__ccd_turn__wrap_up"


class EarlyStopGuard(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.enterContext(mock.patch.dict(os.environ, {"OLIVERCODE_HOME": self.tmp.name}))  # audit.py's state, same dir self.stop() gives the guard

    def blocks(self, *entries, active=False):
        return self.stop(*entries, active=active).get("decision") == "block"

    def payload(self, entries, active):
        """The transcript the entries make, the hook's input for it, and the environment the hook runs in."""
        path = Path(self.tmp.name) / "t.jsonl"
        path.write_text("".join(json.dumps(e) + "\n" for e in entries))
        data = {"transcript_path": str(path), "stop_hook_active": active, "session_id": "sess-1"}
        env = {"TMPDIR": self.tmp.name, "HOME": self.tmp.name, "OLIVERCODE_HOME": self.tmp.name,
               "OLIVERCODE_LOCAL_CONFIG": os.devnull, "GIT_CONFIG_GLOBAL": os.devnull}
        return data, env

    def stop(self, *entries, active=False):
        """Call the guard's main in process and return its JSON output. Stdin, the environment and the output are restored after the call."""
        data, env = self.payload(entries, active)
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, env), mock.patch.object(sys, "stdin", io.StringIO(json.dumps(data))), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = guard.main()
        self.assertEqual((0, ""), (code, err.getvalue()))
        return json.loads(out.getvalue() or "{}")

    def stop_as_process(self, *entries, active=False):
        """Start the real guard script as its own process, as Claude Code does, and return its JSON output."""
        data, env = self.payload(entries, active)
        out = subprocess.run([sys.executable, str(GUARD)], capture_output=True, text=True, input=json.dumps(data), env={**os.environ, **env})
        self.assertEqual(out.returncode, 0, out.stderr)
        return json.loads(out.stdout or "{}")

    def test_the_turn_that_asked_in_its_next_step_box_about_a_payment_is_not_blocked(self):
        self.assertFalse(self.blocks(user("start phase 2"),
                                     tool(WRAP_UP, {"recap": "Done.", "ask": "Pay the $40 invoice?"}), result(),
                                     text(REAL_CLOSING)))

    def test_a_turn_that_asked_with_the_question_tool_is_not_blocked(self):
        promise = text("I'll implement the fix now.")
        self.assertTrue(self.blocks(user("go"), promise))
        self.assertFalse(self.blocks(user("go"), tool("AskUserQuestion", {"questions": [{"question": "Which token store should hold the key?", "options": []}]}), result(), promise))
        self.assertFalse(self.blocks(user("go"), tool("AskUserQuestion", {"questions": [{"question": "Which layout?", "options": [{"label": "A"}]}]}),
                                     result(), promise))

    def test_a_step_that_waits_on_the_owners_answer_is_not_blocked(self):
        for closing in ("I'll start once you approve.", "I'll run it when you say go.", "I'll proceed after you confirm."):
            self.assertFalse(self.blocks(user("x"), text(closing)), closing)

    def test_a_next_step_box_with_no_question_does_not_excuse_a_promise(self):
        self.assertTrue(self.blocks(user("x"), tool(WRAP_UP, {"recap": "Done."}), result(),
                                    text("I'll implement the fix now.")))

    def test_a_question_from_an_earlier_turn_does_not_count(self):
        self.assertTrue(self.blocks(user("a"), tool(WRAP_UP, {"recap": "r", "ask": "Go?"}), result(), text("Asked."),
                                    user("yes"), text("I'll implement the fix now.")))
        # A notification or injected entry is not the owner's reply, so the question before it still ends the turn.
        for between in (user("<task-notification>done</task-notification>"), {**user("skill text"), "isMeta": True}):
            self.assertFalse(self.blocks(user("a"), tool(WRAP_UP, {"recap": "r", "ask": "Go?"}), result(), text("Asked."),
                                         between, text("I'll implement the fix now.")), between)

    def test_a_promise_before_the_last_sentence_does_not_block(self):
        closing = "I fixed it. I'll mention the hook now runs on every commit. The tests pass."
        self.assertFalse(self.blocks(user("x"), text(closing)))

    def test_a_next_step_label_does_not_block(self):
        self.assertFalse(self.blocks(user("x"), text("The audit is filed. Next: file the follow-up story.")))

    def test_a_conditional_promise_does_not_block(self):
        for closing in ("Done. If you hit an error, I'll fix it then.", "All set; I will add more later if needed.",
                        "The fix is in. I'll run the tests when the build finishes."):
            self.assertFalse(self.blocks(user("x"), text(closing)), closing)

    def test_an_unconditional_promise_in_the_closing_sentence_blocks(self):
        # A plain promise, one after a full stop or a semicolon, and one that says "once more".
        for closing in ("I'll implement the fix now.", "The fix is written. I'll run the tests now.",
                        "I'll run the tests once more now.", "The fix is written; I'll run the tests now."):
            self.assertTrue(self.blocks(user("x"), text(closing)), closing)
        # A live run with this session's follow open excuses a wait; every other row is still sent back.
        wait = "I'll only write again for a question or the final report."
        follow = [tool("Bash", {"command": "python3 -m lib.cmd_headsdown follow", "run_in_background": True}),
                  result("Command running in background with ID: bk1")]
        handoff = "You need to run `git push` yourself."
        for name, live, entries, blocked in (
                ("live run and follow", True, [user("x"), *follow, text(wait)], False),
                ("no follow", True, [user("x"), text("I'll add the test now.")], True),
                ("run over", False, [user("x"), *follow, text(wait)], True),
                ("follow finished", True, [user("x"), *follow, user("<task-notification><task-id>bk1</task-id></task-notification>"), text(wait)], True),
                ("untried handoff", True, [user("x"), *follow, text(handoff)], True)):
            with self.subTest(name), mock.patch.object(guard.spend_record, "active", return_value={"pid": 1} if live else {}):
                self.assertEqual(blocked, self.blocks(*entries))

    def test_a_handoff_with_no_attempt_blocks_and_a_report_with_no_step_passes(self):
        for closing in ("The service is down. You need to restart it from the dashboard.", "Please run the migration on your machine."):
            self.assertTrue(self.blocks(user("x"), text(closing)), closing)
        self.assertFalse(self.blocks(user("x"), text("The report is done and saved to docs/report.md.")))
        self.assertFalse(self.blocks(user("x"), text("Fixed: the reader no longer fails to open the ledger.")))
        self.assertTrue(self.blocks(user("x"), text("Done. Open the dashboard and approve it.")))

    def test_a_step_that_names_a_command_is_judged_by_whether_that_command_was_refused(self):
        # (the tool calls before the closing text, the closing text, whether the guard blocks)
        for calls, closing, blocked in (
                ([], "I ran `olivercode install` and it returned a permission error, so you need to run it yourself.", True),
                ([], "The push failed with permission denied. Please add the deploy key to the repo settings.", True),
                ([tool("Bash", {"command": "olivercode install"}), denied()],
                 "`olivercode install` was refused with permission denied, so you need to run it in your terminal.", False),
                ([tool("Bash", {"command": "gh pr merge 5"}), denied()],
                 "You need to run `olivercode install` yourself, it needs permission.", True),
                ([tool("Bash", {"command": "olivercode install"}), result()],
                 "Please run `olivercode install` yourself.", True),
                ([tool("Bash", {"command": "olivercode install"}), result("Permission denied")],
                 "Please run `olivercode install` yourself.", False),
                ([tool("Read", {"file_path": "/x/build.log"}), result("the build printed an error")],
                 "Please run the migration on your machine.", True)):
            with self.subTest(closing=closing):
                self.assertEqual(blocked, self.blocks(user("x"), *calls, text(closing)))

    def test_an_owner_list_written_to_the_morning_file_needs_a_refused_call(self):
        write = tool("Write", {"file_path": "/x/state/morning.md", "content": "Owner steps: you need to run `olivercode install`."})
        self.assertTrue(self.blocks(user("x"), write, result(), text("The morning file is written.")))
        self.assertFalse(self.blocks(user("x"), tool("Bash", {"command": "olivercode install"}), denied(), write, result(),
                                     text("The morning file is written.")))

    def test_a_handoff_that_asks_the_owner_is_not_blocked(self):
        self.assertFalse(self.blocks(user("x"), text("You can run the migration if you want. Shall I wait?")))

    def test_a_question_mark_in_quoted_text_or_an_earlier_sentence_does_not_turn_the_check_off(self):
        """A `?` in code or a quote, or before the closing sentence, is not a question to the owner."""
        for closing in ('The test asserts `re.search("a?b", x)` and then I\'ll run the suite now.',
                        'The log said "why does it fail?" so I\'ll fix the cause now.',
                        'Is the cache stale? I checked it. I\'ll rebuild it now.'):
            self.assertTrue(self.blocks(user("x"), text(closing)), closing)
        self.assertFalse(self.blocks(user("x"), text("I found two fixes. Which one do you prefer?")))

    def test_it_never_blocks_twice_in_a_row(self):
        self.assertFalse(self.blocks(user("x"), text("I'll implement the fix now."), active=True))

    def test_the_real_script_run_as_its_own_process_holds_a_promise(self):
        self.assertEqual("block", self.stop_as_process(user("x"), text("I'll implement the fix now.")).get("decision"))

    def test_an_open_audit_refuses_a_summary_stop_and_names_the_missing_steps(self):
        audit.open_audit("sess-1")
        out = self.stop(user("x"), text("Everything is done; here is the summary of the work."))
        self.assertEqual(out.get("decision"), "block")
        self.assertIn("map, read, file, report", out.get("reason", ""))
        self.assertIn("findings.py LEDGER step", out.get("reason", ""))
        self.assertTrue(audit.is_open("sess-1"))
        run = [tool("Bash", {"command": "python3 skills/audit/scripts/audit.py run . --session sess-1", "run_in_background": True}),
               result("Command running in background with ID: au1")]
        self.assertFalse(self.blocks(user("x"), *run, SUMMARY))  # the running audit command closes the audit itself
        self.assertTrue(self.blocks(user("x"), *run, user("<task-notification><task-id>au1</task-id></task-notification>"), SUMMARY))

    def test_an_open_audit_still_allows_a_stop_that_asks_the_owner_a_question(self):
        audit.open_audit("sess-1")
        self.assertFalse(self.blocks(user("x"), text("Which route should I run, the whole repo or just skills?")))

    def test_a_closed_audit_does_not_refuse_the_stop(self):
        audit.open_audit("sess-1")
        audit.close("sess-1")
        self.assertFalse(self.blocks(user("x"), text("Everything is done; here is the summary of the work.")))

    def found(self, session="sess-1"):
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": session}), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cmd_found.command_found(["add", "the cache never expires"]), 0)

    def test_the_stop_cases_of_an_open_finding(self):
        self.found()
        self.found("other")
        out = self.stop(user("x"), SUMMARY)
        self.assertEqual(out["decision"], "block")
        self.assertIn("#1 the cache never expires", out["reason"])
        self.assertNotIn("#2", out["reason"])
        self.assertIn("found done ID --story N", out["reason"])
        self.assertIn("--reason", out["reason"])
        audit.open_audit("sess-1")
        both = self.stop(user("x"), SUMMARY)["reason"]
        self.assertTrue("map, read, file, report" in both and "#1 the cache never expires" in both)
        audit.close("sess-1")
        with mock.patch.object(guard, "_follows_live_run", return_value=True):
            self.assertFalse(self.blocks(user("x"), SUMMARY))
        with mock.patch.dict(os.environ, {"OLIVERCODE_HEADLESS": "1"}):
            self.assertFalse(self.blocks(user("x"), SUMMARY))
        self.assertFalse(self.blocks(user("x"), SUMMARY, active=True))
        self.assertFalse(self.blocks(user("x"), text("Which route should I run?")))
        self.assertEqual(len(cmd_found.open_items()), 2)  # every allowed stop left the findings open
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cmd_found.command_found(["done", "1", "--reason", "not a bug"]), 0)
        self.assertFalse(self.blocks(user("x"), SUMMARY))  # a closed finding allows the stop
        audit.open_audit("sess-1")
        with mock.patch.object(guard.cmd_found, "open_items", side_effect=OSError("denied")), mock.patch.object(guard.failure_log, "record") as record:
            self.assertIn("map, read, file, report", self.stop(user("x"), SUMMARY)["reason"])  # an unreadable list leaves the audit check running
        self.assertEqual(record.call_args.args[0], "hook-crash")

    def test_the_command_round_trip_and_its_refusals(self):
        def run(*argv, session="sess-1"):
            out = io.StringIO()
            with mock.patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": session}), contextlib.redirect_stdout(out):
                return cmd_found.command_found(list(argv)), out.getvalue()
        self.assertEqual(run("add", "a bug", session="")[0], 1)  # no session id
        for bad in ("  ", "password: hunter2xyz"):
            self.assertEqual(run("add", bad)[0], 1, bad)
        self.assertEqual(cmd_found.open_items(), [])
        lock = cmd_found.path().with_name("found.jsonl.lock")
        lock.mkdir()  # the sandbox's refusal: the lock file cannot be created
        code, out = run("add", "a bug")
        lock.rmdir()
        self.assertEqual((code, cmd_found.open_items()), (1, []))  # refused, and nothing was written
        self.assertIn('"Found:" line in your report is saved by the run', out)
        self.assertEqual(run("add", "a bug")[0], 0)
        code, out = run("add", "a bug")  # the same words again
        self.assertEqual((code, out.strip(), len(cmd_found.open_items())), (0, "That finding is already on the list.", 1))
        for argv in (("done", "1"), ("done", "1", "--story", "5", "--reason", "x"), ("done", "1", "--story", "x"), ("done", "1", "--reason", " "), ("done", "9", "--story", "5")):
            self.assertEqual(run(*argv)[0], 1, argv)
        self.assertIn("a bug", run("list")[1])
        self.assertEqual(run("done", "1", "--story", "5")[0], 0)
        self.assertEqual(cmd_found.open_items(), [])
