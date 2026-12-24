"""`olivercode drain REPO`: ordering, skips, overlap, the one restart, blocker comment, the end time, the spend cap, heads-down runs and the disk. drain_io and drain_story have their own files. Every effect is injected."""

import contextlib
import json
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
import unittest
from concurrent.futures import wait
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from _support import REPO_ROOT, access, git, quiet, scratch_repo, temp_dir

sys.path.insert(0, str(REPO_ROOT / "scripts"))
from lib import agent_loop, claims, cli, cmd_drain, cmd_headsdown, cmd_status, drain_io, drain_story, figures, run_lock, storage  # noqa: E402
from lib import limits, saved_state, settle_stopped, slowdowns  # noqa: E402
from lib.story_state import Stop  # noqa: E402
from _drain_case import BROKEN, END, END_AT, GONE_LINE, DrainStubs, FakeIo, FakeMachine, Patched, issue, reads, said, state  # noqa: E402

REAL_NOTIFY = drain_io.notify  # the suite patches `notify` per test; one row runs the real one

def having(io, **attrs):
    """`io` with its attributes set."""
    for name, value in attrs.items():
        setattr(io, name, value)
    return io

def told(notify) -> list[str]:
    """Every text sent through the patched `notify` except a story's landed notice."""
    return [c.args[0] for c in notify.call_args_list if not c.args[0].startswith("Landed: ")]

