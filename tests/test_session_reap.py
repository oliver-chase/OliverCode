"""A chat another chat took over has its process ended, and every chat that is in use or cannot be judged keeps running (#1613).

Every process here is made up: `ps`, os.kill and the clock are replaced for the whole of each test, so none reads or ends a real one.
"""

import json
import os
import signal
import subprocess
import sys
import unittest
from datetime import datetime, timezone
from unittest import mock

from _support import REPO_ROOT, git, quiet, scratch_repo, temp_dir

sys.path.insert(0, str(REPO_ROOT / "scripts"))
from lib import cmd_handoff, cmd_owner, local_config, session_reap  # noqa: E402

BINARY = "<home>/Library/Application Support/Claude/claude-code/2.0.0/abc/claude.app/Contents/MacOS/claude"
HANDED_OFF = 1_000_000.0
NOW = HANDED_OFF + 3600
CHAT, SHELL, SLEEP = 100, 101, 102


class Machine:
    """The processes `ps` lists and os.kill ends: pid -> [parent, group, program, arguments, environment]."""

    def __init__(self):
        self.live, self.signals, self.stubborn = {}, [], set()

    def add(self, pid, parent, program, args="", env="", group=None):
        self.live[pid] = [parent, pid if group is None else group, program, f"{program} {args}".strip(), env]

    def ps(self, *args):
        if "pid=,ppid=,pgid=,state=,comm=" in args:
            return "".join(f"{pid} {p[0]} {p[1]} S {p[2]}\n" for pid, p in self.live.items())
        if "-p" not in args:
            return "".join(f"{pid} {p[3]}\n" for pid, p in self.live.items())
        found = self.live.get(int(args[-1]))
        if found is None:
            raise subprocess.CalledProcessError(1, "ps")
        return f"{found[3]} {found[4]}\n" if "-E" in args else f"{found[3]}\n"

    def kill(self, pid, sig):
        self.signals.append((pid, sig))
        if sig == signal.SIGKILL or pid not in self.stubborn:
            self.live.pop(pid, None)


