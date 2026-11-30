"""One live handoff per project, deleted once read, and a draft whose command would print a usage error is never filed (#1321)."""

import json
import os
import shlex
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))  # so `-m unittest tests.test_handoff` finds _support
from _support import REPO_ROOT, quiet, scratch_repo, temp_dir  # noqa: E402

sys.path.insert(0, str(REPO_ROOT / "scripts"))
from lib import cmd_drain, cmd_handoff, cmd_headsdown, cmd_owner, local_config, session_reap  # noqa: E402


def thread(session, prefix="app-"):
    """The environment of a desktop-app thread whose session key is `session`, and whose app id is `prefix` and then the key."""
    return {"CLAUDE_CODE_SESSION_ID": session, "CLAUDE_CODE_HOST_SESSION_ID": f"{prefix}{session}"}


class Threads:
    """A scratch handoff folder and OliverCode home, and the commands run as a desktop-app thread whose app id starts with `app_prefix`."""

    app_prefix = "app-"

    def setUp(self):
        self.tmp = temp_dir(self)
        self.folder = self.tmp / "Claude"
        self.folder.mkdir()
        self.home = self.tmp / "home"
        self.env = mock.patch.dict(os.environ, {"OLIVERCODE_HANDOFF_DIR": str(self.folder), "OLIVERCODE_HOME": str(self.home)})
        self.env.start()
        self.addCleanup(self.env.stop)
        for key in ("CLAUDE_CODE_SESSION_ID", "CLAUDE_CODE_HOST_SESSION_ID"):  # a desktop run carries real ones, so each test sets its own
            os.environ.pop(key, None)

    def claim(self, session, project="OliverCode"):
        with mock.patch.dict(os.environ, thread(session, self.app_prefix)):
            return cmd_handoff.claim_thread(project, session)

    def state(self):
        return json.loads((self.home / cmd_handoff.THREAD_SESSIONS).read_text(encoding="utf-8"))

    def put(self, name, text="x"):
        path = self.folder / name
        path.write_text(text, encoding="utf-8")
        return path

    def run_cmd(self, *argv):
        return quiet(cmd_handoff.command_handoff, list(argv))

    def write_draft(self, session="s1"):
        draft = self.tmp / "draft.md"
        draft.write_text("Next steps: read the board.", encoding="utf-8")
        with mock.patch.dict(os.environ, thread(session, self.app_prefix)):
            return self.run_cmd("write", "OliverCode", str(draft))[1]

    def read_as(self, session):
        with mock.patch.dict(os.environ, thread(session, self.app_prefix)):
            return self.run_cmd("read", "OliverCode")[1]

    def agreed(self, value=True):
        """The user's own settings file with closeHandedOffChats saved as `value`, or holding no value when None."""
        return self.settings_file({} if value is None else {"closeHandedOffChats": value})

    def settings_file(self, values):
        """The user's own settings file holding `values`, in use for the rest of the test."""
        config = self.tmp / "local.json"
        config.write_text(json.dumps(values), encoding="utf-8")
        patch = mock.patch.dict(os.environ, {"OLIVERCODE_LOCAL_CONFIG": str(config)})
        patch.start()
        self.addCleanup(patch.stop)
        return config

    def lines_with(self, out, prefix):
        return [line for line in out.splitlines() if line.startswith(prefix)]