class DrainCase(Patched):
    def run_drain(self, io, st=None):
        st = st or state()
        code, out = quiet(cmd_drain.drain, io, st, sleep=lambda s: None)
        return code, out, st

    def notes_seen(self, io):
        """`io.build`'s `note` argument on every call made for it, recorded in order."""
        notes, build = [], io.build
        io.build = lambda i, wt, note: notes.append(note) or build(i, wt, note)
        return notes

    def test_notify_sends_nothing_when_the_owner_turns_notifications_off(self):  # #3343: on by default, and the run goes on either way
        settings = temp_dir(self) / "olivercode.local.json"
        with mock.patch.object(drain_io.subprocess, "run") as run, mock.patch.dict(os.environ, {"OLIVERCODE_LOCAL_CONFIG": str(settings)}):
            for text, sent in (("{}", True), ('{"notifications": false}', False)):
                with self.subTest(text):
                    settings.write_text(text)
                    run.reset_mock()
                    REAL_NOTIFY("Paused for GitHub's limit.")
                    self.assertEqual(sent, run.called)

    def run_while_story_1_builds(self, io, during, until):
        """Drain with story 1's build held open: `during` runs as it starts, and it ends once `until` is true, or after 5 seconds. Returns what
        `until` last said, the other stories built by then and the drain's output (#1583)."""
        seen, reads = {}, []
        real_build, real_list = io.build, io.list_open
        io.list_open = lambda: reads.append(getattr(io, "reread", False)) or real_list()
        def build(i, wt, note):
            if i["number"] == 1:
                during()
                for _ in range(500):
                    if until(reads):
                        break
                    time.sleep(0.01)
                seen["met"], seen["started"] = until(reads), list(io.started)
            return real_build(i, wt, note)
        io.build = build
        with mock.patch.object(cmd_drain, "RECHECK", 0.02):
            _, out, _ = self.run_drain(io)
        return seen["met"], seen["started"], out

    def test_a_recheck_with_nothing_new_reads_the_board_live_and_repeats_no_skip_line(self):  # #1583
        io = FakeIo([issue(1), issue(2, status="Backlog")], cap=4)
        reread = []
        met, started, out = self.run_while_story_1_builds(io, lambda: None, lambda reads: reread.extend(reads) or sum(reads) >= 3)
        self.assertEqual((True, [], [1]), (met, started, io.started))
        self.assertFalse(reread[0])  # the pick at the start keeps the shared board copy
        self.assertEqual(1, out.count("Skipped #2"))

    def test_a_story_closed_during_its_build_stops_its_builder_and_one_never_read_in_progress_keeps_it(self):  # #3113, #3123
        for gone in (True, False):
            io = FakeIo([issue(1)], cap=1)
            io.save_work = lambda wt, n: io.kept.append(("saved", n)) or ["f.py"]
            def build(i, wt, note):
                io.issues[:] = [] if gone else [issue(1, status="Backlog")]  # the next live read finds the story gone, or the claim's write still queued
                return {"done": False, "stopped": io.halts[1].wait(5 if gone else 0.3), "reason": "stopped", "tokens": 0, "summary": ""}
            io.build = build
            with mock.patch.object(cmd_drain, "RECHECK", 0.02):
                _, _, st = self.run_drain(io)
            self.assertEqual(gone, ("saved", 1) in io.kept and [] == st["closed"] and any("closed or moved" in c[1] for c in io.comments))

    def test_a_rebase_conflict_is_rebuilt_once_then_comments_its_refusal(self):  # #1539, #2448
        io = FakeIo([issue(1)])
        io.land = lambda wt, n: io.saved.add(n) or (False, f"{drain_io.REFUSED} rebase-conflict")
        self.run_drain(io)
        self.assertEqual([1, 1], io.started)
        self.assertEqual(([(1, f"Drain blocked: Landing failed: {drain_io.REFUSED} rebase-conflict")], [1], [1]), (io.comments, io.kept, io.released))  # the stop released its claim, so no second release comment is posted
        self.notify.assert_not_called()  # the reason stays in the comment and in status (#1950)

    def test_a_refusal_ahead_of_the_reader_parks_the_story_as_a_refused_landing_does(self):  # #1551
        weak = "Refused: this commit weakens a test, so nothing landed: tests/test_x.py:1 adds a skip."
        for word, ways in (("weakened-test", drain_story.WAYS_OUT), ("unplanned-file", drain_story.AGAIN)):  # #2447: the gate names the check that refused
            with self.subTest(word):
                io = FakeIo([issue(1)], builds={1: [{"done": False, "refused": f"{word}\n\n{weak}", "reason": weak}] * 2})
                io.land = lambda wt, n: self.fail("a refused commit reached the landing")
                notes = self.notes_seen(io)
                _, _, st = self.run_drain(io)
                self.assertEqual(["", f"{ways}\n\n{weak}"], notes)  # #1957: the builder's one second round holds the refusal and its ways out
                self.assertEqual([(1, f"Drain blocked: Landing failed: {drain_io.REFUSED} {word}\n\n{weak}")], io.comments)
                self.assertEqual(([1, 1], {1}, [1], [1]), (io.started, io.saved, io.kept, list(st["stops"])))  # no crash restart, and the card goes to Backlog after the second round
                self.notify.assert_not_called()  # the reason stays in the comment and in status (#1950)

    def test_a_story_that_stops_with_saved_work_gets_one_comment_naming_branch_files_and_reason(self):
        for build, detail, queued in (([{"done": False, "reason": "max_turns"}] * 2, "max_turns", False),  # #2956: a held stop also queues the owner
                                      ([{"done": False, "stuck": True, "split": True, "held": "a.py: no test", "earlier": "",
                                         "reason": "Split: the fresh reader returned findings a second time, so it splits."}], "splits", True)):
            with self.subTest(detail=detail):
                io = FakeIo([issue(1)], cap=1, builds={1: build})
                io.saves = {1: ["a.py", "b.py"]}
                self.run_drain(io)
                body = "\n".join(b for _, b in io.comments)
                self.assertEqual(1, len(io.comments))
                self.assertIn("story/1", body)
                self.assertIn("a.py, b.py", body)
                self.assertIn(detail, body)
                self.assertEqual(queued, bool(io.owner))

    def test_a_heads_down_runs_held_or_capped_stop_queues_no_owner_item(self):  # #2956: the session rewrites it itself, with no question
        for build in ({"done": False, "stuck": True, "held": "a.py: no test", "earlier": "", "reason": "Spend reached its threshold."},
                      {"done": False, "capped": True, "reason": "Spend reached its threshold."}):
            io = FakeIo([issue(1)], builds={1: [build]})
            io.agent = "headsdown"
            self.run_drain(io)
            self.assertEqual([], io.owner)

    def test_never_two_builders_on_the_same_files(self):
        for name, first, closed in (("one file", "scripts/lib/cmd_drain.py", [1, 2, 3]), ("a folder and a file inside it", "scripts/lib", [1, 2])):
            with self.subTest(name):
                io = FakeIo([issue(1, f"Files area: {first}"), issue(2, "Files area: scripts/lib/cmd_drain.py"), issue(3, "Files area: scripts/lib/cmd_land.py")][:len(closed)], cap=3)
                self.run_drain(io)
                self.assertEqual(sorted(io.closed), closed)
                for active in io.peak_overlap:
                    self.assertFalse({1, 2} <= active)

    def test_a_story_the_drain_cannot_build_is_kept_and_released_with_one_comment_and_no_second_session(self):  # #1296, #1299, #988
        limit = {"done": False, "usage_limit": True, "reason": "Claude usage limit reached: claude exited 1"}
        fatal = {"done": False, "fatal": True, "reason": "nothing checked the result"}
        for name, io, started, blocked, sessions, said in (
                ("no validation", having(FakeIo([issue(1)], cap=1), no_validation=True), [], [1], 0, ("Fix: add scripts/validate.sh",)),
                ("a reason a restart cannot fix", FakeIo([issue(1)], cap=1, builds={1: [fatal]}), [1], [1], 1, ("nothing checked the result",)),
                ("the usage limit", FakeIo([issue(1), issue(2)], cap=1, builds={1: [limit]}), [1], [1], 1, ("usage limit", "Drain stopped for the usage limit")),
                ("a mate landed under a lead", having(FakeIo([issue(1)]), leads={1: ("0123456789ab", "Fix the thing (#976)")}), [], [1], 0, ("Fix the thing (#976)",)),
                ("a push the repo refused", having(FakeIo([issue(1)], land_ok=False), land=lambda wt, n: (False, "RESULT push-failed")), [1], [1], 1, ("push-failed",))):
            with self.subTest(name):
                _, out, st = self.run_drain(io)
                self.assertEqual((started, [1], [1], blocked, sessions, 1), (io.started, io.kept, io.released, list(st["stops"]), st["sessions"], len(io.comments)))
                for part in said:
                    self.assertIn(part, io.comments[0][1] + out)

    def test_a_stuck_or_capped_stop_comments_the_reason_returns_the_card_and_queues_the_owner(self):  # #1318, #1515, #2956
        for flag, reason in (("stuck", "Stuck: rounds 1 and 2 failed validation the same way, so no further round starts."),
                             ("capped", "Spend $12.10 (API-price equivalent, not billed) reached the backstop of $12.00, so no further round starts.")):
            io = FakeIo([issue(1)], builds={1: [{"done": False, flag: True, "reason": reason}]})
            _, _, st = self.run_drain(io)
            self.assertEqual(([1], [1], [1], 1), (io.started, io.kept, list(st["stops"]), st["sessions"]), flag)
            self.assertEqual([(1, f"Drain stopped: {reason}")], io.comments)
            self.assertEqual([(1, {"why": f"{reason} Ask Claude in chat to resume story #1."})], io.owner)
        io = FakeIo([issue(1)])
        with mock.patch.object(agent_loop, "logged_spend", return_value=agent_loop.BACKSTOP):
            out = self.run_drain(io)[1]
        self.assertEqual(([], [], 1), (io.started, io.comments, out.count("Skipped #1: it spent")))
        self.assertIn("1 out of spend", cmd_drain.skipped_summary({1: "capped"}, "repo"))

    def test_a_story_whose_latest_two_stops_added_nothing_new_is_claimed_like_any_other_and_files_no_gap(self):  # (#3292)
        io = FakeIo([issue(1), issue(2)])
        with mock.patch.object(settle_stopped, "stopped_stories") as stopped:
            out = self.run_drain(io)[1]
        stopped.assert_not_called()  # the claim loop no longer reads the stop history to decide
        self.assertEqual([1, 2], sorted(io.started))
        self.assertNotIn("stopped twice without progress", out)
        self.assertEqual([], io.owner)

    def test_a_story_whose_rounds_changed_nothing_waits_for_the_owner_with_the_builders_reply(self):  # #1531
        idle = {"done": False, "stuck": True, "idle": True, "reason": "Stuck: rounds 1 and 2 changed nothing.", "summary": "I cannot meet scenario 2."}
        for builds in ([idle], [{"done": False, "reason": "claude exited 1"}, idle]):
            stops = {1: {"rule": "r", "gate": ""}} if len(builds) == 1 else {}  # a policy ask in the same run adds no second comment or line
            io = FakeIo([issue(1)], builds={1: [dict(b) for b in builds]}, stops=stops)
            io.commit_count = 0
            io.save_work = lambda wt, n: self.fail("a story whose rounds changed nothing saved its work")
            _, _, st = self.run_drain(io)
            self.assertEqual((len(builds), {1}, [1], [1]), (len(io.started), io.saved, io.kept, list(st["stops"])))
            self.assertEqual(1, len(io.comments))
            self.assertTrue(io.comments[0][1].startswith(drain_story.IDLE))
            self.assertIn("I cannot meet scenario 2.", io.comments[0][1])
            self.assertEqual([1], [n for n, _ in io.owner])
            self.notify.assert_not_called()  # the reason stays in the comment and in status (#1950)

    def test_the_default_drain_fills_the_machine_limit_and_parallel_overrides_it(self):
        """#1055: with no flag a drain runs up to maxBuilders less what other repos build; --parallel N wins; a bad N is refused."""
        for target, name, value in ((cmd_drain.os, "getloadavg", (0.0, 0.0, 0.0)), (drain_io.local_config, "max_builders", 4)):
            self.enterContext(mock.patch.object(target, name, return_value=value))
        self.enterContext(mock.patch("lib.health_machine.memory_pressure", return_value=(1, "", 0)))
        self.enterContext(mock.patch.object(cmd_drain.agent_loop, "_tune"))  # tested on its own
        with mock.patch.object(cmd_drain.run_lock, "building_elsewhere", return_value=3):
            self.assertEqual(1, drain_io.Io(Path("/nonexistent"), "o/r").capacity(1))
            self.assertEqual(3, drain_io.Io(Path("/nonexistent"), "o/r", parallel=3).capacity(2))
            io = drain_io.Io(Path("/nonexistent"), "o/r")  # #2091: a load hold names the busiest processes once and reaches the run report after ten minutes
            ps = mock.Mock(stdout=f"{os.getpid()} 1 5.0 /bin/builder\n9 1 190.0 /Apps/Chrome\n8 1 40.0 /usr/mds\n7 1 3.0 /bin/x\n")
            with mock.patch.object(cmd_drain.os, "getloadavg", return_value=(99.0, 0, 0)), mock.patch.object(cmd_drain.subprocess, "run", return_value=ps), \
                    mock.patch.object(cmd_drain.time, "monotonic", side_effect=[1000.0, 1000.0, 1000.0, 1000.0 + drain_io.HOLD_REPORT]), \
                    contextlib.redirect_stdout(__import__("io").StringIO()):  # busiest()'s own wording has its test in test_agent_loop.py
                self.assertEqual(1, io.capacity(1))
                io.capacity(1)
            self.assertIn("held for load for 10 minutes", io.hold_told)
            self.assertNotIn("base branch", io.hold_told)  # #2590: a run with nothing held names no base, slot or turn
            with mock.patch.object(cmd_drain.time, "monotonic", side_effect=[100.0, 100.0 + 2 * drain_io.HOLD_REPORT]), \
                    mock.patch.object(drain_io.run_lock, "path", return_value=Path("/nonexistent/o.json")):
                io.note_slot_hold(True)  # the start, then the stop, of a hold add up in slot_total
                io.note_slot_hold(False)
            io.slot_who, io.fixes = "o/other", {9: "FAIL: no module"}
            with mock.patch.object(io, "base_failure", return_value="FAIL: no module"):
                for n in (5, 6):
                    with self.assertRaises(drain_io.BaseFails):
                        io.blame("FAIL: no module", n)  # a story the base's failing line holds is named in the report
            row = {"check": "validation", "slug": "o/r", "at": "9999-01-01T00:00:00Z", "waited": 2 * drain_io.HOLD_REPORT}
            short = {**row, "waited": drain_io.HOLD_REPORT - 1}  # waits that each stay short add up to no line
            with mock.patch.object(drain_io.agent_loop, "run_log_rows", return_value=[row, {**row, "slug": "o/else"}, short, short]):
                told = io.hold_told
            for part in ("#5, #6", "FAIL: no module", "Story #9 fixes it", "held by o/other for 20 minutes", "1 built story waited over 10 minutes", "longest 20 minutes"):
                self.assertIn(part, told)
        for own, allowed in ((True, 2), (False, 1)):  # #2422: OliverCode's own validations leave the load, outside load still holds
            with self.subTest(own=own), mock.patch.object(cmd_drain.os, "getloadavg", return_value=((os.cpu_count() or 1) + 5.0, 0, 0)), \
                    mock.patch.object(cmd_drain.agent_loop, "processes", return_value=[("python3", 900.0, own)]), \
                    mock.patch.object(cmd_drain.agent_loop, "_listed", return_value=[]), \
                    mock.patch.object(cmd_drain.run_lock, "building_elsewhere", return_value=0), \
                    mock.patch.object(cmd_drain.agent_loop, "busiest", return_value=""), contextlib.redirect_stdout(__import__("io").StringIO()):
                self.assertEqual(allowed, drain_io.Io(Path("/nonexistent"), "o/r").capacity(1))
        with mock.patch.object(cmd_drain.run_lock, "building_elsewhere", return_value=6):
            self.assertEqual([0, 0], [drain_io.Io(Path("/nonexistent"), "o/r").capacity(held) for held in (0, 1)])
        with mock.patch.object(cmd_drain.run_lock, "building_elsewhere", return_value=0), mock.patch.object(cmd_drain.run_lock, "waiting_elsewhere", return_value=True), \
                mock.patch.object(cmd_drain.run_lock, "wait") as wait:  # a free builder goes to the run already waiting, and one that was not waits its turn
            io = drain_io.Io(Path("/nonexistent"), "o/r")
            with mock.patch.object(drain_io.saved_state, "read", return_value={}):
                self.assertEqual(0, io.capacity(0))
            wait.assert_called_with(io.slug, os.getpid(), True)
            with mock.patch.object(drain_io.saved_state, "read", return_value={"waiting": True}):
                self.assertEqual(1, io.capacity(0))
        seen = []
        factory = lambda repo, slug, parallel=None: seen.append(parallel) or FakeIo([])
        with mock.patch.object(cmd_drain, "resolve_repo", return_value=Path("/nonexistent")), mock.patch.object(cmd_drain, "backlog_config",
                                                                                                             return_value={"repoOwner": "o", "repoName": "r"}):
            quiet(cmd_drain.command_drain, ["r", "--foreground"], factory, lambda s: None)
            quiet(cmd_drain.command_drain, ["r", "--parallel", "2", "--foreground"], factory, lambda s: None)
            code, _ = quiet(cmd_drain.command_drain, ["r", "--parallel", "0", "--foreground"], factory, lambda s: None)
        self.assertEqual([None, 2], seen)
        self.assertEqual(2, code)

    def test_a_failing_base_keeps_waiting_for_a_builder_past_the_usual_limit(self):  # #2028
        io = FakeIo([issue(1, body="Priority: P0")], cap=[0] * 60 + [1])
        io.red = ["FAIL: test_x"]
        naps = []
        with mock.patch.object(cmd_drain.agent_loop, "log_stage", lambda *a, **k: None):
            _, out = quiet(cmd_drain.drain, io, cmd_drain.new_state(), sleep=naps.append)
        self.assertEqual([1], io.started)
        self.assertEqual(60, max(naps))
        self.assertIn("the base-fix story starts first", out)
        io = FakeIo([issue(1), issue(2)])  # a builder frees after each nap and a start takes it, so the wait starts from a minute again
        free, naps = [False], []
        io.capacity = lambda held: 1 if held or free[0] else 0
        io.claim = lambda n, size="": (io.claimed_at.__setitem__(n, 1.0), free.__setitem__(0, False))
        with mock.patch.object(cmd_drain.agent_loop, "log_stage", lambda *a, **k: None):
            _, out = quiet(cmd_drain.drain, io, cmd_drain.new_state(), sleep=lambda s: (naps.append(s), free.__setitem__(0, True)))
        self.assertEqual(([1, 2], [60, 60], 2), (io.started, naps, out.count("Waiting for a builder")))

    def test_a_wait_grows_to_an_hour_and_never_runs_past_the_end_time(self):
        self.assertEqual([60, 120, 3600, 3600], [cmd_drain.wait_seconds(n, 0) for n in (0, 1, 6, 40)])
        self.assertEqual([30, 0], [cmd_drain.wait_seconds(3, 450, 480), cmd_drain.wait_seconds(3, 500, 480)])

    def test_an_uncommitted_story_is_built_once_more_with_its_stop_and_then_blocks(self):  # #2426
        built, said = {"done": True}, "no commit on the branch"
        io = FakeIo([issue(1)], builds={1: [dict(built), dict(built)]})
        io.commit_count = 0
        notes = self.notes_seen(io)
        _, _, st = self.run_drain(io)
        self.assertEqual(([1, 1], set(), [1, 1], [1], [1, 1]), (io.started, io.on_main, io.kept, list(st["stops"]), [n for n, _ in io.comments]), said)
        self.assertIn(said, io.comments[0][1])
        self.assertEqual((True, True), (notes[1].startswith(drain_story.AGAIN), said in notes[1]))  # the retry's brief holds the first stop
        self.assertEqual([1], io.released)  # the claim is kept for the retry and released once

    def test_a_failed_reader_stops_the_story_with_its_cause_and_is_never_read_back_as_a_finding(self):  # #1489
        cause = "claude exited 1 in attempt 2, stop reason max_turns."
        io = FakeIo([issue(1)], builds={1: [{"done": False, "reader_failed": cause, "reason": "The reader failed"}]})
        _, _, st = self.run_drain(io)
        self.assertEqual(([1], [1], [1], set()), (io.started, io.kept, list(st["stops"]), io.on_main))
        self.assertEqual([1], [n for n, _ in io.comments])
        body = io.comments[0][1]
        for part in ("reader failed", "stop reason max_turns", "nothing was pushed"):
            self.assertIn(part, body)
        self.assertNotIn(drain_io.HELD, body)
        reader = drain_io.Io(Path("/nonexistent"), "o/r", runner=reads(said(body)))
        self.assertEqual("", reader.held_finding(1))

    def test_a_landed_story_closes_through_the_script_and_a_refused_close_leaves_the_card_where_it_is(self):
        for refuse, closed, blocked, said in (("", [1], [], ""), ("complete_story: #1 not completed", [], [1], "Close refused by complete_story.py")):
            with self.subTest(refuse):
                io = having(FakeIo([issue(1)]), already=True, refuse_close=refuse, land=lambda wt, n: self.fail("land ran for a story that was already on the default branch"))
                _, _, st = self.run_drain(io)
                self.assertEqual(([], closed, closed, [], blocked), (io.started, io.closed, io.moved, io.kept, list(st["stops"])))  # no builder session
                if said:
                    self.assertEqual(said, "".join(body for _, body in io.comments)[:len(said)])
                else:
                    self.assertEqual([], io.comments)

    def test_a_close_the_write_limit_refuses_waits_unfailed_then_closes_and_the_run_says_so(self):  # #2351
        io = FakeIo([issue(1)])
        io.already, io.refuse_close = True, "write failed (HTTP 403: You have exceeded a secondary rate limit)"
        _, _, st = self.run_drain(io)
        self.assertEqual(([], [], [], [1]), (io.closed, list(st["stops"]), io.comments, list(st["waiting"])))  # no comment, no stopped row
        self.assertIn("1 of them waits on GitHub's write limit", cmd_drain.waiting_line(st))
        self.assertEqual(([], [1]), (io.released, list(io.claimed_at)))  # it keeps its claim
        io.refuse_close = ""
        drain_story.close_held(io, st)
        self.assertEqual(([1], [1], {}, [1]), (io.closed, st["closed"], st["waiting"], io.released))

    def test_no_story_starts_while_a_landed_one_waits_on_a_write_limit_and_the_report_counts_it(self):  # #2351
        io, wait_for = FakeIo([issue(2)]), {"waiting": {1: (Path("/wt/1"), "", "landed")}}
        with mock.patch.object(cmd_drain.gh_budget, "blocked_until", return_value=time.time() + 3 * cmd_drain.WAIT_MAX):
            _, _, st = self.run_drain(io, {**state(), **wait_for})
        self.assertEqual([], io.started)
        with mock.patch.object(cmd_drain.gh_budget, "blocked_until", return_value=time.mktime((2026, 12, 6, 15, 5, 0, 0, 0, -1))):
            self.assertIn("1 of them waits on GitHub's write limit until about 3:05 PM and closes in order", cmd_drain.waiting_line(st))
            st["waiting"][3] = st["waiting"][1]
            self.assertIn("2 of them wait on GitHub's write limit until about 3:05 PM and close in order", cmd_drain.waiting_line(st))
        self.assertEqual("", cmd_drain.waiting_line(state()))

    def test_a_close_refused_for_an_edited_checkout_names_the_file_once_and_halts_every_later_start(self):  # #2350
        io = FakeIo([issue(1), issue(2)], cap=1)
        io.already, io.blocker = True, ""
        edited = "the installed checkout is edited (a.py) and cannot take a landing"
        refuse = "the installed checkout at /oc lacks abc even after `olivercode update`"
        io.refuse_close = refuse
        close = io.close_by_script
        io.close_by_script = lambda *a, **k: setattr(io, "blocker", edited) or close(*a, **k)  # the edit is found when the close is refused
        _, _, st = self.run_drain(io)
        self.assertEqual(([], [(1, f"Close refused: {edited}")]), (io.closed, io.stops_logged))  # story 2 never reached its close
        self.assertEqual(1, len(io.comments))
        with self.assertRaises(drain_story.CloseRefused):  # the next landed story meets the same refusal and adds no second line
            drain_story.finish(io, Path("/wt/2"), 2, "pushed")
        self.assertEqual((1, 1), (len(io.comments), len(io.stops_logged)))
        io.blocker, io.refuse_close = "", ""  # the owner fixed the checkout
        _, _, st = self.run_drain(io)
        self.assertEqual([1, 2], io.closed)

    def test_a_landing_that_puts_nothing_on_the_default_branch_closes_nothing(self):
        io = FakeIo([issue(1)])
        io.ghost_land = True
        self.run_drain(io)
        self.assertEqual((io.closed, io.moved, io.kept), ([], [], [1]))

    def run_hold(self, io, holds, st=None):
        """Drain with the hold `holds`: the epoch offsets blocked_until returns in turn (0 = free). Returns (exit code, sleeps, logged (stage, reason) rows, replay mock)."""
        naps, rows, offsets = [], [], list(holds)
        def blocked(resource=""):
            off = offsets.pop(0) if len(offsets) > 1 else offsets[0]
            return time.time() + off if off else 0.0
        with mock.patch.object(cmd_drain.gh_budget, "blocked_until", blocked), mock.patch.object(cmd_drain.gh_budget, "replay") as replay, \
                mock.patch.object(cmd_drain.agent_loop, "log_stage", lambda *a, **k: rows.append((a[2], k.get("reason", "")))):
            code, _ = quiet(cmd_drain.drain, io, st or state(), sleep=naps.append)
        return code, naps, rows, replay

    def test_a_rate_limit_hold_waits_for_the_reset_and_stops_the_run_only_if_it_is_still_on(self):  # #1314
        for name, holds, stories, code, started, stages, held in (
                ("before the board is read", [600, 0], [issue(1)], 0, [1], ["waiting"], False),
                ("mid-run, builders finish first", [0, 600, 0], [issue(1), issue(2)], 0, [1, 2], ["waiting"], False),
                ("still on after the wait", [600], [issue(1)], 1, [], ["waiting", "stopped"], True)):
            with self.subTest(name):
                io, st = FakeIo(stories, cap=1), state()
                got, naps, rows, replay = self.run_hold(io, holds, st)
                self.assertEqual((code, started, [6], stages, 1, held),
                                 (got, sorted(io.started), [n // 100 for n in naps], [r[0] for r in rows if r[0] in ("waiting", "stopped")], replay.call_count,
                                  "still on after the reset" in st.get("held", "")))

    def test_a_drain_of_the_engine_repository_refuses_and_a_scratch_copy_does_not(self):
        """#1278, #1293: any OliverCode checkout is refused unless this machine's settings name an engineBranch."""
        code, out = quiet(cmd_drain.command_drain, [str(cmd_drain.OC_ROOT)])
        self.assertEqual(1, code)
        self.assertIn("Engine changes are the owner's", out)
        self.assertFalse(cmd_drain.cmd_dispatch.is_engine(temp_dir(self)))

    def test_the_owners_engine_branch_allows_the_build_and_lands_it_on_staging(self):
        settings = temp_dir(self) / "olivercode.local.json"
        settings.write_text('{"engineBranch": "staging"}')
        with mock.patch.dict(os.environ, {"OLIVERCODE_LOCAL_CONFIG": str(settings)}):
            self.assertFalse(cmd_drain.cmd_dispatch.is_engine(cmd_drain.OC_ROOT))
            self.assertEqual("staging", cmd_drain.agent_loop.default_branch(cmd_drain.OC_ROOT))
            self.assertNotEqual("staging", cmd_drain.agent_loop.default_branch(temp_dir(self)))

class Steered(FakeIo):
    """A FakeIo under drain's own capacity rules, where each build runs until the test opens its gate (#1672)."""
    capacity, note_load_hold = drain_io.Io.capacity, drain_io.Io.note_load_hold
    note_slot_hold, parallel, calm = drain_io.Io.note_slot_hold, None, None
    hold_since, hold_cause, load_told, slot_since, slot_total, slot_who = None, "", "", None, 0.0, ""

    def __init__(self, issues):
        super().__init__(issues)
        self.gates = {i["number"]: threading.Event() for i in issues}

    def build(self, i, wt, note):
        self.gates[i["number"]].wait(5)
        return super().build(i, wt, note)

class BuilderCount(FakeMachine):
    def drive(self, io, script):
        """Drain on the fake clock. Each wait calls `script(starts)` and ends the builds of the stories it returns. A wait in which nothing
        finishes moves the clock to its end. Returns (story, clock) for each start and (clock, live read) for each board read."""
        starts, reads, real_list = [], [], io.list_open
        io.claim = lambda n, size="": starts.append((n, self.clock))
        io.list_open = lambda: reads.append((self.clock, getattr(io, "reread", False))) or real_list()

        def waited(futures, timeout, return_when):
            for n in script(starts):
                io.gates[n].set()
            done, rest = wait(futures, 0.05, return_when)
            if not done:
                self.clock += timeout
            return done, rest

        with mock.patch.object(cmd_drain, "wait", waited):
            quiet(cmd_drain.drain, io, state(), sleep=lambda s: None)
        return starts, reads

    def test_a_busy_drain_still_builds_every_story_one_at_a_time(self):
        io = Steered([issue(1), issue(2), issue(3)])
        self.load, self.level = 999.0, 4
        starts, _ = self.drive(io, lambda starts: [n for n, _ in starts])
        self.assertEqual(([1000.0] * 3, 1, [1, 2, 3]), ([at for _, at in starts], max(map(len, io.beats)), sorted(io.closed)))

class OwnRepoOnly(unittest.TestCase):
    """A drain of a repo OliverCode may not write in takes no lock, posts no claim or release and starts no builder (#1744)."""

    def setUp(self):
        self.enterContext(mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(temp_dir(self))}))
        self.repo = temp_dir(self)
        (self.repo / "docs").mkdir()
        (self.repo / "docs" / "backlog-config.json").write_text(json.dumps({"repoOwner": "o", "repoName": "r", "projectId": "PVT_x"}))
        scratch_repo(self.repo, branch="main")
        claims.write("o/r", 9, time.time(), "drain")
        self.sent = []

    def runner(self, reply):
        """A gh whose read of the account's access gets REPLY, and whose other calls read story 7."""
        def gh(args):
            self.sent.append(args)
            if access(args[1:]):
                return reply
            story = {**issue(7), "state": "open", "comments": []}
            return subprocess.CompletedProcess(args, 0, json.dumps([[]] if "--slurp" in args else story), "")
        return gh

    def runs(self, reply):
        """(exit code, output) of a drain."""
        no_builder = mock.patch.object(cmd_drain, "work_story", side_effect=AssertionError("a builder started"))
        with mock.patch.object(cmd_drain, "resolve_repo", return_value=self.repo), mock.patch.object(cmd_drain, "drain", side_effect=AssertionError("a run started")), \
                mock.patch.object(cmd_drain.run_lock, "acquire", side_effect=AssertionError("the lock was taken")), no_builder:
            yield quiet(cmd_drain.command_drain, ["r", "--foreground"], lambda repo, slug, parallel=None: drain_io.Io(repo, slug, runner=self.runner(reply)))

    def refused(self, said, reply=None):
        for code, out in self.runs(reply or access(["repos/o/r"])):
            self.assertEqual((1, 1), (code, len(out.splitlines())), out)
            self.assertIn("Refused: no run starts for ", out)
            self.assertIn(said, out)
        self.assertEqual([], [a for a in self.sent if any(x.startswith("body=") for x in a)])
        self.assertEqual("held by drain", claims.read("o/r", 9, time.time()))

    def test_a_folder_with_no_origin_starts_nothing(self):
        self.refused("has no origin")
        git(self.repo, "remote", "add", "origin", "https://github.com/o/r.git")
        for said, reply in (("cannot push to o/r", access(["repos/o/r"], push=False)), ("could not be read: HTTP 502", subprocess.CompletedProcess([], 1, "", "HTTP 502"))):
            with self.subTest(said):
                self.refused(said, reply)