class Machinery:
    """A retired chat with its app record, transcript and processes, all made up, and the helpers that change them."""

    def setUp(self):
        self.tmp = temp_dir(self, resolve=True)
        self.config = self.tmp / "local.json"
        self.config.write_text("{}", encoding="utf-8")
        env = mock.patch.dict(os.environ, {
            "HOME": str(self.tmp), "OLIVERCODE_HOME": str(self.tmp / "home"), "OLIVERCODE_SESSIONS_DIR": str(self.tmp / "app"),
            "OLIVERCODE_LOCAL_CONFIG": str(self.config), "CLAUDE_CODE_HOST_SESSION_ID": "local_reader"})
        self.clock = 0.0
        self.machine = Machine()
        for patch in (env, mock.patch.object(session_reap, "_ps", self.machine.ps), mock.patch.object(session_reap.os, "kill", self.machine.kill),
                      mock.patch.object(session_reap, "sleep", self.sleep), mock.patch.object(session_reap, "monotonic", lambda: self.clock),
                      mock.patch.object(session_reap, "time", lambda: NOW + self.clock), mock.patch.object(session_reap, "WAIT", 0)):
            patch.start()
            self.addCleanup(patch.stop)
        self.work = scratch_repo(self.tmp / "work")
        (self.work / "a.txt").write_text("saved\n", encoding="utf-8")
        git(self.work, "add", "a.txt")
        git(self.work, "commit", "-qm", "first")
        self.record = self.tmp / "app" / "account" / "org" / "local_old.json"
        self.record.parent.mkdir(parents=True)
        self.set_record()
        self.transcript = self.tmp / ".claude" / "projects" / "p" / "cli-old.jsonl"
        self.transcript.parent.mkdir(parents=True)
        self.rows = [self.row("user", HANDED_OFF - 60, origin={"kind": "human"}, message={"content": "hand off"})]
        self.write_rows()
        with cmd_handoff.thread_state() as state:
            state["retired"]["writer"] = {"app": "local_old", "time": "", "wrote": HANDED_OFF}
        self.machine.add(CHAT, 1, BINARY, "--resume cli-old", "PATH=/bin CLAUDE_CODE_HOST_SESSION_ID=local_old HOME=/h", group=90)
        self.machine.add(SHELL, CHAT, "/bin/zsh", "-c eval 'until ! pgrep -f scripts/validate.sh; do sleep 30; done; olivercode land w 1'")
        self.machine.add(SLEEP, SHELL, "sleep", "30", group=SHELL)

    def sleep(self, seconds):
        self.clock += seconds

    def set_record(self, **extra):
        self.record.write_text(json.dumps({"sessionId": "local_old", "cliSessionId": "cli-old", "title": "Shop 1", "cwd": str(self.work), **extra}),
                               encoding="utf-8")

    def unpin(self, seconds):
        """A sleep during which the owner removes the pin, before the time passes."""
        self.set_record()
        self.sleep(seconds)

    def row(self, kind, at, **extra):
        return {"type": kind, "timestamp": datetime.fromtimestamp(at, timezone.utc).isoformat().replace("+00:00", "Z"), **extra}

    def write_rows(self, *more):
        self.transcript.write_text("".join(json.dumps(r) + "\n" for r in [*self.rows, *more]), encoding="utf-8")

    def call(self, call_id, at=HANDED_OFF + 1):
        return self.row("assistant", at, message={"content": [{"type": "tool_use", "id": call_id, "name": "Bash", "input": {}}]})

    def answer(self, call_id, result=None, at=HANDED_OFF + 2):
        return self.row("user", at, message={"content": [{"type": "tool_result", "tool_use_id": call_id, "content": "ok"}]}, toolUseResult=result)

    def logged(self):
        path = session_reap.log_path()
        return path.read_text(encoding="utf-8") if path.is_file() else ""

    def assert_kept(self, why, writer="writer"):
        self.assertFalse(session_reap.check(writer))
        self.assertEqual([], self.machine.signals)
        self.assertIn("kept ", self.logged())
        self.assertIn(why, self.logged())

    def assert_ended(self):
        self.assertTrue(session_reap.check("writer"), self.logged())
        self.assertEqual([], [pid for pid in (CHAT, SHELL, SLEEP) if pid in self.machine.live])