class Handoff(Threads, unittest.TestCase):
    def test_a_new_handoff_is_the_only_one_for_its_project(self):
        old = self.put("OliverCode-handoff-2026-11-26.md")
        other = self.put("Pattern-handoff-2026-11-26.md")
        folder = self.folder / "pattern-handoff"
        folder.mkdir()
        (folder / "keep.txt").write_text("project file", encoding="utf-8")
        draft = self.tmp / "draft.md"
        draft.write_text("Next steps: read the board.", encoding="utf-8")
        self.assertEqual(0, self.run_cmd("write", "OliverCode", str(draft))[0])
        left = cmd_handoff.handoffs("OliverCode", self.folder)
        self.assertEqual(1, len(left))
        self.assertEqual("Next steps: read the board.", left[0].read_text(encoding="utf-8"))
        self.assertFalse(old.exists() and old != left[0])
        self.assertTrue(other.exists())
        self.assertTrue((folder / "keep.txt").exists())

    def test_a_handoff_already_in_the_folder_is_kept_and_the_older_one_goes(self):
        old = self.put("OliverCode-handoff-2026-11-25.md")
        new = self.put("OliverCode-handoff-2026-11-26.md", "new")
        self.assertEqual(0, self.run_cmd("write", "OliverCode", str(new))[0])
        self.assertTrue(new.exists())
        self.assertFalse(old.exists())

    def test_read_prints_the_handoff_and_deletes_it(self):
        path = self.put("OliverCode-handoff-2026-11-26.md", "continue here")
        other = self.put("Pattern-handoff-2026-11-26.md")
        code, _ = self.run_cmd("read", "OliverCode")
        self.assertEqual(0, code)
        self.assertFalse(path.exists())
        self.assertTrue(other.exists())
        self.assertEqual([other], list(self.folder.iterdir()))

    def test_read_of_a_handoff_that_names_a_drain_says_to_watch_it(self):
        self.put("OliverCode-handoff-2026-11-26.md", "Run `olivercode drain OliverCode --parallel 2` next.")
        with mock.patch.object(cmd_drain, "resolve_repo", return_value=Path("/r")):
            _, out = self.run_cmd("read", "OliverCode")
        self.assertEqual(1, out.count("olivercode watch OliverCode --until-exit` in the background"))
        self.assertIn("Never use Monitor", out)

    def test_read_of_a_handoff_with_no_drain_prints_no_watch_line(self):
        self.put("OliverCode-handoff-2026-11-26.md", "Next steps: read the board.")
        _, out = self.run_cmd("read", "OliverCode")
        self.assertNotIn("olivercode watch", out)

    def test_read_ignores_a_drain_that_does_not_resolve(self):
        self.put("OliverCode-handoff-2026-11-26.md", "Run `olivercode drain nowhere-repo` next.")
        with mock.patch.object(cmd_drain, "resolve_repo", return_value=None):
            _, out = self.run_cmd("read", "OliverCode")
        self.assertNotIn("olivercode watch", out)

    def test_read_with_no_handoff_says_so(self):
        self.assertEqual(1, self.run_cmd("read", "OliverCode")[0])

    def test_read_with_no_handoff_prints_no_detach_line(self):
        code, out = self.run_cmd("read", "OliverCode")
        self.assertEqual(1, code)
        self.assertNotIn("Detach:", out)

    def test_read_says_to_detach_self_only_when_the_session_nests(self):
        self.put("OliverCode-handoff-2026-11-26.md")
        out = self.read_as("s2")
        self.assertIn('Detach: if this session nests under the session that started it, call detach_session with "self".', out)
        self.assertIn("Skip the call when this session is already at the top level or the owner placed it.", out)

    def test_with_no_folder_set_the_handoff_folder_is_the_working_directory(self):
        os.environ.pop("OLIVERCODE_HANDOFF_DIR")
        cwd = os.getcwd()
        os.chdir(self.tmp)
        self.addCleanup(os.chdir, cwd)
        self.assertEqual(self.tmp.resolve(), cmd_handoff.handoff_dir().resolve())

    def test_a_folder_that_looks_like_a_handoff_is_untouched(self):
        folder = self.folder / "OliverCode-handoff-2026-11-26.md"
        folder.mkdir()
        self.assertEqual(1, self.run_cmd("read", "OliverCode")[0])
        self.assertTrue(folder.is_dir())

    def test_a_draft_with_an_unresolved_repo_writes_nothing(self):
        old = self.put("OliverCode-handoff-2026-11-25.md")
        draft = self.tmp / "draft.md"
        draft.write_text("ok\nRun `olivercode drain nowhere-repo` next.\n", encoding="utf-8")
        with mock.patch.object(cmd_drain, "resolve_repo", return_value=None) as resolve, \
                mock.patch.object(cmd_drain, "command_drain") as drain, mock.patch("subprocess.run") as run:
            self.assertEqual(1, self.run_cmd("write", "OliverCode", str(draft))[0])
        resolve.assert_called_once_with("nowhere-repo")
        drain.assert_not_called()
        run.assert_not_called()
        self.assertTrue(old.exists())
        self.assertTrue(draft.exists())
        self.assertEqual([old], list(self.folder.iterdir()))

    def test_errors_name_the_line(self):
        with mock.patch.object(cmd_drain, "resolve_repo", return_value=Path("/r")):
            errors = cmd_handoff.command_errors("a\n`olivercode drain` now\n`olivercode dispatch abc`\n`olivercode drain repo --parallel 2`\n`olivercode dispatch 12 --dry-run`")
        self.assertEqual(2, len(errors))
        self.assertTrue(errors[0].startswith("line 2:") and errors[1].startswith("line 3:"))

    def test_prose_that_names_a_command_is_not_checked_but_a_fenced_one_is(self):
        with mock.patch.object(cmd_drain, "resolve_repo", return_value=Path("/r")):
            prose = "run olivercode drain OliverCode to continue\nthe olivercode drain command\nolivercode dispatch 12 next"
            self.assertEqual([], cmd_handoff.command_errors(prose))
            errors = cmd_handoff.command_errors("```\n$ olivercode dispatch abc\n```\nolivercode drain a b")
        self.assertEqual(1, len(errors))
        self.assertTrue(errors[0].startswith("line 2:"))

    def test_write_prints_the_desktop_calls_and_starts_nothing_itself(self):
        self.home.mkdir()
        (self.home / cmd_handoff.THREAD_NUMBERS).write_text('{"OliverCode": 8}', encoding="utf-8")
        with mock.patch("subprocess.run") as run, mock.patch("subprocess.Popen") as popen:
            out = self.write_draft()
        run.assert_not_called()
        popen.assert_not_called()
        start = next(line for line in out.splitlines() if line.startswith("Start:"))
        self.assertIn('call start_session with initiation "user_asked", title "OliverCode 9", model sonnet, background "', start)
        self.assertGreaterEqual(len(start.split('background "')[1].split('"')[0]), 80)  # the app refuses a shorter one
        self.assertTrue(start.endswith(f"and this prompt: {cmd_handoff.read_prompt('OliverCode', self.folder)}"), start)
        self.assertNotIn("set_session_title", out)
        self.assertIn("call set_pinned for the new session with pinned=true", out)
        self.assertIn("Pin: once the new session has started, call set_pinned for app-s1 with pinned=false.", out)
        self.assertNotIn("for s1 ", out)  # the calls name the app id, never the session key
        self.assertNotIn("Remote Control", out)

    def test_the_old_thread_stops_its_background_commands_after_a_land_or_validation(self):
        lines = self.write_draft().splitlines()
        background = next(line for line in lines if line.startswith("Background:"))
        self.assertIn("One that runs or waits on a helper, a land or a validation stops only after that work ends.", background)
        self.assertEqual([], [line for line in lines if line.startswith("Watch:")])

    def test_the_next_thread_retires_the_writer_and_offers_its_archive_once(self):
        self.write_draft()
        out = self.read_as("s2")
        retired = self.state()["retired"]["s1"]
        self.assertEqual("app-s1", retired["app"])
        self.assertRegex(retired["time"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d")
        self.assertEqual(1, out.count("call archive_session"))
        self.assertIn("Archive: app-s1 is retired. Only when the owner agrees to archive it, call archive_session once for app-s1.", out)
        self.assertIn("A refusal, a declined approval or a permission denial is final, and the old thread stays.", out)
        self.assertNotIn("archive_session once for s1", out)

    def test_remote_control_goes_off_before_the_archive_call_and_only_when_the_owner_agrees(self):
        self.write_draft()
        lines = self.read_as("s2").splitlines()
        remote = next(i for i, line in enumerate(lines) if line.startswith("Remote Control:"))
        self.assertIn("only when the owner agrees to archive app-s1, call set_remote_control with session_id app-s1 and enabled=false", lines[remote])
        self.assertIn("A refusal, a declined approval or a permission denial is final", lines[remote])
        self.assertTrue(lines[remote + 1].startswith("Archive: app-s1 is retired."))

    def test_read_starts_the_check_for_the_retired_writer_as_its_own_process(self):
        self.write_draft()
        with mock.patch.dict(os.environ, {"OLIVERCODE_NO_BACKGROUND": ""}), mock.patch.object(session_reap.subprocess, "Popen") as popen, \
                mock.patch.object(cmd_handoff, "uncommitted", return_value=False):
            self.read_as("s2")
        popen.assert_called_once()
        self.assertEqual(["-m", "lib.session_reap", "s1"], popen.call_args.args[0][1:])
        self.assertTrue(popen.call_args.kwargs["start_new_session"])
        self.assertIsInstance(self.state()["retired"]["s1"]["wrote"], float)

    def test_no_check_starts_without_background_processes(self):
        self.write_draft()
        with mock.patch.dict(os.environ, {"OLIVERCODE_NO_BACKGROUND": "1"}), mock.patch.object(session_reap.subprocess, "Popen") as popen, \
                mock.patch.object(cmd_handoff, "uncommitted", return_value=False):  # git runs through Popen too
            self.read_as("s2")
        popen.assert_not_called()

    def test_with_close_handed_off_chats_off_no_check_starts_and_no_step_is_added(self):
        config = self.tmp / "local.json"
        config.write_text('{"closeHandedOffChats": false}', encoding="utf-8")
        self.write_draft()
        with mock.patch.dict(os.environ, {"OLIVERCODE_NO_BACKGROUND": "", "OLIVERCODE_LOCAL_CONFIG": str(config)}), \
                mock.patch.object(session_reap.subprocess, "Popen") as popen, mock.patch.object(cmd_handoff, "uncommitted", return_value=False):
            out = self.read_as("s2")
        popen.assert_not_called()
        self.assertNotIn("Remote Control", out)
        self.assertEqual(1, out.count("call archive_session"))

    def test_with_a_saved_yes_read_prints_the_close_step_after_the_pin_and_detach_steps_and_asks_nothing(self):
        self.agreed()
        self.write_draft()
        lines = self.read_as("s2").splitlines()
        close = next(i for i, line in enumerate(lines) if line.startswith("Close:"))
        self.assertIn("run `olivercode handoff close` in the background", lines[close])
        self.assertGreater(close, next(i for i, line in enumerate(lines) if line.startswith("Detach:")))
        self.assertGreater(close, next(i for i, line in enumerate(lines) if line.startswith("Thread:")))
        out = "\n".join(lines)
        for words in ("owner agrees", "archive_session", "set_remote_control", "Standing yes"):
            self.assertNotIn(words, out)
        record = self.state()["closes"]["s1"]
        self.assertEqual(("app-s1", str(self.folder.resolve()), None, 0, 0),
                         (record["app"], record["folder"], record["offered"], record["waits"], record["tries"]))

    def test_with_a_saved_yes_read_leaves_the_uncommitted_work_check_to_close(self):
        self.agreed()
        scratch_repo(self.folder)
        self.write_draft()
        (self.folder / "notes.txt").write_text("unsaved", encoding="utf-8")
        out = self.read_as("s2")
        self.assertNotIn("Not archived", out)
        self.assertIn("Close:", out)

    def test_with_no_saved_value_read_asks_as_before_starts_the_check_and_says_what_records_a_yes(self):
        config = self.agreed(None)
        self.write_draft()
        with mock.patch.object(session_reap, "start") as start:
            out = self.read_as("s2")
        start.assert_called_once_with("s1")
        self.assertIn("Only when the owner agrees to archive it, call archive_session once for app-s1.", out)
        self.assertNotIn("handoff close", out)
        self.assertEqual([f"Standing yes: setting closeHandedOffChats to true in {config} records a standing yes to closing and archiving handed-off threads."],
                         self.lines_with(out, "Standing yes:"))
        self.assertEqual("ask", self.state()["closes"]["s1"]["offered"])  # a line that asks is an offer

    def test_with_the_value_false_read_asks_as_before_and_prints_no_close_step(self):
        self.agreed(False)
        self.write_draft()
        out = self.read_as("s2")
        self.assertIn("Only when the owner agrees to archive it", out)
        self.assertNotIn("handoff close", out)
        self.assertNotIn("Standing yes", out)

    def test_a_chat_the_uncommitted_work_line_kept_was_offered_nothing(self):
        scratch_repo(self.folder)
        self.write_draft()
        (self.folder / "notes.txt").write_text("unsaved", encoding="utf-8")
        self.read_as("s2")
        self.assertIsNone(self.state()["closes"]["s1"]["offered"])

    def test_each_asking_call_says_a_refusal_is_final_and_what_to_tell_the_owner(self):
        self.write_draft()
        out = self.read_as("s2")
        calls = self.lines_with(out, "Remote Control:") + self.lines_with(out, "Archive:")
        self.assertEqual(2, len(calls))
        for line in calls:
            self.assertIn("A refusal, a declined approval or a permission denial is final", line)
            self.assertIn("Try no other route, and tell the owner once that app-s1 is still listed and to click:", line)
        self.assertIn("and no archive call follows", calls[0])

    def test_no_step_turns_remote_control_on_or_names_the_reading_chat_in_a_call(self):
        for value in (True, None, False):
            with self.subTest(value):
                self.agreed(value)
                out = self.write_draft() + self.read_as(f"reader-{value}")
                with mock.patch.object(session_reap, "WAIT", 0):  # no app record exists here, so close waits for nothing
                    out += quiet(cmd_handoff.command_handoff, ["close"])[1]
                self.assertNotIn("enabled=true", out)
                for line in self.lines_with(out, "Remote Control:") + self.lines_with(out, "Archive:"):
                    self.assertNotIn(f"app-reader-{value}", line)

    def test_a_writer_an_owner_item_names_by_either_id_stays_unpinned_and_unarchived(self):
        for n, named in enumerate(("s1", "app-s1")):
            reader = f"reader{n}"  # each pass needs a thread that has no number yet
            with mock.patch.object(cmd_owner, "open_items", return_value=[{"session": named, "status": "open"}]):
                self.write_draft()
                out = self.read_as(reader)
            self.assertNotIn("archive_session", out, named)
            self.assertNotIn("app-s1", out, named)
            self.assertEqual({}, self.state()["retired"], named)
            self.assertIn(f"call set_pinned for app-{reader} with pinned=true", out)

    def test_a_folder_with_uncommitted_changes_gets_no_archive_step_and_says_why(self):
        scratch_repo(self.folder)
        self.write_draft()
        (self.folder / "notes.txt").write_text("unsaved", encoding="utf-8")
        out = self.read_as("s2")
        self.assertNotIn("archive_session", out)
        self.assertIn(f"Not archived: {self.folder} holds uncommitted git changes", out)
        self.assertEqual("app-s1", self.state()["retired"]["s1"]["app"])  # still retired, just never offered an archive here

    def test_a_handoff_nobody_reads_or_only_its_writer_reads_retires_nothing(self):
        self.write_draft()
        self.assertEqual({}, self.state()["retired"])
        out = self.read_as("s1")
        self.assertNotIn("archive_session", out)
        self.assertEqual({}, self.state()["retired"])

    def test_a_run_with_no_app_id_retires_nothing_and_prints_no_archive_step(self):
        draft = self.tmp / "draft.md"
        draft.write_text("Next steps: read the board.", encoding="utf-8")
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": "s1"}):
            write_out = self.run_cmd("write", "OliverCode", str(draft))[1]
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": "s2"}):
            read_out = self.run_cmd("read", "OliverCode")[1]
        self.assertNotIn("call set_pinned for s1", write_out)  # no app id, so no pin call names the old thread
        self.assertNotIn("archive_session", write_out + read_out)
        self.assertEqual({}, self.state()["retired"])

    def test_write_says_to_detach_the_new_session_right_after_start(self):
        self.home.mkdir()
        out = self.write_draft()
        lines = out.splitlines()
        start = next(i for i, line in enumerate(lines) if line.startswith("Start:"))
        detach = next(i for i, line in enumerate(lines) if line.startswith("Detach:"))
        self.assertEqual(start + 1, detach)
        self.assertIn("call detach_session for the new session", lines[detach])

    def test_a_start_that_would_show_a_card_keeps_the_work_in_this_thread(self):
        lines = self.write_draft().splitlines()
        card = next(i for i, line in enumerate(lines) if line.startswith("Card:"))
        self.assertLess(card, next(i for i, line in enumerate(lines) if line.startswith("Start:")))
        for words in ("refuses the start or would only propose it", "keep reads narrow and carry on in this thread", "propose no card",
                      "ask the owner nothing", "skip every step below"):
            self.assertIn(words, lines[card])
        self.assertNotIn("helper", lines[card])

    def test_a_turn_the_owner_did_not_type_starts_nothing_and_waits_for_one_that_asks(self):
        card = self.lines_with(self.write_draft(), "Card:")[0]
        for words in ("A turn the owner did not type", "makes no start call and offers no card", "keep reads narrow and carry on in this thread",
                      "Write the handoff again before a later start."):
            self.assertIn(words, card)
        self.assertNotIn("later turn", card)  # only the Refusal line says when a refused start is tried again

    def test_no_step_sets_a_chats_own_model_and_the_start_still_names_sonnet(self):
        self.claim("s1")
        written = self.write_draft()
        out = written + self.read_as("pasted") + "\n".join(self.claim("by-hand")[1])
        self.assertNotIn("set_session_model", out)
        self.assertIn("model sonnet", self.lines_with(written, "Start:")[0])

    def test_the_old_thread_stops_its_drain_watch_once_the_next_one_starts(self):
        last = self.write_draft().splitlines()[-1]
        self.assertIn("once the new session starts, stop every watch, monitor, timer, scheduled wake-up and background command this thread started", last)

    def test_the_new_thread_keeps_the_number_write_gave_it_and_repeats_no_call_it_already_got(self):
        self.home.mkdir()
        (self.home / cmd_handoff.THREAD_NUMBERS).write_text('{"OliverCode": 8}', encoding="utf-8")
        self.write_draft()
        out = self.read_as("s2")
        before, _, if_missing = out.partition('Thread: this one is "OliverCode 9". If its title says so and it is pinned, no rename or pin step is needed.')
        self.assertNotIn("set_session_title", before)
        self.assertNotIn("set_pinned", before)
        self.assertNotIn("set_session_model", out)
        self.assertIn("If either is missing, make these calls:", if_missing)
        state = json.loads((self.home / cmd_handoff.THREAD_SESSIONS).read_text(encoding="utf-8"))
        self.assertEqual(({"OliverCode": 9}, "s2", {}), (state["sessions"]["s2"], state["pinned"]["OliverCode"], state["reserved"]))

    def test_a_thread_that_did_not_get_writes_calls_is_given_its_title_and_the_pin(self):
        self.claim("s1")
        self.write_draft()
        out = self.read_as("pasted")
        self.assertIn('call set_session_title for app-pasted with "OliverCode 2"', out)
        self.assertIn("call set_pinned for app-pasted with pinned=true", out)
        self.assertNotIn("set_session_model", out)
        self.assertIn("call set_pinned for app-s1 with pinned=false", out)

    def test_a_chat_opened_between_write_and_read_loses_the_pin(self):
        self.claim("s1")
        self.write_draft()
        self.claim("by-hand")
        before, _, if_missing = self.read_as("s2").partition("Thread: this one is")
        self.assertIn("call set_pinned for app-by-hand with pinned=false", before)
        self.assertNotIn("by-hand", if_missing)

    def test_a_numbered_session_that_reads_a_handoff_gets_no_pin_call(self):
        self.claim("s2")
        self.claim("s1")
        self.write_draft()
        out = self.read_as("s2")
        self.assertIn('"OliverCode 1", and no new name is needed', out)
        self.assertNotIn("set_pinned", out)

    def test_write_also_unpins_a_newer_thread_that_took_the_pin(self):
        self.claim("newer")
        out = self.write_draft()
        self.assertIn("call set_pinned for app-s1 with pinned=false", out)
        self.assertIn("call set_pinned for app-newer with pinned=false", out)

    def test_the_old_thread_unpins_itself_unless_the_owner_queue_names_it(self):
        with mock.patch.object(cmd_owner, "open_items", return_value=[{"session": "s1", "status": "open"}]):
            out = self.write_draft()
        self.assertNotIn("pinned=false", out)
        self.assertIn("an open owner-queue item names the old thread, so it stays pinned", out)

    def test_a_thread_write_did_not_name_is_pinned_in_place_of_the_old_one(self):
        self.claim("s1")
        self.put("OliverCode-handoff-2026-11-26.md")
        out = self.read_as("s2")
        self.assertIn("call set_pinned for app-s2 with pinned=true", out)
        self.assertIn("call set_pinned for app-s1 with pinned=false", out)

    def test_the_new_thread_is_numbered_from_the_stored_count(self):
        self.home.mkdir()
        (self.home / cmd_handoff.THREAD_NUMBERS).write_text('{"OliverCode": 2}', encoding="utf-8")
        self.put("OliverCode-handoff-2026-11-26.md", "continue here")
        with mock.patch.dict(os.environ, thread("s2")):
            _, out = self.run_cmd("read", "OliverCode")
        self.assertIn('call set_session_title for app-s2 with "OliverCode 3"', out)
        self.assertNotIn("for s2 with", out)  # the app id, never the session key, names the thread
        self.assertIn("Owner ·", out)
        self.assertEqual({"OliverCode": 3}, json.loads((self.home / cmd_handoff.THREAD_NUMBERS).read_text(encoding="utf-8")))

    def test_the_number_wraps_after_ten(self):
        self.home.mkdir()
        (self.home / cmd_handoff.THREAD_NUMBERS).write_text('{"Shop": 10}', encoding="utf-8")
        self.put("Shop-handoff-2026-11-26.md")
        _, out = self.run_cmd("read", "Shop")
        self.assertIn('with "Shop 1"', out)

    def test_a_repo_with_no_number_starts_at_one_and_an_overwritten_handoff_uses_none(self):
        self.put("Pattern-handoff-2026-11-26.md")
        for _ in range(2):
            self.assertIn('title "OliverCode 1"', self.write_draft())
        _, out = self.run_cmd("read", "Pattern")
        self.assertIn('with "Pattern 1"', out)

    def test_a_live_helper_or_validation_never_holds_the_next_start_back(self):
        quiet_start = self.lines_with(self.write_draft("s1"), "Start:")
        with mock.patch.object(session_reap, "_ps", side_effect=AssertionError("write reads no process")), \
                mock.patch("time.sleep", side_effect=AssertionError("write never waits")):
            busy_start = self.lines_with(self.write_draft("s1"), "Start:")
        self.assertEqual(1, len(quiet_start))
        self.assertEqual(quiet_start, busy_start)

    def test_each_drain_repo_the_handoff_names_gets_a_watch(self):
        self.put("OliverCode-handoff-2026-11-26.md", "Run `olivercode drain Alpha` then `olivercode drain Beta --parallel 2`.")
        with mock.patch.object(cmd_drain, "resolve_repo", return_value=Path("/r")):
            _, out = self.run_cmd("read", "OliverCode")
        watches = self.lines_with(out, "Watch:")
        self.assertEqual(2, len(watches))
        self.assertIn("olivercode watch Alpha --until-exit` in the background", watches[0])
        self.assertIn("olivercode watch Beta --until-exit` in the background", watches[1])

    def test_a_heads_down_run_gets_a_watch_without_until_exit_and_no_other_watch_for_its_repos(self):
        self.put("OliverCode-handoff-2026-11-26.md", 'Run `olivercode drain Alpha Beta --hours 2 --cap 5 --goal "ship it"` and then `olivercode drain Alpha`.')
        with mock.patch.object(cmd_drain, "resolve_repo", return_value=Path("/r")):
            _, out = self.run_cmd("read", "OliverCode")
        watches = self.lines_with(out, "Watch:")
        self.assertEqual(2, len(watches))
        self.assertTrue(watches[0].startswith("Watch: run `olivercode watch Alpha` in the background."), watches[0])
        self.assertTrue(watches[1].startswith("Watch: run `olivercode watch Beta` in the background."), watches[1])
        self.assertNotIn("--until-exit", out)
        self.assertIn("The heads down run restarts its own drains, so no chat starts one for it", out)
        self.assertIn("and the run and its drains keep running.", out)

    def test_a_run_in_progress_gets_one_follow_line_and_no_watch_for_its_repos(self):
        self.put("OliverCode-handoff-2026-11-26.md", "Run `olivercode drain Alpha Beta --hours 2`, `olivercode drain Alpha` and `olivercode drain Other`.")
        run = {"repos": [{"slug": "o/Alpha"}, {"slug": "o/Beta"}]}
        with mock.patch.object(cmd_drain, "resolve_repo", side_effect=Path), \
                mock.patch.object(cmd_drain, "slug_of", side_effect=lambda repo: f"o/{repo.name}"), \
                mock.patch.object(cmd_headsdown, "active", return_value=run):
            _, out = self.run_cmd("read", "OliverCode")
        follow = self.lines_with(out, "Follow:")
        self.assertEqual(1, len(follow), out)
        for words in (f"Run `python3 -m lib.cmd_headsdown follow` in the background from {shlex.quote(str(REPO_ROOT.resolve() / 'scripts'))}",
                      f"When the run ends, do this with its report. {cmd_handoff.SHOW_FILE}"):
            self.assertIn(words, follow[0])
        watches = self.lines_with(out, "Watch:")
        self.assertEqual(1, len(watches), out)
        self.assertIn("olivercode watch Other --until-exit", watches[0])

    def test_with_nothing_saved_and_no_run_no_file_is_to_be_shown(self):
        self.put("OliverCode-handoff-2026-11-26.md", "Next steps: read the board.")
        _, out = self.run_cmd("read", "OliverCode")
        self.assertNotIn("Follow:", out)
        self.assertNotIn(cmd_handoff.SHOW_FILE, out)

    def test_the_old_thread_lets_go_of_every_watch_monitor_and_timer_and_lets_its_work_finish(self):
        background = self.lines_with(self.write_draft(), "Background:")
        self.assertEqual(1, len(background))
        for words in ("every watch, monitor, timer, scheduled wake-up and background command", "except a drain or a heads down run, which keeps running",
                      "stops only after that work ends. Reply with that work's result"):
            self.assertIn(words, background[0])

    def test_the_new_thread_is_told_the_replies_file_before_it_is_saved(self):
        out = self.write_draft("s1")
        replies = session_reap.replies_path("OliverCode")
        self.assertIn(str(replies), self.lines_with(out, "Start:")[0])
        self.assertIn(f"so the check saves that reply to {replies}", out)

    def test_with_close_handed_off_chats_off_no_replies_file_is_named(self):
        off = self.tmp / "local.json"
        off.write_text('{"closeHandedOffChats": false}', encoding="utf-8")
        with mock.patch.dict(os.environ, {"OLIVERCODE_LOCAL_CONFIG": str(off)}):
            out = self.write_draft("s1")
        self.assertNotIn("handoff-replies", out)
        self.assertNotIn("the check saves", out)

    def test_the_replies_file_is_named_by_read_only_once_saved_after_its_handoff(self):
        self.write_draft("s1")
        handoff_time = max(p.stat().st_mtime for p in self.folder.iterdir())
        replies = session_reap.replies_path("OliverCode")
        replies.parent.mkdir(parents=True, exist_ok=True)
        replies.write_text("older thread's replies", encoding="utf-8")
        os.utime(replies, (handoff_time - 60, handoff_time - 60))
        self.assertNotIn("Replies:", self.read_as("s2"))
        self.write_draft("s1")
        handoff_time = max(p.stat().st_mtime for p in self.folder.iterdir())
        os.utime(replies, (handoff_time + 60, handoff_time + 60))
        line = self.lines_with(self.read_as("s3"), "Replies:")[0]
        self.assertIn(f"Replies: {replies} holds what the last OliverCode thread said after its handoff.", line)
        self.assertTrue(line.endswith(cmd_handoff.SHOW_FILE), line)

    def test_the_close_tells_the_chat_to_show_the_saved_replies(self):
        entry = {"app": "app-s1", "wrote": 0.0, "project": "OliverCode"}
        self.assertNotIn(cmd_handoff.SHOW_FILE, "\n".join(cmd_handoff.close_calls(entry)))
        replies = session_reap.replies_path("OliverCode")
        replies.parent.mkdir(parents=True, exist_ok=True)
        replies.write_text("Result", encoding="utf-8")
        line = cmd_handoff.close_calls(entry)[-1]
        self.assertTrue(line.startswith(f"Replies: {replies} holds what "), line)
        self.assertTrue(line.endswith(cmd_handoff.SHOW_FILE), line)

    def test_the_retired_record_names_the_project(self):
        self.write_draft()
        self.read_as("s2")
        self.assertEqual("OliverCode", self.state()["retired"]["s1"]["project"])

    def test_read_prints_the_check_step_after_the_app_calls_and_before_any_close_step(self):
        for value, closing in ((True, "Close:"), (None, "Remote Control:"), (False, "Remote Control:")):
            with self.subTest(value):
                self.agreed(value)
                self.write_draft()
                lines = self.read_as(f"reader-{value}").splitlines()
                at = next(i for i, line in enumerate(lines) if line.startswith("Check:"))
                self.assertIn("run `olivercode handoff check`", lines[at])
                app_calls = [i for i, line in enumerate(lines) if line.startswith(("Detach:", "Title:", "Pin:"))]
                self.assertTrue(app_calls and all(i < at for i in app_calls), lines)
                later = [i for i, line in enumerate(lines) if line.startswith(("Close:", "Remote Control:", "Archive:"))]
                self.assertTrue(all(at < i for i in later), lines)
                if value is not False:
                    self.assertTrue(lines[at + 1].startswith(closing), lines)

    def test_a_bad_call_prints_the_usage(self):
        self.assertEqual(1, self.run_cmd("write", "OliverCode")[0])
        code, out = self.run_cmd("close", "--busy")
        self.assertEqual(1, code)
        self.assertIn("olivercode handoff close [--busy ID]", out)
        self.assertIn("olivercode handoff check", out)


class AutoStart(Threads, unittest.TestCase):
    """#1690: with autoStartNextChat saved true the next chat starts on a typed turn and turns its own Remote Control on."""

    def auto(self, value=True, **more):
        return self.settings_file({**({} if value is None else {"autoStartNextChat": value}), **more})

    def request(self, out):
        lines = self.lines_with(out, "Request:")
        self.assertEqual(1, len(lines), out)
        return lines[0]

    def test_a_typed_turn_starts_the_next_chat_with_no_question_and_names_the_settings_file(self):
        config = self.auto()
        out = self.write_draft()
        request = self.request(out)
        for words in (f"autoStartNextChat true in {config}, the user's settings file, records the user's request for the next chat.",
                      "On a turn the user typed, make the start call below on that turn, with no question, no card and no words from them about a new chat, "
                      "also while Remote Control is on.",
                      "The app's answer decides, so a message typed in the desktop app is never held back because Remote Control is on.",
                      "Make the start call at most once on a turn."):
            self.assertIn(words, request)
        for words in ("Card:", "own words asked", "on a later turn the owner types that asks"):
            self.assertNotIn(words, out)
        lines = out.splitlines()
        start = self.lines_with(out, "Start:")[0]
        self.assertEqual(lines.index(request) + 1, lines.index(start))
        self.assertTrue(start.endswith(f"and this prompt: {cmd_handoff.read_prompt('OliverCode', self.folder)}"), start)

    def test_any_other_turn_makes_no_start_call_and_keeps_working(self):
        self.auto()
        request = self.request(self.write_draft())
        self.assertIn("On a turn the user did not type, such as one an automated event or another session's message began, make no start call and offer "
                      "no card on this turn.", request)
        self.assertIn("When you make no start call, or the app refuses the start or would only propose it, skip every step below, keep reads narrow "
                      "and carry on in this thread.", request)
        self.assertNotIn("helper", request)

    def test_a_refused_start_is_final_for_its_turn_and_tried_again_on_each_later_typed_turn(self):
        self.auto()
        written = self.write_draft()
        for out in (written, self.read_as("s2")):
            rule = self.lines_with(out, "Refusal:")
            self.assertEqual([f"Refusal: {cmd_handoff.AUTO_FINAL}"], rule)
            for words in ("final for that turn: make no other call, card, tool, schedule or chat to get the same result, and keep working",
                          "A refused start is tried again on each later turn the user types.",
                          "declined or a permission denial answered is not made again unless the user asks for it"):
                self.assertIn(words, rule[0])
            self.assertNotIn("on a later turn the owner types", out)
        self.assertIn("Skip it when this chat already started the next one, or when the user declined it or a permission denial answered it",
                      self.request(written))

    def test_the_reading_chat_gets_the_one_call_that_turns_its_remote_control_on(self):
        config = self.auto()
        written = self.write_draft()
        self.assertNotIn("enabled=true", written)
        out = self.read_as("s2")
        self.assertEqual(1, out.count("enabled=true"))
        line = next(line for line in self.lines_with(out, "Remote Control:") if "enabled=true" in line)
        for words in ("call set_remote_control with session_id app-s2 and enabled=true, for this chat only.",
                      f"autoStartNextChat true in {config}, the user's settings file, records the user's request for this call.",
                      "If the app refuses it, would only propose it or reports Remote Control unavailable",
                      "make no other call, card, tool, schedule or chat to get the same result",
                      'tell the user once to turn on the Remote Control switch of the chat "OliverCode 1" in the app',
                      "A refusal is final for this turn.", "A declined or denied call is not made again unless the user asks for it."):
            self.assertIn(words, line)
        lines = out.splitlines()
        self.assertLess(lines.index(line), lines.index(self.lines_with(out, "Check:")[0]))
        with mock.patch.object(session_reap, "WAIT", 0):
            self.assertNotIn("enabled=true", quiet(cmd_handoff.command_handoff, ["close"])[1])

    def test_a_chat_that_reads_its_own_handoff_back_turns_nothing_on(self):
        self.auto()
        self.write_draft()
        self.assertNotIn("enabled=true", self.read_as("s1"))

    def test_each_start_and_remote_control_call_says_what_to_do_with_no_verdict(self):
        self.auto()
        written = self.write_draft()
        read = self.read_as("s2")
        entry = {"app": "app-s1", "wrote": 0.0, "project": "OliverCode"}
        calls = [self.request(written), *self.lines_with(read, "Remote Control:"), cmd_handoff.close_calls(entry)[0]]
        self.assertEqual(4, len(calls), read)  # the start, Remote Control on, the asked off call and the close's off call
        for line in calls:
            for words in ("the classifier gave no verdict because a hook changed this call's input", "make that call once more, alone, with exactly that "
                          "input. A second denial is final."):
                self.assertIn(words, line)

    def test_with_no_saved_yes_the_steps_are_as_before_and_none_turns_remote_control_on(self):
        for value in (None, False, "true", 1):
            with self.subTest(value):
                self.auto(value)
                written = self.write_draft()
                out = written + self.read_as(f"reader-{value}")
                self.assertEqual([f"Refusal: {cmd_handoff.FINAL}"] * 2, self.lines_with(out, "Refusal:"))
                self.assertIn("own words asked for the next session", self.lines_with(written, "Card:")[0])
                for words in ("Request:", "enabled=true", "no verdict"):
                    self.assertNotIn(words, out)

    def test_a_shipped_default_is_never_read_as_a_yes(self):
        self.auto(None)
        with mock.patch.dict(local_config.DEFAULTS, {"autoStartNextChat": True}):
            self.assertNotIn("Request:", self.write_draft())


class Check(Threads, unittest.TestCase):
    """`olivercode handoff check` prints only the calls whose result the app's records lack, each once (#1670)."""

    app_prefix = "local_"  # the app names each record file after its chat, local_ID.json

    def app_record(self, app, **fields):
        """The desktop app's record of the chat `app`."""
        path = self.tmp / "app" / "account" / "org" / f"{app}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"sessionId": app, **fields}), encoding="utf-8")
        return path

    def check(self, session="s2"):
        with mock.patch.dict(os.environ, {**thread(session, self.app_prefix), "OLIVERCODE_SESSIONS_DIR": str(self.tmp / "app")}):
            code, out = self.run_cmd("check")
        self.assertEqual(0, code, out)
        return out

    def taken_over(self, writer=None, **reader):
        """s2 has read s1's handoff as "OliverCode 1". Its record is top level, named and pinned and s1's unpinned, unless the fields say otherwise."""
        self.write_draft("s1")
        self.read_as("s2")
        self.app_record("local_s2", **{"title": "OliverCode 1", "titleSource": "auto", "isStarred": True, **reader})
        self.app_record("local_s1", **{"title": "Old chat", **(writer or {})})

    def test_write_read_and_check_say_a_refusal_is_final(self):
        written = self.write_draft()
        read = self.read_as("s2")
        self.app_record("local_s2")
        self.app_record("local_s1", isStarred=True)
        for name, out in (("write", written), ("read", read), ("check", self.check("s2"))):
            with self.subTest(name):
                rule = self.lines_with(out, "Refusal:")
                self.assertEqual(1, len(rule), out)
                for words in ("A refused call is not made again on that turn", "no other tool, schedule or chat is used to get its result",
                              "A refused start is tried again only on a later turn the owner types that asks for it."):
                    self.assertIn(words, rule[0])
        lines = written.splitlines()  # the Card line skips every step below it, so the rule stands above it
        self.assertLess(lines.index(self.lines_with(written, "Refusal:")[0]), lines.index(self.lines_with(written, "Card:")[0]))

    def calls(self, out):
        return [line for line in out.splitlines() if "call " in line and not line.startswith(("Refusal:", "Not done"))]

    NESTED = {"spawnedFrom": {"sessionId": "local_s1", "sideSession": True}}

    def test_check_of_a_nested_chat_prints_the_one_call_that_detaches_it(self):
        self.taken_over(**self.NESTED)
        self.assertEqual(['Detach: call detach_session with "self".'], self.calls(self.check()))

    def test_a_detached_or_placed_chat_is_not_nested(self):
        for fields in ({**self.NESTED, "lineageDetached": True}, {"spawnedFrom": {"sessionId": "local_s1", "sideSession": False}}):
            with self.subTest(fields):
                self.taken_over(**fields)
                self.assertNotIn("detach_session", self.check())

    def test_check_prints_only_the_missing_calls_and_says_a_refused_one_is_never_made_again(self):
        for reader, writer, wanted in (
                ({"title": "New chat"}, {}, ['call set_session_title for local_s2 with "OliverCode 1"']),
                ({"isStarred": False}, {}, ["call set_pinned for local_s2 with pinned=true"]),
                ({}, {"isStarred": True}, ["call set_pinned for local_s1 with pinned=false"])):
            with self.subTest(wanted):
                (self.home / cmd_handoff.THREAD_SESSIONS).unlink(missing_ok=True)
                (self.home / cmd_handoff.THREAD_NUMBERS).unlink(missing_ok=True)
                self.taken_over(writer, **reader)
                out = self.check()
                calls = self.calls(out)
                self.assertEqual(len(wanted), len(calls), out)
                for words, line in zip(wanted, calls):
                    self.assertIn(words, line)
                self.assertIn("a call that was already refused or declined is never made again", out)

    def test_check_keeps_a_title_that_has_the_owner_prefix(self):
        self.taken_over(title=f"{cmd_owner.OWNER_PREFIX} OliverCode 1")
        self.assertNotIn("set_session_title", self.check())

    def test_a_title_the_owner_set_is_never_renamed(self):
        self.taken_over(title="My own name", titleSource="user", isStarred=False)
        out = self.check()
        self.assertNotIn("set_session_title", out)
        self.assertIn("call set_pinned for local_s2 with pinned=true", out)

    def test_check_says_all_done_in_one_line_with_no_call(self):
        self.taken_over()
        self.assertEqual(['Checked: "OliverCode 1" is top level, is named and is pinned, and "Old chat" is unpinned.'], self.check().splitlines())
        self.taken_over({"isStarred": True})
        with mock.patch.object(cmd_owner, "open_items", return_value=[{"session": "s1", "status": "open"}]):
            lines = self.check().splitlines()
        self.assertEqual(1, len(lines), lines)
        self.assertIn("an open owner item keeps the last chat pinned", lines[0])
        self.assertNotIn("call ", lines[0])

    def test_check_asks_once_then_tells_the_owner_what_to_click(self):
        self.taken_over({"isStarred": True}, title="New chat", isStarred=False, **self.NESTED)
        self.assertEqual(4, len(self.calls(self.check())))
        for _ in range(2):
            lines = self.check().splitlines()
            self.assertEqual(1, len(lines), lines)
            self.assertNotIn("call set_", lines[0])
            self.assertNotIn("detach_session", lines[0])
            self.assertIn('click, in the app: Detach on "New chat"; Rename on "New chat", to "OliverCode 1"; Pin on "New chat"; Unpin on "Old chat".',
                          lines[0])
        self.read_as("s2")  # a read in the same chat forgets no call
        self.assertEqual([], self.calls(self.check()))

    def test_check_with_no_readable_record_says_so_and_prints_no_call(self):
        self.write_draft("s1")
        self.read_as("s2")
        for name, break_record in (("absent", lambda: None), ("unreadable", lambda: self.app_record("local_s2").write_text("{", encoding="utf-8"))):
            with self.subTest(name):
                break_record()
                lines = self.check().splitlines()
                self.assertEqual(1, len(lines), lines)
                self.assertIn("Could not check local_s2", lines[0])
        self.assertIn("Could not check", self.check("never-read"))

    def test_an_unreadable_writer_record_gets_no_unpin_call_and_no_all_done_line(self):
        self.write_draft("s1")
        self.read_as("s2")
        self.app_record("local_s2", title="OliverCode 1", isStarred=True)
        lines = self.check().splitlines()
        self.assertEqual(1, len(lines), lines)
        self.assertIn("Could not check whether local_s1 is unpinned", lines[0])

    def test_a_chat_that_read_its_own_handoff_checks_no_writer(self):
        self.write_draft("s1")
        self.read_as("s1")
        self.app_record("local_s1", title="OliverCode 1", isStarred=True)
        self.assertEqual(['Checked: "OliverCode 1" is top level, is named and is pinned.'], self.check("s1").splitlines())


if __name__ == "__main__":
    unittest.main()