class Held(FakeIo):
    """A FakeIo whose builders wait on a gate, so a stop finds every story still in flight (#1076)."""
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.gate = threading.Event()

    def build(self, i, wt, note):
        self.gate.wait(5)
        return super().build(i, wt, note)

class StoppedRun(Patched):
    def setUp(self):
        super().setUp()
        self.enterContext(mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(temp_dir(self))}))
        mock.patch.object(cmd_drain.run_scope, "_stopped", False).start()  # a stopped run refuses later runs for the life of its process (#1615)
        self.addCleanup(mock.patch.stopall)

    def test_a_stop_during_a_landing_batch_counts_the_landed_story_and_names_the_refused_one(self):  # #1875
        io = FakeIo([issue(1), issue(2)], cap=2)
        entered = threading.Event()
        def land_batch(io_, batch, say=print):
            entered.set()
            for _ in range(200):  # both builders have started and committed before the batch returns
                if len(io.started) == 2:
                    break
                time.sleep(0.01)
            time.sleep(0.2)
            return [(issue(1), "closed", ""), (issue(2), "refused", "")]
        real_wait, deadline = cmd_drain.wait, time.monotonic() + 5
        def wait(fs, timeout=None, return_when=None):
            if not entered.is_set() and time.monotonic() < deadline:
                return real_wait(fs, timeout=0.02, return_when=return_when)
            raise KeyboardInterrupt
        st = state()
        with mock.patch.object(cmd_drain, "land_batch", land_batch), mock.patch.object(cmd_drain, "wait", wait), self.assertRaises(KeyboardInterrupt):
            cmd_drain.drain(io, st, sleep=lambda s: None, say=lambda t: None)
        self.assertEqual([1], st["closed"])
        self.assertIn((2, "its landing was refused"), io.kept_reasons)