class Reap(Machinery, unittest.TestCase):
    def test_a_quiet_chat_is_saved_then_ended_with_its_commands_and_named_in_the_log(self):
        (self.work / "a.txt").write_text("not committed\n", encoding="utf-8")
        before = (self.transcript.read_bytes(), self.record.read_bytes(), git(self.work, "status", "--porcelain").stdout)
        saved_at_first_signal = []
        real = self.machine.kill

        def kill(pid, sig):
            saved_at_first_signal.append(git(self.work, "for-each-ref", "refs/wip").stdout)
            real(pid, sig)

        with mock.patch.object(session_reap.os, "kill", kill):
            self.assert_ended()
        self.assertIn("refs/wip/cli-old/", saved_at_first_signal[0])
        self.assertEqual(CHAT, self.machine.signals[0][0])
        self.assertEqual(before, (self.transcript.read_bytes(), self.record.read_bytes(), git(self.work, "status", "--porcelain").stdout))
        self.assertEqual("not committed\n", (self.work / "a.txt").read_text(encoding="utf-8"))
        self.assertIn('ended local_old "Shop 1"', self.logged())

    def test_a_process_that_ignores_the_first_signal_is_killed(self):
        self.machine.stubborn = {CHAT}
        self.assert_ended()
        self.assertIn((CHAT, signal.SIGKILL), self.machine.signals)

    def test_a_chat_that_only_waits_is_ended(self):
        self.machine.add(103, CHAT, "/bin/zsh", "-c olivercode watch shop --until-exit")
        self.machine.add(104, 103, "/usr/bin/python3", "/oc/scripts/olivercode watch shop --until-exit", group=103)
        self.machine.add(105, SHELL, "pgrep", "-f olivercode land", group=SHELL)
        self.write_rows(self.call("t1"), self.answer("t1", {"backgroundTaskId": "b1"}))
        self.assert_ended()
        self.assertNotIn(104, self.machine.live)

    def test_real_work_under_the_chat_keeps_it_running_and_is_named(self):
        for program, args, why in (("/opt/Python", "/oc/scripts/olivercode land /w 12", "olivercode land"),
                                   ("/opt/Python", "/My Repos/oc/scripts/olivercode drain shop --foreground", "olivercode drain"),
                                   ("/bin/bash", "scripts/validate.sh", "the validation script validate.sh"),
                                   ("/opt/Python", "-m unittest tests.test_a", "the test runner unittest"),
                                   ("npm run validate", "", "npm validate")):
            with self.subTest(why):
                self.machine.add(103, SHELL, program, args, group=SHELL)
                if " " in program:
                    self.machine.live[103][3] = program
                self.assert_kept(f"{why} is running under it")

    def test_work_is_judged_by_the_program_and_never_by_a_waiting_command(self):
        for program, command in (("/bin/zsh", "/bin/zsh -c bash scripts/validate.sh"), ("/bin/bash", "/bin/bash -lc olivercode drain shop"),
                                 ("/opt/Python", "/opt/Python -c import time  # pytest"), ("grep", "grep -r validate.sh ."),
                                 ("/opt/Python", "/opt/Python /oc/scripts/olivercode watch shop"), ("node", "node /x/server.mjs mcp")):
            self.assertEqual("", session_reap.work(program, command), command)
        for program, command in (("node", "node /w/node_modules/.bin/jest"), ("pnpm", "pnpm test"), ("npm run ci", "npm run ci"),
                                 ("/usr/bin/make", "/usr/bin/make check"), ("claude", "claude -p build"),
                                 ("/opt/Python", "/opt/Python tests/test_a.py"), ("/bin/sh", "/bin/sh ./scripts/run-tests.sh")):
            self.assertTrue(session_reap.work(program, command, {"ci"}), command)

    def test_a_chat_mid_turn_keeps_running(self):
        launch = [self.call("t1"), self.answer("t1", {"status": "async_launched", "agentId": "ag1"})]
        done = self.row("queue-operation", HANDED_OFF + 3, operation="enqueue",
                        content="<task-notification>\n<task-id>ag1</task-id>\n<status>completed</status>")
        resumed = [self.call("t2", HANDED_OFF + 4), self.answer("t2", {"success": True, "resumedAgentId": "ag1"}, HANDED_OFF + 5)]
        for rows, why in (([self.call("t1")], "a tool call is unanswered"), (launch, "a background agent is running"),
                          ([*launch, done, *resumed], "a background agent is running")):
            with self.subTest(why):
                self.write_rows(*rows)
                self.assert_kept(why)

    def test_a_copy_of_a_request_in_the_transcript_is_no_unanswered_call(self):
        self.write_rows({**self.call("t1"), "type": "api-request-blob"})
        self.assert_ended()

    def test_a_finished_or_stopped_agent_no_longer_holds_the_chat(self):
        self.write_rows(self.call("t1"), self.answer("t1", {"status": "async_launched", "agentId": "ag1"}),
                        self.call("t2"), self.answer("t2", {"status": "async_launched", "agentId": "ag2"}),
                        self.row("user", HANDED_OFF + 3, origin={"kind": "task-notification"},
                                 message={"content": "<task-notification>\n<task-id>ag1</task-id>"}),
                        self.call("t3"), self.answer("t3", {"task_id": "ag2"}))
        self.assert_ended()

    def test_a_person_who_typed_after_the_handoff_keeps_the_chat(self):
        human = {"kind": "human"}
        for row in (self.row("user", HANDED_OFF + 5, origin=human, message={"content": "one more thing"}),
                    self.row("attachment", HANDED_OFF + 5, attachment={"type": "queued_command", "origin": human, "prompt": "and this"})):
            with self.subTest(row["type"]):
                self.write_rows(row)
                self.assert_kept("a person typed in it after the handoff")

    def test_a_chat_still_pinned_when_the_wait_ends_keeps_running(self):
        self.set_record(isStarred=True)
        with mock.patch.object(session_reap, "WAIT", 3600):
            self.assert_kept("it is pinned")
        self.assertGreaterEqual(self.clock, 3600)  # judged again until the wait ends

    def test_a_pin_removed_before_the_wait_ends_lets_the_check_end_the_chat(self):  # #1669
        self.set_record(isStarred=True)

        with mock.patch.object(session_reap, "WAIT", 3600), mock.patch.object(session_reap, "sleep", self.unpin):
            self.assert_ended()
        self.assertIn("it is pinned", self.logged())

    def test_a_chat_an_open_owner_item_names_keeps_running(self):
        for named in ("writer", "local_old", "cli-old"):
            with self.subTest(named), mock.patch.object(cmd_owner, "open_items", return_value=[{"session": named}]):
                self.assert_kept("an open owner item names it")

    def test_builds_and_other_chats_are_never_ended(self):
        host = "CLAUDE_CODE_HOST_SESSION_ID=local_old"
        self.machine.add(200, 1, "/opt/Python", "/oc/scripts/olivercode drain shop --foreground", host)  # detached, so not under the chat
        self.machine.add(201, 200, "claude", "-p build", f"{host} OLIVERCODE_HEADLESS=1")
        self.machine.add(202, 1, BINARY, "-p build", f"OLIVERCODE_HEADLESS=1 {host}")
        self.machine.add(203, 1, BINARY, "", "CLAUDE_CODE_HOST_SESSION_ID=local_reader")
        self.machine.add(204, 1, BINARY, f"--append {host}", "CLAUDE_CODE_HOST_SESSION_ID=local_other")  # an argument is no variable
        self.machine.add(205, 1, "/usr/local/bin/claude", "", host)
        self.assert_ended()
        self.assertEqual({200, 201, 202, 203, 204, 205}, set(self.machine.live))

    def test_a_chat_that_never_handed_off_and_the_reading_chat_are_not_ended(self):
        self.assert_kept("no chat took it over", writer="nobody")
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_HOST_SESSION_ID": "local_old"}):
            self.assert_kept("it is the chat that read the handoff")

    def test_turned_off_ends_nothing(self):
        self.assertTrue(local_config.DEFAULTS[session_reap.KEY])
        self.config.write_text('{"closeHandedOffChats": false}', encoding="utf-8")
        self.assert_kept("closeHandedOffChats is off")

    def test_a_chat_that_cannot_be_judged_keeps_running(self):
        def broken_record():
            self.record.write_text("{", encoding="utf-8")

        def no_environment():
            self.machine.live[CHAT][4] = ""

        for name, breaks, why in (
                ("record", broken_record, "its app record cannot be read"),
                ("no record", self.record.unlink, "its app record cannot be read"),
                ("transcript", self.transcript.unlink, "its transcript cannot be read"),
                ("bad line", lambda: self.transcript.write_text("not json\n", encoding="utf-8"), "its transcript cannot be read"),
                ("environment", no_environment, "its process cannot be read")):
            with self.subTest(name):
                self.set_record()
                self.write_rows()
                breaks()
                self.assert_kept(why)

    def test_a_process_list_that_fails_keeps_the_chat(self):
        with mock.patch.object(session_reap, "_ps", side_effect=OSError("no ps")):
            self.assert_kept("it cannot be judged: OSError: no ps")

    def test_the_check_waits_for_the_chat_to_be_quiet_for_two_minutes(self):
        self.write_rows(self.row("assistant", NOW - 30, message={"content": []}))
        with mock.patch.object(session_reap, "WAIT", 3600):
            self.assert_ended()
        self.assertGreaterEqual(self.clock, 90)
        self.assertIn("active in the last 2 minutes", self.logged())

    def test_a_chat_that_stays_busy_is_left_after_an_hour(self):
        self.write_rows(self.call("t1"))
        with mock.patch.object(session_reap, "WAIT", 3600):
            self.assert_kept("the check stopped after 60 minutes")
        self.assertEqual(1, self.logged().count("kept local_old \"Shop 1\": it is mid-turn"))


    # The daily sweep of `maintain --fix` ends each handed-off chat that is quiet and read, or names why it keeps one, and names no idle chat (#1636).
    NAME = "shop-handoff-2026-11-29.md"

    def bash(self, call_id, command, at):
        return self.row("assistant", at, message={"content": [{"type": "tool_use", "id": call_id, "name": "Bash", "input": {"command": command}}]})

    def printed(self, call_id, text, at):
        return self.row("user", at, message={"content": [{"type": "tool_result", "tool_use_id": call_id, "content": text}]})

    def older(self):
        """Forget the retired record Reap.setUp made, so the writer is an older chat with no record."""
        with cmd_handoff.thread_state() as state:
            state["retired"] = {}

    def handoff_rows(self, at=HANDED_OFF, name=NAME):
        return [self.bash("w1", "olivercode handoff write shop /tmp/draft.md", at - 10),
                self.printed("w1", f"Handoff written: /h/{name}. It is the only shop handoff.\n", at)]

    def write_handoff(self, at=HANDED_OFF, name=NAME):
        self.write_rows(*self.handoff_rows(at, name))

    def read_handoff(self, at=HANDED_OFF + 100, name=NAME):
        return [self.bash("r1", "olivercode handoff read shop", at), self.printed("r1", f"# Shop\n\nHandoff read and deleted: {name}. No copy is kept.\n", at + 1)]

    def reader(self, *rows):
        """A different chat, local_reader, whose transcript holds `rows`."""
        (self.tmp / "app" / "account" / "org" / "local_reader.json").write_text(
            json.dumps({"sessionId": "local_reader", "cliSessionId": "cli-reader", "title": "Reader", "cwd": str(self.work)}), encoding="utf-8")
        (self.tmp / ".claude" / "projects" / "p" / "cli-reader.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")

    def assert_running(self):
        self.assertEqual([], self.machine.signals)
        self.assertIn(CHAT, self.machine.live)

    def test_an_older_chat_whose_handoff_another_chat_read_is_ended_after_its_work_is_saved_and_named(self):
        self.older()
        self.write_handoff()
        self.reader(*self.read_handoff())
        (self.work / "a.txt").write_text("not committed\n", encoding="utf-8")
        self.assertEqual([("ended", 'ended local_old "Shop 1"')], session_reap.sweep(True))
        self.assertEqual([], [pid for pid in (CHAT, SHELL, SLEEP) if pid in self.machine.live])
        self.assertIn("refs/wip/cli-old/", git(self.work, "for-each-ref", "refs/wip").stdout)
        self.assertIn('ended local_old "Shop 1"', self.logged())

    def test_a_chat_that_stays_running_still_names_the_processes_that_ended(self):  # #1637
        self.write_rows(self.call("t1"), self.answer("t1"))
        real = self.machine.kill
        with mock.patch.object(session_reap.os, "kill", lambda pid, sig: None if pid == CHAT else real(pid, sig)):
            self.assertEqual([("stuck", f'local_old "Shop 1" is still running: process {CHAT}'),
                              ("ended", f'ended process {SHELL}, {SLEEP} of local_old "Shop 1"')], session_reap.sweep(True))

    def test_a_retired_chat_that_was_busy_when_read_and_is_quiet_now_is_ended_and_named(self):
        self.write_rows(self.call("t1"), self.answer("t1"))
        self.assertEqual([("ended", 'ended local_old "Shop 1"')], session_reap.sweep(True))
        self.assertEqual([], [pid for pid in (CHAT, SHELL, SLEEP) if pid in self.machine.live])

    def test_a_retired_chat_still_mid_turn_is_kept_and_named_with_why(self):
        self.write_rows(self.call("t1"))
        self.assertEqual([("kept", 'kept local_old "Shop 1": it is mid-turn: a tool call is unanswered')], session_reap.sweep(True))
        self.assert_running()

    def test_a_handoff_nobody_read_keeps_running(self):
        self.older()
        self.write_handoff()
        self.assertEqual([], session_reap.sweep(True))  # no reader's transcript is found
        self.assert_running()

    def test_a_chat_that_read_its_own_handoff_is_not_one_another_read(self):
        self.older()
        self.write_rows(*self.handoff_rows(), *self.read_handoff())
        self.assertEqual([], session_reap.sweep(True))
        self.assert_running()

    def test_a_handoff_deleted_by_a_newer_write_is_not_read_under_the_old_chat(self):
        self.older()
        self.write_handoff()
        self.reader(*self.write_by_reader(), *self.read_handoff())
        self.assertEqual([], session_reap.sweep(True))
        self.assert_running()

    def write_by_reader(self):
        return [self.bash("w2", "olivercode handoff write shop /tmp/next.md", HANDED_OFF + 50),
                self.printed("w2", f"Handoff written: /h/{self.NAME}. It is the only shop handoff.\n", HANDED_OFF + 51)]

    def test_a_write_that_did_not_succeed_names_no_handoff(self):
        self.older()
        self.write_rows(self.bash("w1", "olivercode handoff write shop /tmp/draft.md", HANDED_OFF - 10),
                        self.printed("w1", "Refused: no handoff was written.\n", HANDED_OFF))
        self.reader(*self.read_handoff())
        self.assertEqual([], session_reap.sweep(True))
        self.assert_running()

    def test_a_chat_with_no_process_is_not_named(self):
        self.older()
        self.write_handoff()
        self.reader(*self.read_handoff())
        self.machine.live.pop(CHAT)
        self.assertEqual([], session_reap.sweep(True))
        self.assertEqual([], self.machine.signals)

    def test_a_protected_older_chat_is_kept_and_the_report_says_why(self):
        self.older()
        self.write_handoff()
        self.reader(*self.read_handoff())
        self.set_record(isStarred=True)
        self.assertEqual([("kept", 'kept local_old "Shop 1": it is pinned')], session_reap.sweep(True))
        self.set_record()
        with mock.patch.object(cmd_owner, "open_items", return_value=[{"session": "cli-old"}]):
            self.assertEqual([("kept", 'kept local_old "Shop 1": an open owner item names it')], session_reap.sweep(True))
        self.assert_running()

    def test_check_only_names_the_chat_it_would_end_and_ends_none(self):
        self.older()
        self.write_handoff()
        self.reader(*self.read_handoff())
        self.assertEqual([("would", 'local_old "Shop 1" would be ended (run with --fix)')], session_reap.sweep(False))
        self.assert_running()

    def test_turned_off_the_sweep_ends_and_names_nothing(self):
        self.older()
        self.write_handoff()
        self.reader(*self.read_handoff())
        self.config.write_text('{"closeHandedOffChats": false}', encoding="utf-8")
        self.assertEqual([], session_reap.sweep(True))
        self.assert_running()

    def test_the_chat_that_runs_the_check_is_never_ended(self):
        self.older()
        self.write_handoff()
        self.reader(*self.read_handoff())
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_HOST_SESSION_ID": "local_old"}):
            self.assertEqual([], session_reap.sweep(True))
        self.assert_running()

    def set_project(self, project=None):
        """Name the project in the writer's retired record, or drop the name when `project` is None (#1668)."""
        with cmd_handoff.thread_state() as state:
            record = state["retired"]["writer"]
            if project is None:
                record.pop("project", None)
            else:
                record["project"] = project

    def reply(self, text, at=HANDED_OFF + 10, **extra):
        return self.row("assistant", at, message={"content": [{"type": "text", "text": text}]}, **extra)

    def replies(self):
        return session_reap.replies_path("OliverCode")

    def test_a_retired_chat_saves_its_replies_after_the_handoff_and_then_ends(self):
        self.set_project("OliverCode")
        self.write_rows(self.reply("before the handoff", at=HANDED_OFF - 5), self.reply("Result: 2 landed."),
                        self.reply("a side agent's words", isSidechain=True))
        self.assert_ended()
        saved = self.replies().read_text(encoding="utf-8")
        self.assertIn("Result: 2 landed.", saved)
        self.assertNotIn("before the handoff", saved)
        self.assertNotIn("side agent", saved)
        self.assertIn("1 reply after the handoff saved", self.logged())

    def test_a_chat_that_waits_on_a_helper_saves_its_replies_once_the_helper_ends(self):
        self.set_project("OliverCode")
        self.write_rows(self.reply("Helper started, waiting for its result."))
        self.machine.add(103, CHAT, "claude", "-p build", group=CHAT)  # a helper the chat started
        self.assertFalse(self.replies().exists())
        self.assert_kept("a Claude session is running under it")
        self.assertFalse(self.replies().exists())
        self.write_rows(self.reply("Helper result: 3 stories built."))
        helper_gone = (lambda seconds: (self.machine.live.pop(103, None), self.sleep(seconds)))
        with mock.patch.object(session_reap, "WAIT", 3600), mock.patch.object(session_reap, "sleep", helper_gone):
            self.assertTrue(session_reap.check("writer"), self.logged())
        self.assertIn("Helper result: 3 stories built.", self.replies().read_text(encoding="utf-8"))

    def test_a_chat_whose_record_names_no_project_saves_nothing(self):
        self.set_project(None)
        self.write_rows(self.reply("Result: 2 landed."))
        self.assert_ended()
        self.assertFalse(self.replies().exists())

    def test_a_chat_that_replied_nothing_after_its_handoff_saves_nothing(self):
        self.set_project("OliverCode")
        self.write_rows(self.reply("before the handoff", at=HANDED_OFF - 5))
        self.assert_ended()
        self.assertFalse(self.replies().exists())

    def test_a_later_handoff_of_the_project_keeps_its_replies_file(self):
        self.set_project("OliverCode")
        self.write_rows(self.reply("Result from the older chat."))
        self.replies().write_text("the newer handoff's replies", encoding="utf-8")
        with cmd_handoff.thread_state() as state:
            state["retired"]["newer"] = {"app": "local_newer", "time": "", "wrote": HANDED_OFF + 100, "project": "OliverCode"}
        self.assert_ended()
        self.assertEqual("the newer handoff's replies", self.replies().read_text(encoding="utf-8"))

    def test_a_heads_down_run_with_its_own_process_survives_the_writer_end(self):
        run, drain = 300, 301  # the run is started in its own session, so it is no child of the chat (#1652)
        self.machine.add(run, 1, "/opt/Python", "-u -m lib.cmd_headsdown", group=run)
        self.machine.add(drain, run, "/opt/Python", "/oc/scripts/olivercode drain shop --foreground", group=drain)
        self.assert_ended()
        self.assertIn(run, self.machine.live)
        self.assertIn(drain, self.machine.live)
        self.assertNotIn(run, [pid for pid, _ in self.machine.signals])


if __name__ == "__main__":
    unittest.main()