class EndTime(DrainStubs):
    """#1650: a drain starts no new story once the time in its end-time file has passed. The clock is FakeIo's."""

    def setUp(self):
        super().setUp()
        self.file = self.home / "end"
        self.file.write_text(END + "\n")
        mock.patch.dict(os.environ, {cmd_drain.END_ENV: str(self.file)}).start()

    def command(self, io, *argv):
        spawned = []
        code, out = quiet(cmd_drain.command_drain, ["r", "--foreground", *argv], lambda repo, slug, parallel=None: io, spawn=lambda cmd, **kw: spawned.append(kw))
        return code, out, spawned, self.rows()

    def passes_during_the_build(self, io):
        build = io.build

        def late(i, wt, note):
            out = build(i, wt, note)
            io.clock = END_AT
            return out

        io.build = late

    def test_a_moved_head_past_the_end_time_restarts_nothing(self):
        io = FakeIo([issue(1)])
        io.moves_on_land = True
        self.passes_during_the_build(io)
        _, _, spawned, rows = self.command(io)
        self.assertEqual(([], []), (spawned, [r for r in rows if r["stage"] == "restarting"]))

class SpendCap(DrainStubs):
    """#1844: a plain drain starts no new story or restart once the spend recorded since it started reaches its cap."""

    command = EndTime.command

    def spending(self, io, dollars):
        """`io`, whose every build records `dollars` of spend in the run log."""
        build = io.build

        def spend(i, wt, note):
            agent_loop.append_run_log({"story": f"story-{i['number']}", "round": 1, "cost_usd": dollars, "slug": "o/r",
                                       "at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")})
            return build(i, wt, note)

        io.build = spend
        return io

    def test_at_the_cap_no_new_story_starts_and_the_log_the_notification_and_watch_say_so(self):
        for argv, each, spent in (((), 60.0, "$120.00 of $100.00"), (("--cap", "20"), 12.0, "$24.00 of $20.00")):
            with self.subTest(argv=argv):
                (self.home / "run-log.jsonl").unlink(missing_ok=True)
                io = self.spending(FakeIo([issue(1), issue(2), issue(3)], cap=1), each)
                _, out, _, rows = self.command(io, *argv)
                self.assertEqual(([1, 2], [1, 2], []), (io.started, io.closed, io.kept))  # the one in progress lands, and #3 stays Ready
                reached = f"{cmd_headsdown.CAP_REACHED} {spent} ({figures.PRICE_NOTE})."
                self.assertIn(f"No new story starts. {reached}", out)
                self.assertEqual(reached, rows[-1]["reason"])
                self.assertEqual(f"{reached} 2 stories landed. Run under a minute: 2 landed, 0 stopped, 0 left.", self.notify.call_args.args[0])
                for text in (cmd_status.exit_line("r", cmd_status.run_rows(rows, "r")), cmd_status.last_run(rows, "o/r")[0]):
                    self.assertIn(reached, text)
                    self.assertTrue(text.endswith(cmd_status.CAP_NEXT), text)

    def test_a_builder_that_crashed_at_the_cap_is_not_restarted(self):
        io = self.spending(FakeIo([issue(1)], builds={1: [{"done": False, "reason": "crashed"}]}), 100.0)
        self.command(io)
        self.assertEqual([1], io.started)
        self.assertIn("spending cap was reached, so the builder was not restarted. Last reason: crashed", io.comments[0][1])

    def test_a_restart_keeps_the_cap_and_the_spend_and_a_drain_at_its_cap_does_not_restart(self):
        first = self.spending(FakeIo([issue(1)]), 12.0)
        first.moves_on_land = True
        env = self.command(first, "--cap", "20")[2][0]["env"]
        (self.home / "run-log.jsonl").unlink()  # a row the run log rolled away stays counted
        second = self.spending(FakeIo([issue(2), issue(3)], cap=1), 12.0)
        second.moves_on_land = True
        with mock.patch.dict(os.environ, env):
            _, _, spawned, rows = self.command(second, "--cap", "20")
        self.assertEqual(([2], []), (second.started, spawned))
        self.assertIn("$24.00 of $20.00", rows[-1]["reason"])

SHARED = "Files area: scripts/shared.py"

class HeadsDown(unittest.TestCase):
    """#1652: `drain` with hours starts a heads down run, `--stop` stops it, and only the run starts drains for the repos it names."""

    def setUp(self):
        root = temp_dir(self, resolve=True)
        mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(root / "home")}).start()
        os.environ.pop(cmd_drain.END_ENV, None)
        self.addCleanup(mock.patch.stopall)
        self.repos = []
        for name in ("a", "b", "c"):
            (root / name / "docs").mkdir(parents=True)
            (root / name / "docs" / "backlog-config.json").write_text(json.dumps({"repoOwner": "o", "repoName": name, "projectId": "PVT_x"}))
            self.repos.append(str(root / name))
        self.spawned = []

    def command(self, *argv, factory=None):
        def spawn(cmd, **kwargs):
            self.spawned.append((cmd, kwargs))
            return mock.Mock(pid=os.getpid())

        return quiet(cmd_drain.command_drain, list(argv), factory or (lambda *a, **k: self.fail("a drain ran")), spawn=spawn)

    def test_hours_start_a_run_over_the_repos_with_the_default_cap_and_a_goal_alone_with_no_end(self):
        a, b, _ = self.repos
        self.assertEqual(0, self.command(b, a, "--hours", "1.5")[0])
        record = cmd_headsdown.read()
        slugs = [r["slug"] for r in record["repos"]]
        self.assertEqual((["o/b", "o/a"], cmd_drain.SPEND_CAP, "", 5400),
                         (slugs, record["cap"], record["goal"],
                          round(record["until"] - record["start"])))
        self.assertEqual(["-m", "lib.cmd_headsdown"], self.spawned[0][0][-2:])
        cmd_headsdown.record_path().unlink()  # a live run refuses a second
        with self.subTest("the cap and goal named"):
            self.assertEqual(0, self.command("--goal", "clear the P1s", a, "--cap", "12.5")[0])
            record = cmd_headsdown.read()
            self.assertEqual((12.5, "clear the P1s", None),
                             (record["cap"], record["goal"], record["until"]))

    def test_wrong_use_prints_the_use_and_starts_nothing(self):
        a, b, _ = self.repos
        wrong = [[], [a, b], [a, b, "--parallel", "2"], ["--hours", "2"], [a, "--bogus"],
                 [a, "--stop", "--stop"], [a, b, "--stop"], [a, "--hours"],
                 [a, "--hours", "2", "--goal"], [a, "--hours", "2", "--goal", "--cap"],
                 [a, "--hours", "2", "--parallel", "2"], [a, "--hours", "2", "--foreground"], [a, "--parallel", "1.5"]]
        wrong += [[a, "--hours", "2", flag, bad] for flag in ("--hours", "--cap") for bad in ("0", "-1", "two", "nan", "inf", "1e12")]
        for argv in wrong:
            with self.subTest(argv=argv):
                self.assertEqual((2, f"Usage: {cli.usage_line('drain')}\n"), self.command(*argv))
        self.assertEqual(([], {}), (self.spawned, cmd_headsdown.read()))

    def test_a_repo_the_run_does_not_name_or_a_run_that_ended_refuses_nothing(self):
        self.command(self.repos[0], "--hours", "2")
        del self.spawned[:]
        self.assertEqual(0, self.command(self.repos[2])[0])
        cmd_headsdown.write({**cmd_headsdown.read(), "ended": time.time()})
        self.assertEqual(0, self.command(self.repos[0])[0])
        self.assertEqual(2, len(self.spawned))

class StaleCode(DrainStubs):
    """#1480: a drain runs the code on staging, and stops when its validation calls a command that is gone."""

    def command(self, io, argv):
        spawned = []
        code, out = quiet(cmd_drain.command_drain, argv, lambda repo, slug, parallel=None: io, spawn=lambda cmd, **kw: spawned.append((cmd, run_lock.path("o/r").exists())))
        return code, spawned, [r for r in self.rows() if r["stage"] == "restarting"]

    def test_a_gone_command_in_a_build_stops_new_stories_and_counts_nothing_against_the_story(self):
        io = FakeIo([issue(1), issue(2)], cap=1)
        io.build = mock.Mock(side_effect=drain_io.CommandGone(GONE_LINE))
        st = state()
        code, _ = quiet(cmd_drain.drain, io, st, sleep=lambda s: None)
        self.assertEqual((0, 1, [1], []), (code, io.build.call_count, list(st["stops"]), drain_story.blamed(st)))
        self.assertEqual(([1], [1]), (io.kept, io.released))
        self.notify.assert_called_once()
        self.assertIn("no longer exists", self.notify.call_args.args[0])
        self.assertEqual(1, len(io.comments))
        self.assertIn(GONE_LINE, io.comments[0][1])

GB = 1024 ** 3

class DiskAndLeftovers(DrainStubs):
    """#1712: a drain starts no builder while the disk is nearly full, and clears what runs leave when it ends. The disk and the removals are faked."""

    def setUp(self):
        super().setUp()
        mock.patch.object(cmd_drain.run_scope, "_stopped", False).start()
        self.naps, self.spawned = [], []

    def command(self, io):
        code, out = quiet(cmd_drain.command_drain, ["r", "--foreground"], lambda repo, slug, parallel=None: io, self.naps.append,
                          exit_now=lambda code: None, spawn=lambda cmd, **kw: self.spawned.append(cmd))
        return code, out, self.rows()[-1]

    def test_a_restart_reads_no_bugs_and_removes_nothing_and_the_drain_that_ends_does_both(self):
        first = FakeIo([issue(1)])
        first.moves_on_land = True
        self.command(first)
        self.assertEqual((1, 0, 0), (len(self.spawned), first.intakes, getattr(first, "cleared", 0)))
        last = FakeIo([])
        self.command(last)
        self.assertEqual((1, 1, 1), (len(self.spawned), last.intakes, last.cleared))

    def test_a_stopped_or_crashed_drain_removes_nothing(self):
        for stop, code in ((KeyboardInterrupt, 130), (RuntimeError, None)):
            io = FakeIo([])
            with self.subTest(stop.__name__), mock.patch.object(cmd_drain, "drain", side_effect=stop):
                if code:
                    self.assertEqual(code, self.command(io)[0])
                else:
                    self.assertRaises(stop, self.command, io)
                self.assertFalse(hasattr(io, "cleared"))

    def test_a_disk_that_fills_during_a_build_stops_nothing_and_builders_start_again_once_space_returns(self):
        io = FakeIo([issue(1)], cap=4)
        free, short_reads, seen, build = [20 * GB], [], {}, io.build

        def read():
            if free[0] < storage.DISK_FLOOR:
                short_reads.append(1)
            return free[0]

        def until(met):
            for _ in range(500):
                if met():
                    return
                time.sleep(0.01)

        def held_open(i, wt, note):
            if i["number"] == 1:
                free[0] = GB
                io.issues.append(issue(2))
                until(lambda: len(short_reads) >= 4)
                seen["short"] = list(io.started)
                free[0] = 20 * GB
                until(lambda: 2 in io.started)
                seen["room"] = list(io.started)
            return build(i, wt, note)

        io.free_space, io.build = read, held_open
        with mock.patch.object(cmd_drain, "RECHECK", 0.02):
            _, out, st = DrainCase.run_drain(self, io)
        self.assertEqual(([], [2]), (seen["short"], seen["room"]))  # story 1 is listed once its build ends, so story 2 built beside it
        self.assertEqual(([1, 2], [], 1, 1), (sorted(st["closed"]), io.kept, io.cleared, out.count("No builder starts")))
        self.assertNotIn("disk", st)

class DetachedRun(DrainStubs):
    """A story another session claims is one the drain cannot start (#1570)."""

class LandingDrought(DrainStubs):
    def io(self):
        slugs = {f"story-{n}": "o/r" for n in range(1, 5)}
        self.enterContext(mock.patch.dict(agent_loop.STORY_SLUG, slugs))
        return drain_io.Io(Path("/x/r"), "o/r")

    def test_one_refusal_on_two_stories_files_one_p0_unless_an_open_story_names_it(self):
        named = {**issue(7, "RESULT unplanned-file refused #1 and #2 at landing."), "author_association": "OWNER"}
        same_word = {**issue(8, "Fix unplanned-file."), "author_association": "OWNER"}  # uses the word, names no refusal result
        for open_stories, filed, epic in (([], 1, 5), ([], 1, None), ([named], 0, 5), ([same_word], 1, 5)):
            filing = mock.patch.object(drain_io.board_api, "file_story", return_value=9)
            reading = mock.patch.object(drain_io, "fetch_open", return_value=open_stories)
            config = mock.patch.object(drain_io, "backlog_config", return_value={"errorEpic": epic})
            with self.subTest(filed=filed, epic=epic), config, reading, filing as file_story:
                (self.home / "run-log.jsonl").unlink(missing_ok=True)
                io, told = self.io(), []
                io.comment, io.send_cards = lambda n, body: told.append((n, body)), lambda: None
                quiet(io.stopped, 1, Stop("refused-landing", "reader", "Landing refused: unplanned-file"))
                quiet(io.stopped, 1, Stop("refused-landing", "reader", "Landing refused: unplanned-file"))  # one story twice is no repeat
                self.assertEqual([], told)
                quiet(io.stopped, 2, Stop("end-or-cap", "builder", f"Drain blocked: {drain_io.REFUSED} unplanned-file"))
                self.assertEqual(filed, file_story.call_count)
                line = ("RESULT unplanned-file refused #1 and #2 at landing within 2 hours: "
                        "filed #9 to fix it.")
                self.assertEqual([(1, line), (2, line)][:2 * filed], told)
                if filed:
                    body = file_story.call_args.args[3]
                    self.assertIn("RESULT unplanned-file refused #1 and #2", body)
                    self.assertEqual(bool(epic), "Epic:" in body)
                    self.assertEqual(["scripts/lib/cmd_land.py", "tests/test_land.py"], drain_io.intake.files_area(body))  # neither refused story names a file, so the landing code is named
                    self.assertIn("Scenario:", body)
                    self.assertRegex(body, r"(?m)^Priority: P0\. Size: S\.")

    def test_validate_failed_is_the_stories_own_result_so_two_refusals_file_no_p0(self):
        with mock.patch.object(drain_io.board_api, "file_story") as file_story:
            io = self.io()
            io.comment, io.send_cards = lambda n, body: None, lambda: None
            quiet(io.stopped, 1, Stop("refused-landing", "builder", "Landing refused: validate-failed"))
            quiet(io.stopped, 2, Stop("refused-landing", "builder", "Landing refused: validate-failed"))
        self.assertEqual(0, file_story.call_count)

    def test_the_filed_story_names_the_files_of_both_refused_stories(self):
        stories = [{**issue(n, f"Story {n}\n\nFiles area: a{n}.py, shared.py"), "author_association": "OWNER"} for n in (1, 2)]
        with mock.patch.object(drain_io.board_api, "file_story", return_value=9) as file_story, mock.patch.object(drain_io, "fetch_open", return_value=stories), \
                mock.patch.object(drain_io, "backlog_config", return_value={}):
            io = self.io()
            io.comment, io.send_cards = lambda n, body: None, lambda: None
            quiet(io.stopped, 1, Stop("refused-landing", "reader", "Landing refused: rebase-conflict"))
            quiet(io.stopped, 2, Stop("refused-landing", "reader", "Landing refused: rebase-conflict"))
        body = file_story.call_args.args[3]
        self.assertEqual(["a1.py", "shared.py", "a2.py"], drain_io.intake.files_area(body))
        self.assertIn("Scenario:", body)
        self.assertRegex(body, r"(?m)^Priority: P0\. Size: S\.")
        picked = {**issue(9, body), "status": "Ready", "size": "S", "author_association": "OWNER"}  # a drain's pick check reads it as buildable
        self.assertEqual(("", ""), drain_io.skip_reason(picked))
        self.assertEqual(("other", claims.OUTSIDER), drain_io.skip_reason({**picked, "author_association": "NONE"}))  # an outsider's story is never started

    def test_the_beat_closes_a_landed_open_story_once_and_leaves_a_claimed_reopened_owner_gated_refused_or_failing_one_open(self):
        io = self.io()
        io.list_open = lambda: [issue(5), issue(6), {**issue(7), "state_reason": "reopened"}, issue(8, labels=("owner",)), issue(9), issue(10)]
        io.claimed = lambda i: "claimed by b2 at 2026-01-02T03:04:05Z" if i["number"] == 6 else ""
        io.landed = lambda n: True
        io.rerun = lambda n: (False, "FAIL: tests/test_mod.py::test_x") if n == 10 else (True, f"ok {n}")
        tried, told = [], []
        io.close_by_script = lambda wt, n, why, stage="landed": (tried.append((n, why, stage)), (n != 9, "refused" * (n == 9)))[1]
        io.comment = lambda n, body: told.append((n, body))
        with mock.patch.object(drain_io.run_lock, "beat"):
            for _ in range(2):
                io.closed_dry = float("-inf")
                quiet(io.beat, [])
        self.assertEqual([(5, "ok 5", "closed"), (9, "ok 9", "closed")], tried)  # the second sweep meets no story again
        self.assertEqual([(9, "The sweep could not close it: refused"), (10, "The commit's tests still fail: FAIL: tests/test_mod.py::test_x")], told)

class CloseByScript(Patched):
    pass
class NotTheStorysFailure(DrainStubs):
    """#1481: the loop holds a story whose failure the base shares, and counts it as one that tries again."""

    def setUp(self):
        super().setUp()
        self.repo = temp_dir(self)
        scratch_repo(self.repo, branch="main")

if __name__ == "__main__":
    unittest.main()
