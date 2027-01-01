"""`olivercode drain REPO`: ordering, skips, overlap, the one restart, blocker comment, the end time, the spend cap, heads-down runs and the disk. drain_io and drain_story have their own files. Every effect is injected."""

import contextlib
import json
import os
import shutil
import signal
import subprocess
import threading
import time
import unittest
from concurrent.futures import wait
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from _support import REPO_ROOT, access, git, quiet, scratch_repo, temp_dir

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

    def test_a_story_closed_during_its_build_stops_its_builder_and_one_never_read_in_progress_keeps_it(self):  # #3113, #3123, #3749
        for mode in ("gone", "queued", "again"):  # "again": read In Progress, set to Ready, claimed again while that claim's write is queued
            io = FakeIo([issue(1)], cap=1, builds={1: [{"done": True}]})
            io.save_work = lambda wt, n: io.kept.append(("saved", n)) or ["f.py"]
            if mode == "again":
                io.commit_count = 0  # the first build leaves no commit, so the drain claims the story again
            first, calls = io.build, []
            def build(i, wt, note):
                calls.append(note)
                if mode == "again" and len(calls) == 1:
                    io.issues[:] = [issue(1, status="In Progress")]
                    time.sleep(0.3)  # the drain reads the card as In Progress
                    io.issues[:] = [issue(1, status="Ready")]  # then the story is set back to Ready
                    return first(i, wt, note)
                io.issues[:] = [] if mode == "gone" else [issue(1, status="Backlog")]  # the next live read finds the story gone, or the claim's write still queued
                return {"done": False, "stopped": io.halts[1].wait(5 if mode == "gone" else 0.3), "reason": "stopped", "tokens": 0, "summary": ""}
            io.build = build
            with mock.patch.object(cmd_drain, "RECHECK", 0.02):
                _, _, st = self.run_drain(io)
            self.assertEqual(mode == "gone", ("saved", 1) in io.kept and [] == st["closed"] and any("closed or moved" in c[1] for c in io.comments), mode)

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
        for build, detail, queued in (([{"done": False, "reason": "max_turns"}] * 2, "max_turns", False),
                                      ([{"done": False, "stuck": True, "split": True, "held": "a.py: no test", "earlier": "",
                                         "reason": "Split: the fresh reader returned findings a second time, so it splits."}], "splits", False)):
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
            self.assertEqual([], io.owner)
        repeat = {"done": False, "stuck": True, "repeated_validation": True, "reason": "Stuck: rounds 2 and 3 failed validation the same way."}
        io = FakeIo([issue(1)], builds={1: [repeat]})
        with mock.patch.object(cmd_drain, "settle_stuck") as settle:  # the stronger round's repeat is a second reviewer's to judge, so it queues no owner step
            _, _, st = self.run_drain(io)
        self.assertEqual(([1], [], [1], 1), (io.kept, io.owner, list(st["stuck"]), settle.call_count))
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
            self.assertEqual([], io.owner)  # no owner line, even beside a policy ask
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
            wait.assert_called_with(io.slug, os.getpid(), True)  # #3549: a queued run keeps its mark until a builder starts
        run = {"repos": [{"slug": "o/a"}, {"slug": "o/r"}]}  # #3572: of waiting runs, the repo the heads down run names first gets the builder
        for named, a_waits, expected in ((run, True, 0), (run, False, 1), ({}, True, 1)):
            with self.subTest(named=bool(named), a_waits=a_waits), mock.patch.object(cmd_drain.run_lock, "building_elsewhere", return_value=0), \
                    mock.patch.object(drain_io.spend_record, "active", return_value=named), mock.patch.object(drain_io.run_lock, "active", return_value={"waiting": a_waits}), \
                    mock.patch.object(drain_io.run_lock, "waiting_elsewhere", return_value=a_waits), mock.patch.object(drain_io.run_lock, "wait"), \
                    mock.patch.object(drain_io.saved_state, "read", return_value={"waiting": True}):
                self.assertEqual(expected, drain_io.Io(Path("/nonexistent"), "o/r").capacity(0))
        seen = []
        factory = lambda repo, slug, parallel=None: seen.append(parallel) or FakeIo([])
        with mock.patch.object(cmd_drain, "resolve_repo", return_value=Path("/nonexistent")), mock.patch.object(cmd_drain, "backlog_config",
                                                                                                             return_value={"repoOwner": "o", "repoName": "r"}):
            quiet(cmd_drain.command_drain, ["r", "--foreground"], factory, lambda s: None)
            quiet(cmd_drain.command_drain, ["r", "--parallel", "2", "--foreground"], factory, lambda s: None)
            code, _ = quiet(cmd_drain.command_drain, ["r", "--parallel", "0", "--foreground"], factory, lambda s: None)
        self.assertEqual([None, 2], seen)
        self.assertEqual(2, code)

    def test_a_full_machine_waits_for_a_free_builder(self):
        """#1055: no free builder means wait, then start. #1821: the first wait says so, once. #3517: a wait checks each minute."""
        io = FakeIo([issue(1)], cap=[0, 0, 0, 1])
        naps, rows = [], []
        with mock.patch.object(cmd_drain.agent_loop, "log_stage", lambda *a, **k: rows.append((a[2], k.get("reason")))):
            _, out = quiet(cmd_drain.drain, io, cmd_drain.new_state(), sleep=naps.append)
        self.assertEqual(([1], [60, 60]), (io.started, naps))
        why = "for a builder held by another repo's run, checking for a free one each minute"
        self.assertEqual(1, out.count(f"Waiting {why}."))
        self.assertEqual([("waiting", why)], [r for r in rows if r[0] == "waiting"])
        io = FakeIo([issue(1)], cap=[0, 1])  # #3547: the pick's answer is the pass's answer, so a run that lets another go first keeps waiting
        with mock.patch.object(cmd_drain.agent_loop, "log_stage", lambda *a, **k: None):
            quiet(cmd_drain.drain, io, cmd_drain.new_state(), sleep=lambda s: None)
        self.assertEqual([1], io.started)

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

    def test_a_red_base_or_failed_ci_run_builds_only_p0_stories_and_posts_one_notification(self):  # #1431, #1482
        for kind, line in (("red", "FAIL: tests/test_x.py"), ("ci", "CI run https://ci.test/9 failed")):
            with self.subTest(kind):
                self.removed.reset_mock()
                self.notify.reset_mock()
                io = FakeIo([issue(1, "Priority: P1"), issue(2, "Priority: P0")], cap=1)
                setattr(io, kind, [line] * 3)
                _, out, st = self.run_drain(io)
                self.assertEqual(([2], [2]), (io.started, st["closed"]))
                self.removed.assert_called_once_with(Path("/wt/2"))  # landing removes the worktree (#2092)
                self.assertEqual(line, st["red"])  # story 1 still waits, so the run-end row says why (#1490)
                self.assertEqual(1, out.count(line))
                self.assertEqual(1, len(told(self.notify)))
                self.assertIn(line, told(self.notify)[0])
                self.assertIn("wait until staging passes", told(self.notify)[0])
                self.assertTrue(self.notify.call_args.args[0].startswith("Landed: Story 2. Run under a minute: 1 landed, 0 stopped"))
        with self.subTest("heartbeat"):  # each loop pass's wait sets the fake clock, and the build runs until the script is spent
            self.notify.reset_mock()
            sent, now, go, real_wait = [], [0], threading.Event(), cmd_drain.wait
            times = iter([500, 600, 1000, 1500, 1600])  # quiet, heartbeat, another notice, quiet since it, heartbeat

            def wait(fs, timeout, return_when):
                if (t := next(times, None)) is None:
                    go.set()
                else:
                    now[0] = t
                    if t == 1000:
                        drain_io.notify("Paused for GitHub's limit.")
                done = real_wait(fs, None if go.is_set() else 0, return_when)  # the build waits on `go`, so a pass only polls it until the script is spent
                if done[0]:
                    now[0] = 10**6  # the build finished: a long quiet, so the heartbeat names the landing
                return done

            def real_notify(text):
                with mock.patch.object(cmd_drain.subprocess, "run"):
                    REAL_NOTIFY(text)
                sent.append((now[0], text))

            self.notify.side_effect = real_notify
            io = FakeIo([issue(1, "Priority: P1")], cap=1)
            real_build = io.build
            io.build = lambda *a: (go.wait(), real_build(*a))[1]
            with mock.patch.object(cmd_drain.time, "monotonic", lambda: now[0]), mock.patch.object(cmd_drain, "wait", wait):
                self.run_drain(io)
            self.notify.side_effect = None
            work = "Working, nothing needs you. Run under a minute: 0 landed, 0 stopped, 0 left. Now: Story 1, 0 min."
            self.assertEqual([(600, work), (1000, "Paused for GitHub's limit."), (1600, work)], sent[:3])
            self.assertTrue(sent[3][1].startswith("Working, nothing needs you.") and sent[4][1].startswith("Landed: Story 1."))

    def test_the_banner_leads_with_the_state(self):
        now = 10000.0
        for building, lead, first in (([("Fix the drain heartbeat now please", now - 3000, now - 60)], "", "Running long: Fix the drain heartbeat now, 50 minutes."),
                                      ([("Fix the drain", now - 600, now - cmd_status.STALL_MINUTES * 60)], "", "Stuck: Fix the drain,"),
                                      ([("Fix the drain", now - 600, now - 60)], "Needs you: sign", "Needs you: sign Run"),
                                      ([], "", "Working, nothing needs you.")):
            with self.subTest(first):
                self.assertTrue(cmd_status.banner(now, now - 600, (1, 2, 3), building, lead).startswith(first))

    def test_the_story_filed_for_a_red_base_is_built_while_routine_stories_wait(self):  # #1787
        fix = issue(9, "Priority: P0")
        for filed, built in ((fix, [9]), (RuntimeError("boom"), [])):
            io = FakeIo([issue(1, "Priority: P1")], cap=1, builds={9: [{"done": False, "fatal": True, "reason": "x"}]})
            io.red, io.fix = ["FAIL: gate"] * 3, filed
            code, out, _ = self.run_drain(io)
            self.assertEqual((0, built, "FAIL: gate"), (code, io.started, io.asked_fix[0]))
        self.assertIn("No fix story was filed for the failing base: RuntimeError: boom.", out)

    def test_the_usual_order_returns_once_ci_passes_or_the_base_passes_after_a_landing(self):
        fatal = {2: [{"done": False, "fatal": True, "reason": "x"}]}
        for kind, line, builds, closed in (  # each fails on the first pick and passes on the next
                ("ci", "CI run https://ci.test/9 failed", fatal, [1]),
                ("red", "FAIL: gate", None, [2, 1])):
            with self.subTest(kind):
                io = FakeIo([issue(1, "Priority: P1"), issue(2, "Priority: P0")], cap=1,
                            builds=builds)
                setattr(io, kind, [line])
                _, _, st = self.run_drain(io)
                self.assertEqual(([2, 1], closed), (io.started, st["closed"]))
                if kind == "red":
                    self.assertNotIn("red", st)

    def test_a_builder_that_commits_frees_its_slot_for_the_next_story_while_the_queue_lands(self):  # #1317
        order = []
        io = FakeIo([issue(1), issue(2), issue(3)], cap=1)
        real_land = io.land
        def slow_land(wt, n):
            for _ in range(200):  # the next builder's thread logs its start a moment after the queue takes the story
                if len(io.started) > 1:
                    break
                time.sleep(0.01)
            order.append(("land", n, list(io.started)))
            return real_land(wt, n)
        io.land = slow_land
        _, _, st = self.run_drain(io)
        self.assertEqual([1, 2, 3], sorted(st["closed"]))
        self.assertIn(2, order[0][2])  # story 2 was building when story 1 was landing

    def test_a_story_that_becomes_ready_during_a_build_is_claimed_before_that_build_ends(self):  # #1583
        io = FakeIo([issue(1)], cap=4)
        met, _, _ = self.run_while_story_1_builds(io, lambda: io.issues.append(issue(2)), lambda reads: 2 in io.started)
        self.assertTrue(met)
        self.assertEqual([1, 2], sorted(io.closed))

    def test_a_full_drain_starts_a_newly_ready_story_only_after_a_builder_finishes(self):  # #1583
        io = FakeIo([issue(1)], cap=1)
        met, started, _ = self.run_while_story_1_builds(io, lambda: io.issues.append(issue(2)), lambda reads: len(reads) >= 4)
        self.assertEqual((True, [], [1, 2]), (met, started, io.started))  # no other builder ran during story 1's

    def test_committed_stories_stack_validate_once_and_land_together(self):  # #1317
        io = FakeIo([issue(1), issue(2), issue(3)], cap=3)
        _, _, st = self.run_drain(io)
        self.assertEqual([1, 2, 3], sorted(st["closed"]))
        self.assertTrue(io.stacked)  # a batch of two or more stacked, and a lone story never does
        self.assertTrue(all(len(batch) >= 2 for batch in io.stacked))
        self.assertEqual(1, len(io.stacked))  # #2587: the first commit waits for the builders still running, so all three share one validation
        self.assertEqual(3, len(io.stacked[0]))
        self.assertEqual(len(io.moved), 3)

    def test_a_committed_story_is_landed_when_github_cannot_be_read_after_it_commits(self):  # #1317
        io = FakeIo([issue(1)], cap=1)
        reads = iter([[issue(1)]])
        io.list_open = lambda: next(reads, None)
        code, _, st = self.run_drain(io)
        self.assertEqual(1, code)
        self.assertEqual([1], st["closed"])
        self.assertEqual([1], io.released)

    def test_a_story_in_a_batch_fails_its_own_landing_and_only_it_returns_to_ready(self):  # #1317, #1515
        for result in ("validate-failed", "unplanned-file"):  # each stop gets one retry
            with self.subTest(result):
                io = FakeIo([issue(1), issue(2)], cap=2)
                real_land = io.land
                gate = threading.Event()
                def land(wt, n):
                    if n == 2:
                        gate.set()  # story 1 builds on after this failed landing, not after a timer
                        return False, f"RESULT {result}"
                    return real_land(wt, n)
                io.land = land
                real_build = io.build
                def build(i, wt, note):
                    if i["number"] == 1:
                        gate.wait(5)
                    return real_build(i, wt, note)
                io.build = build
                _, _, st = self.run_drain(io)
                self.assertEqual(([1], [2], [1, 2, 2]), (st["closed"], list(st["stops"]), sorted(io.started)))  # one retry, and the second failure blocks
                self.assertEqual(([2], [1, 2]), (io.kept, sorted(io.released)))
                self.assertEqual([(2, f"Drain blocked: Landing failed: RESULT {result}")], io.comments)
                self.assertEqual([], told(self.notify))  # a story the drain retries sends nothing (#1950)

    def test_a_report_with_no_run_output_goes_back_to_the_builder_once_and_then_blocks(self):  # #2025
        io = FakeIo([issue(1)], builds={1: [{"done": True, "summary": "Done."}, {"done": True, "summary": "Done."}]})
        io.commit_count = 0  # a worktree that holds a commit is queued before the report is read
        notes = self.notes_seen(io)
        self.run_drain(io)
        self.assertEqual(["", drain_story.NO_RUN_OUTPUT], notes)  # asked once, and the second bare report is not asked again
        self.assertEqual(([], 1), (io.closed, len(io.comments)))  # blocked, and never sent to the reviewer
        for line in ("- Run output: ok", "* Run output: ok", "**Run output:** ok", ""):  # a worktree that holds a commit lands with no run output line
            with self.subTest(line):
                io = FakeIo([issue(1)], builds={1: [{"done": True, "summary": f"Done.\n{line}"}]})
                self.run_drain(io)
                self.assertEqual(([1], []), (io.closed, io.comments))

    def test_orders_p0_first_and_skips_epics_claimed_and_owner_gated(self):
        io = FakeIo([issue(1, "Priority: P2"), issue(2, "Priority: P0"), issue(3, "Work type: Epic"), issue(4, labels=["owner-gate"]), issue(5), issue(6, "Priority: P1")], cap=1)
        io.claims.add(5)
        code, out, st = self.run_drain(io)
        self.assertEqual(io.started, [2, 6, 1])
        self.assertEqual(io.closed, [2, 6, 1])
        self.assertIn("Drain done: 3 stories closed", out)
        self.assertEqual(code, 0)

    def test_a_story_with_an_open_owner_item_is_claimed_and_a_red_staging_still_builds_its_p0(self):
        for red, body, rest in ((None, "", [issue(2)]), (["FAIL: gate"], "Priority: P0", [issue(2, "Priority: P2")])):
            io = FakeIo([issue(1, body), *rest], cap=1)
            if red:
                io.red = red
            with mock.patch.object(cmd_drain.owner_queue, "open_items", return_value=[{"id": 1, "key": "policy-stop:o/r#1", "step": "x"}]), \
                    mock.patch.object(cmd_drain.owner_queue, "close"):
                out = self.run_drain(io)[1]
            self.assertEqual(([1] if red else [1, 2], 0), (io.started, out.count("an owner item for it is open")))

    def test_a_drain_that_ends_releases_a_claim_no_story_settled(self):
        io = FakeIo([issue(1)], cap=1)
        io.claimed_at[7] = 1.0  # taken, and left claimed by a held validation turn
        code, _, _ = self.run_drain(io)
        self.assertEqual((0, [1, 7], {}, []), (code, sorted(io.released), io.claimed_at, [c for c in getattr(io, "cards", []) if c[1].get("status") == "Ready"]))
        io.claimed_at[7] = 1.0
        with mock.patch.object(drain_io.claims, "write") as wrote:
            drain_io.Io.refresh_claims(io)  # the finished run renews no claim
        wrote.assert_not_called()

    def test_only_the_fields_line_or_the_label_marks_an_epic(self):  # #1514
        quoting = ("Scenario: A real epic\n    Given a body reading `Priority: P1. Size: L. Work type: Epic.`\n"
                   "    Work type: Epic\n\nPriority: P1. Size: S. Work type: Story.")
        io = FakeIo([issue(1, quoting), issue(2, "Priority: P1. Size: S. Work type: Epic.\r\n"), issue(3, "Priority: P1 · Size: L · Work type: Epic"),
                     issue(4, labels=["epic"])])
        self.run_drain(io)
        self.assertEqual([1], io.started)

    def test_only_ready_sized_stories_with_a_files_area_are_built_and_each_skip_is_named_once(self):
        io = FakeIo([issue(1, status="Backlog"), issue(2, size=""), {**issue(3), "body": "Priority: P0"}, issue(4), {**issue(5, status="Backlog", size=""), "body": ""}], cap=4)
        code, out, _ = self.run_drain(io)
        self.assertEqual(io.started, [4])
        self.assertIn("Skipped #1: it needs Status Ready (it is Backlog); set it on its card in the repo's Project.", out)
        self.assertIn("Skipped #2: it needs a Size (it has none); set it on its card in the repo's Project.", out)
        self.assertIn("Skipped #5: it needs Status Ready (it is Backlog) and a Size (it has none); set both on its card in the repo's Project.\n", out)  # #1511
        self.assertIn("Skipped #3: it names no Files area and none could be found.", out)
        self.assertEqual([3], io.asked)  # only the Ready, sized story with no area is asked about (#1316)
        self.assertEqual(1, out.count("Skipped #1:"))
        self.assertEqual(code, 0)

    def test_a_later_pass_stays_silent_about_a_skip_until_the_card_changes_and_an_idle_pass_names_its_wait(self):
        io = FakeIo([issue(1, status="Backlog")], cap=4)
        _, first, st = self.run_drain(io)
        _, again, _ = self.run_drain(io, st)
        io.issues[0]["status"] = "In Review"
        _, changed, _ = self.run_drain(io, st)
        self.assertEqual((1, 0, 1), (first.count("Skipped #1:"), again.count("Skipped #1:"), changed.count("Skipped #1:")))
        self.assertIn("Idle pass: no session started. Not started: 1 not ready to build.", first)
        self.assertEqual(" Idle: no session started.", slowdowns.pace_said(slowdowns.run_pace(0, time.time(), "o/r", 0)))

    def test_a_ready_story_with_no_files_area_gets_one_and_builds_in_the_same_run(self):
        io = FakeIo([{**issue(1), "body": "Priority: P1"}], cap=1)
        io.found = {1: "scripts/lib/cmd_drain.py"}
        code, out, _ = self.run_drain(io)
        self.assertEqual([1], io.started)
        self.assertEqual([1], io.asked)
        self.assertNotIn("Skipped", out)

    def test_an_open_story_on_the_blocked_by_line_holds_a_story_with_no_dependency_link(self):  # #1580
        for line in ("Blocked by: #2", "- Blocked by: o/r#2.", "**Blocked by:** #2 (the parser)", "blocked by: O/R#2\r"):
            io = self.with_real_blockers(FakeIo([issue(1, f"Epic: #9\n{line}\nPriority: P0"), issue(2, "Priority: P1")], cap=2))
            io.builds = {2: [{"done": False, "fatal": True, "reason": "x"}]}  # story 2 stays open
            _, out, st = self.run_drain(io)
            self.assertEqual([2], io.started, line)
            self.assertIn("Skipped #1: it is blocked by open #2.", out)
            self.assertEqual("blocker", st["skipped"][1])

    def test_a_story_builds_once_every_story_on_its_blocked_by_line_is_closed(self):  # #1580
        io = self.with_real_blockers(FakeIo([issue(1, "Blocked by: #2, #3\nPriority: P0"), issue(2), issue(3)], cap=1))
        _, out, st = self.run_drain(io)
        self.assertEqual([2, 3, 1], io.started)
        self.assertIn("Skipped #1: it is blocked by open #2, #3.", out)
        self.assertIn("Skipped #1: it is blocked by open #3.", out)
        self.assertEqual(({}, {}), (st["skipped"], st["why"]))  # a story that starts later is not reported at the run's end (#1510)

    def test_a_stopped_builder_with_a_commit_and_one_blocked_line_lands_it_and_files_the_remainder(self):
        for report, filed in (("Done but\nBlocked: `.git/config`\nadd [x] to it", True), ("Blocked: a\nBlocked: b", False), ("no block", False)):
            io = FakeIo([issue(1)], builds={1: [{"done": False, "reason": "stopped", "summary": report}]})
            with mock.patch.object(FakeIo, "file_remainder", create=True) as remainder:
                self.run_drain(io)
            self.assertEqual(filed, remainder.call_count == 1, report)
            if filed:
                self.assertIn("Blocked: `.git/config`\nadd [x] to it", remainder.call_args.args[1])

    def test_a_third_timeout_notifies_saves_to_backlog_asks_no_owner_and_the_run_settles_it_and_goes_on(self):
        io = FakeIo([issue(1), issue(2)], builds={1: [{"done": False, "stuck": True, "timed_out": True, "reason": "ran past the limit 3 times"}]})
        with mock.patch("lib.settle_stopped.settle") as settle:
            _, _, st = self.run_drain(io)
        self.assertEqual(([1, 2], [1], {1}, []), (io.started, io.kept, io.saved, io.owner))
        self.assertIn("Stuck: Story 1 timed out three times", self.notify.call_args_list[0].args[0])
        self.assertEqual(([1], 1), (list(st["stuck"]), settle.call_count))
        self.assertEqual([2], io.closed)

    def test_a_drain_whose_lock_a_stop_marked_starts_no_story(self):  # #3239
        self.enterContext(mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(temp_dir(self))}))
        io = FakeIo([issue(1), issue(2)])
        run_lock.acquire(io.slug, "drain r", time.time())
        run_lock.mark_stopping(io.slug, os.getpid())
        _, out, _ = self.run_drain(io)
        self.assertEqual([], io.started)
        self.assertIn("No new story starts. The drain was stopped.", out)

    def test_a_crashed_or_timed_out_builder_restarts_once_on_the_same_worktree_then_lands(self):  # #1515
        for reason in ("claude exited 1 in round 1.", "claude -p ran past 1800 seconds and was stopped."):
            io = FakeIo([issue(1)], builds={1: [{"done": False, "reason": reason}]})
            builds, real = [], io.build
            io.build = lambda i, wt, note: builds.append((wt, note)) or real(i, wt, note)
            _, _, st = self.run_drain(io)
            self.assertEqual([(Path("/wt/1"), ""), (Path("/wt/1"), reason)], builds)
            self.assertEqual(([1], 2, []), (io.closed, st["sessions"], io.comments))
        with self.subTest("the restarted builder gets stuck"):
            io = FakeIo([issue(1)], builds={1: [
                {"done": False, "reason": "claude exited 1"},
                {"done": False, "stuck": True, "reason": "Stuck: same failure"}]})
            _, _, st = self.run_drain(io)
            self.assertEqual(([1, 1], [1], [(1, "Drain stopped: Stuck: same failure")]),
                             (io.started, list(st["stops"]), io.comments))

    def test_a_second_crash_comments_the_blocker_starts_no_third_builder_and_moves_on(self):  # #1515
        dead = {"done": False, "reason": "out of budget"}
        cases = (([], "Drain blocked: the builder crashed or timed out again"),
                 (["a/long/path.py"] * 20, drain_story.SAVED))
        for saved, start in cases:
            with self.subTest(saved=bool(saved)):
                io = FakeIo([issue(1, "Priority: P0"), issue(2)], cap=1,
                            builds={1: [dict(dead) for _ in range(3)]})
                io.save_work = lambda wt, n: saved
                _, _, st = self.run_drain(io)
                self.assertEqual(io.started.count(1), 2)
                self.assertEqual(io.closed, [2])
                self.assertEqual([n for n, _ in io.comments if n == 1], [1])
                self.assertIn("out of budget", io.comments[0][1][:300])  # what a stopped row keeps
                self.assertTrue(io.comments[0][1].startswith(start))
                self.assertEqual(list(st["stops"]), [1])

    def test_a_required_restart_stops_every_start_says_so_once_and_the_owner_line_follows_it(self):  # #2157
        need, said, state = "A restart of the computer is required: WindowServer (process 10) holds 5.0 GB", [], {}
        with mock.patch("lib.health_machine.memory_pressure", return_value=(2, "2.8 GB", 0)), \
                mock.patch("lib.health_machine.memory_report", return_value=([need], [])), mock.patch("lib.maintain.sync_restart") as sync:
            self.assertEqual([need, need], [drain_story.restart_hold(None, state, said.append) for _ in range(2)])
            sync.assert_called_once_with(need)
        self.assertEqual([f"No builder starts: {need}"], said)
        with mock.patch("lib.health_machine.memory_pressure", return_value=(1, "", 0)), mock.patch("lib.maintain.sync_restart") as sync:
            self.assertEqual("", drain_story.restart_hold(None, state, said.append))
            sync.assert_called_once_with("")
        self.assertEqual(1, len(said))
        io = FakeIo([issue(1)], cap=4)  # a drain that reads a required restart starts no builder
        with mock.patch.object(cmd_drain, "restart_hold", return_value=need):
            self.run_drain(io)
        self.assertEqual([], io.started)

    def test_a_folder_wide_files_area_is_skipped_and_no_size_is(self):
        """A folder-wide area overlaps every story. A job of any size is built."""
        repo = temp_dir(self)
        (repo / "scripts" / "lib").mkdir(parents=True)
        wide = issue(1, body="Files area: scripts/lib, tests")
        self.assertIn("names the folder scripts/lib", drain_io.skip_reason(wide, repo)[1])
        self.assertEqual(("", ""), drain_io.skip_reason(issue(2), repo))
        for size in ("XS", "S", "M", "L", "XL"):
            self.assertEqual(("", ""), drain_io.skip_reason(issue(2, f"Size: {size}", size=size)))

    def test_the_text_size_sets_the_card_and_a_mismatch_is_logged_once(self):
        """The card says XL and the text says L, so the card follows the text."""
        io = FakeIo([issue(1, "Size: L", size="XL")], cap=4)
        _, out, _ = self.run_drain(io)
        self.assertEqual([1], io.started)
        self.assertEqual(1, out.count("its card says Size XL but its text says L"))
        self.assertIn((1, {"size": "L"}), io.cards)  # the card follows the text Size (#1348)

    def test_a_story_from_someone_else_starts_no_builder_and_no_model_reads_it(self):  # #1627
        outside = {**issue(1), "body": "Priority: P0", "author_association": "NONE"}  # no Files area, which a model would add
        io = FakeIo([outside, {**issue(2), "author_association": "CONTRIBUTOR"}, {**issue(3), "author_association": "MEMBER"}], cap=4)
        _, out, st = self.run_drain(io)
        self.assertEqual(([3], []), (io.started, getattr(io, "asked", [])))
        for n in (1, 2):
            self.assertIn(f"Skipped #{n}: {claims.OUTSIDER}.", out)
            self.assertEqual(claims.OUTSIDER, st["why"][n])

    def test_a_held_story_splits_at_once_and_is_not_built_a_third_time(self):  # #2956
        built = {"done": False, "held": "scripts/a.py: no test", "reason": "Split: the fresh reader returned findings a second time, so nothing is pushed: scripts/a.py: no test"}
        io = FakeIo([issue(1)], builds={1: [dict(built), dict(built)]})
        io.commit_count = 1
        _, _, st = self.run_drain(io)
        self.assertEqual(([1], [1], [1], 1), (io.started, io.kept, list(st["stops"]), len(io.comments)))  # no third build: it splits on the first
        self.assertIn("nothing was pushed", io.comments[0][1])
        self.assertIn(drain_io.HELD, io.comments[0][1])
        self.assertEqual([], io.owner)  # the comment holds the finding and the settle pass judges it

    def test_a_builder_with_no_commit_closes_on_a_report_the_reader_passes_and_else_waits(self):  # #1793
        report = "Scenario: A\nRun output:\nOK"
        built = {"done": False, "stuck": True, "no_commit": True, "reason": "no commit", "summary": report}
        for verdict, refuse, closed, saved, cards, said in (
                ({"verdict": "pass", "text": "PASS"}, "", [1], set(), None, ""),
                ({"verdict": "findings", "text": "Scenario B has no run output"}, "", [], {1}, [(1, {"status": "Backlog"})], "Unproven:\nScenario B has no run output"),
                ({"verdict": "pass", "text": "PASS"}, "branch story/1 holds a commit", [], set(), [(1, {"status": "Backlog"}), (1, {"status": "Backlog"})], "holds a commit"),
                ({"verdict": "none", "text": "claude exited 1"}, "", [], set(), [(1, {"status": "Backlog"})], "reader failed")):
            with self.subTest(verdict=verdict["verdict"], refuse=refuse):
                io = FakeIo([issue(1)], builds={1: [dict(built)] * 2})  # a findings verdict gives the builder one more round (#1957)
                io.verdict, io.refuse_close = verdict, refuse
                notes = self.notes_seen(io)
                self.run_drain(io)
                if verdict["verdict"] == "findings":
                    self.assertEqual(["", f"{drain_story.UNPROVEN}\n\n{verdict['text']}"], notes)
                self.assertEqual(([1, 1] if verdict["verdict"] == "findings" else [1], closed, saved, cards), (io.started, io.closed, io.saved, getattr(io, "cards", None)))
                self.assertIn(said, " ".join(body for _, body in io.comments))
                if closed:
                    self.assertEqual(((report, "met"), []), (io.close_args, io.comments))

    def test_an_audit_story_runs_its_reader_waves_and_marks_only_the_files_a_reader_finished(self):  # #2004
        audit = issue(1, "Read with the audit skill.", title="Audit the repo")
        self.assertEqual([True, False], [drain_story.is_audit(audit), drain_story.is_audit(issue(2, "audit skill"))])
        io = FakeIo([audit], builds={1: [{"done": True, "reason": "ok"}]})
        io.read_waves = lambda wt, keep: (["a.py: finding 1"], ["b.py"])
        notes = self.notes_seen(io)
        _, _, st = self.run_drain(io)
        self.assertIn("a.py: finding 1", notes[0])
        self.assertIn("b.py", notes[0])
        self.assertIn("docs/AUDITED.txt", notes[0])
        self.assertIn("b.py", " ".join(body for _, body in io.comments))
        io.read_waves, io.on_main, st["fix"] = lambda wt, keep: ([], []), set(), {1: "fix text"}  # #2478: a retry finds every file read and keeps the first pass's findings
        io.build = lambda i, wt, note: notes.append(note) or {"done": True, "summary": "Run output: ok"}
        drain_story.work_story(io, audit, st, mock.Mock())
        self.assertTrue(notes[-1].startswith("fix text") and "a.py: finding 1" in notes[-1], notes[-1])
        marked, ran = [], []

        def tool(argv, **kw):
            name, rest = Path(argv[1]).name, argv[2:]
            if name == "audit_ledger.py" and "--batches" in rest:
                out = "# batch 1: 2 files, 4 lines\na.py\nb.py\n# batch 2: 1 files, 2 lines\nc.py\nbatches: 2"
            elif name == "audit_ledger.py":
                marked.append(Path(rest[-1]).read_text().split())
                out = ""
            else:
                out = "readers: 1"
            return mock.Mock(returncode=0, stdout=out)
        replies = iter([{"code": 0, "text": "Found: none\nUnread: b.py"}, {"code": 1, "text": ""}])
        with mock.patch.object(cmd_drain.subprocess, "run", tool), mock.patch.object(drain_io.model, "run_cli", lambda *a, **k: ran.append(a[0]) or next(replies)):
            _, unread = drain_io.Io(Path("/nonexistent"), "o/r").read_waves(Path("/wt/1"))
        self.assertEqual(([["a.py"]], ["b.py", "c.py"], 2), (marked, unread, len(ran)))
        marked.clear()
        replies = iter([{"code": 0, "text": "Found: none\nUnread: ./b.py"}, {"code": 0, "text": "Found: none\nUnread: none"}])  # a file named in another form leaves its batch unread
        with mock.patch.object(cmd_drain.subprocess, "run", tool), mock.patch.object(drain_io.model, "run_cli", lambda *a, **k: next(replies)):
            _, unread = drain_io.Io(Path("/nonexistent"), "o/r").read_waves(Path("/wt/1"))
        self.assertEqual(([["c.py"]], ["a.py", "b.py"]), (marked, unread))
        marked.clear()  # #3766: findings are kept before the files are marked, and a reply with no findings line or an unsaved one leaves them pending
        order = []
        tool_marked = lambda argv, **kw: (order.append("marked") if "--mark" in argv else None) or tool(argv, **kw)
        for reply, keeps, want in (("Found: a.py:3 bug\nFound: a.py:9 bug\nUnread: none", True, ["keep", "marked"] * 2),  # two batches
                                   ("Found: none\nUnread: none", True, ["keep", "marked"] * 2),
                                   ("Found: a.py:3 bug\nUnread: none", False, ["keep"] * 2),
                                   ("ok\nUnread: none", True, [])):
            order.clear()

            def keep(text):
                order.append("keep")
                if not keeps:
                    raise OSError("list not writable")
            with mock.patch.object(cmd_drain.subprocess, "run", tool_marked), mock.patch.object(drain_io.model, "run_cli", lambda *a, **k: {"code": 0, "text": reply}):
                _, left = drain_io.Io(Path("/nonexistent"), "o/r").read_waves(Path("/wt/1"), keep)
            self.assertEqual((want, bool(left)), (order, "marked" not in want), reply)
        broken = mock.Mock(returncode=2, stdout="", stderr="ledger unreadable")
        with mock.patch.object(cmd_drain.subprocess, "run", return_value=broken), self.assertRaisesRegex(RuntimeError, "ledger unreadable"):
            drain_io.Io(Path("/nonexistent"), "o/r").read_waves(Path("/wt/1"))
        io = FakeIo([audit])
        io.read_waves = mock.Mock(side_effect=RuntimeError("ledger unreadable"))
        _, _, st = self.run_drain(io)
        self.assertEqual(([], [1]), (io.started, [n for n, _ in io.comments]))
        self.assertIn("ledger unreadable", io.comments[0][1])

    def test_the_readers_mark_the_story_worktree_and_leave_the_checkout_the_drain_started_from_unchanged(self):
        root = scratch_repo(temp_dir(self), files={"a.py": "x = 1\n"})
        wt = temp_dir(self) / "story"
        git(root, "worktree", "add", "-q", "-b", "story", str(wt))
        io, real = drain_io.Io(root, "o/r"), subprocess.run
        with mock.patch.object(drain_io.model, "run_cli", lambda *a, **k: {"code": 0, "text": "Found: none\nUnread: none"}), \
                mock.patch.object(drain_io, "AUDIT_SCRIPTS", REPO_ROOT / "skills" / "audit" / "scripts"), \
                mock.patch.object(drain_io.subprocess, "run", lambda argv, **kw: mock.Mock(returncode=0, stdout="readers: 1") if Path(argv[1]).name == "load_guard.py" else real(argv, **kw)):
            _, unread = io.read_waves(wt)
        self.assertEqual([], unread)
        self.assertIn("a.py", (wt / "docs" / "AUDITED.txt").read_text())
        self.assertFalse((root / "docs" / "AUDITED.txt").exists())
        self.assertEqual("", git(root, "status", "--porcelain").stdout)

    def test_a_policy_stopped_builder_is_not_restarted_and_the_owner_hears_once(self):
        stop = {"rule": "triggers.deleteFiles", "gate": "Owner identifiers", "finding": "scripts/lib/x.py:4 owner identifier", "file": "scripts/lib/x.py"}
        io = FakeIo([issue(1)], builds={1: [{"done": False, "no_commit": True, "reason": "commit refused"}]}, stops={1: stop})
        io.commit_count = 0  # the builder left no commit, so the ask stops it (#1473)
        io.read_report = lambda *a: self.fail("a fresh reader judged the report of a policy-stopped builder")
        _, out, st = self.run_drain(io)
        self.assertEqual(io.started, [1])
        self.assertEqual(list(st["stops"]), [1])
        self.assertEqual(io.kept, [1])
        self.assertEqual([(1, stop)], io.owner)
        self.assertEqual([1], [n for n, _ in io.comments])
        body = io.comments[0][1]
        for part in ("Gate: Owner identifiers", "Last finding: scripts/lib/x.py:4 owner identifier", "File: scripts/lib/x.py", "Next: run the diagnosing-bugs loop"):
            self.assertIn(part, body)

    def test_the_1012_failure_log_replays_to_one_comment_and_no_restart(self):
        """#1058: five owner-identifier blocks then six policy asks, all on OliverCode-1012. Before the fix drain restarted three times."""
        home = temp_dir(self)
        log = home / "failures.log"
        rows = [f"2026-11-23T16:{m:02d}:{s:02d}Z\tOliverCode-1012\tOwner identifiers\tscripts/lib/owner.py:9 owner identifier found\n" for m, s in ((12, 0), (13, 0), (14, 0), (15, 0), (16, 0))]
        rows += [f"2026-11-23T16:{m:02d}:00Z\tOliverCode-1012\tpolicy\task triggers.deleteFiles\n" for m in range(19, 27)]
        rows.append("2026-11-23T16:20:30Z\tOliverCode-1012\thook-crash\tpretool_guard crashed\n")  # #2287: a crash is no commit gate
        log.write_text("".join(rows), encoding="utf-8")

        class Replay(FakeIo):
            def policy_stop(self, n, wt):
                return drain_io.policy_stop_in("OliverCode-1012", "2026-11-23T16:12:00Z")

        io = Replay([issue(1012)], builds={1012: [{"done": False, "reason": "commit refused"} for _ in range(4)]})
        io.commit_count = 0
        with mock.patch.dict(os.environ, {"OLIVERCODE_FAILURE_LOG": str(log)}):
            _, out, st = self.run_drain(io)
        self.assertEqual(io.started, [1012])
        self.assertEqual(1, len(io.comments))
        self.assertIn("File: scripts/lib/owner.py", io.comments[0][1])
        self.assertEqual(list(st["stops"]), [1012])
        with mock.patch.dict(os.environ, {"OLIVERCODE_FAILURE_LOG": str(log)}):
            self.assertEqual(("", ""), tuple(drain_io.policy_stop_in("OliverCode-1012", "2026-11-23T16:17:00Z")[k] for k in ("gate", "finding")))

    def test_a_builder_that_got_past_an_ask_and_committed_is_not_policy_stopped(self):  # #1473
        stop = {"rule": "triggers.deleteFiles", "gate": "", "finding": "", "file": "", "command": "git rm -r old"}
        io = FakeIo([issue(1)], builds={1: [{"done": True}]}, stops={1: stop}, land_ok=False)
        _, out, st = self.run_drain(io)
        self.assertEqual([], io.owner)
        self.assertFalse(any("Stopped by the policy" in c for _, c in io.comments))

    def test_a_checkout_or_fence_that_cannot_take_a_landing_stops_the_drain_before_any_build(self):  # #2026, #2930
        for attr, text in (("blocker", "the installed checkout is edited (a.py) and cannot take a landing"),
                           ("fence", "fatal: Unable to create '.git/worktrees/x/index.lock': Operation not permitted")):
            with self.subTest(attr):
                io = having(FakeIo([issue(1)]), **{attr: text})
                self.run_drain(io)
                self.assertEqual(([], []), (io.started, io.closed))
                if attr == "fence":
                    self.assertIn(text, self.notify.call_args.args[0])  # the stop reason is the whole notice text

    def test_one_crashed_worker_blocks_its_story_and_the_others_continue(self):
        io = FakeIo([issue(1, "Priority: P0"), issue(2)], cap=1)
        real = io.build
        def build(i, wt, note):
            if i["number"] == 1:
                raise ValueError("boom")
            return real(i, wt, note)
        io.build = build
        code, _, st = self.run_drain(io)
        self.assertEqual((0, [1], [2]), (code, list(st["stops"]), st["closed"]))
        self.assertEqual(1, io.released.count(1))  # one release comment from the drain (#1875)
        self.assertTrue(any(n == 1 and "boom" in body for n, body in io.comments))

    def test_a_board_rest_cannot_read_stops_the_drain_with_that_reason_and_one_stopped_row(self):  # #1310
        io = FakeIo([])
        io.unread = "the board could not be read over REST"
        io.list_open = lambda: None
        rows = []
        with mock.patch.object(cmd_drain.agent_loop, "log_stage", lambda *a, **k: rows.append((a[2], k.get("reason", "")))):
            code, out = quiet(cmd_drain.drain, io, state())
        self.assertEqual((code, rows), (1, [("stopped", io.unread)]))
        self.assertIn("the board could not be read over REST", out)

    def test_a_bare_repo_name_finds_a_worktree_and_prefers_repo_root(self):
        """#1336, #1298: a checkout outside repoRoot finds a bare name under it, and PATH runs a checkout directly under repoRoot, while `oc-staging` sits in the older repoRoot/_worktrees."""
        root = Path(temp_dir(self))
        made = {}
        for key, rel in (("tree", "_worktrees/oc-staging"), ("top", "oc-staging")):
            made[key] = root / rel
            (made[key] / "docs").mkdir(parents=True)
            (made[key] / "docs" / "backlog-config.json").write_text("{}")
        with mock.patch.object(drain_io, "placement_config", return_value=mock.Mock(root=root, worktrees=root / "_worktrees.noindex")), mock.patch.object(drain_io, "OC_ROOT", root / "olivercode"):
            self.assertEqual(made["top"].resolve(), drain_io.resolve_repo("oc-staging"))
            (made["top"] / "docs" / "backlog-config.json").unlink()
            self.assertEqual(made["tree"].resolve(), drain_io.resolve_repo("oc-staging"))
            self.assertIsNone(drain_io.resolve_repo("missing-repo"))

    def test_without_an_engine_branch_the_default_is_the_origin_head_of_a_clone_the_test_builds(self):  # #1628
        """The checkout's own branch and remotes do not matter: a clone of a repo whose trunk is `trunk` has origin/HEAD `trunk`."""
        settings = temp_dir(self) / "olivercode.local.json"
        settings.write_text("{}")
        src = scratch_repo(temp_dir(self) / "src", branch="trunk", files={"a.py": "x"})
        clone = temp_dir(self) / "clone"
        git(clone.parent, "clone", "-q", str(src), str(clone))
        with mock.patch.dict(os.environ, {"OLIVERCODE_LOCAL_CONFIG": str(settings)}):
            self.assertEqual("trunk", cmd_drain.agent_loop.default_branch(clone))

class Steered(FakeIo):
    """A FakeIo under drain's own capacity rules, where each build runs until the test opens its gate (#1672)."""
    capacity, earlier_waits, note_load_hold = drain_io.Io.capacity, drain_io.Io.earlier_waits, drain_io.Io.note_load_hold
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

    def test_a_calm_computer_reaches_four_one_builder_every_two_minutes(self):
        io = Steered([issue(n) for n in range(1, 6)])
        starts, reads = self.drive(io, lambda starts: io.gates if self.clock >= 2000 else ())
        self.assertEqual([(1, 1000.0), (2, 1120.0), (3, 1240.0), (4, 1360.0)], starts[:4])
        self.assertEqual(4, max(map(len, io.beats)))
        self.assertGreaterEqual(starts[4][1], 2000)  # the fifth waited for a build to finish
        self.assertEqual([1, 2, 3, 4, 5], sorted(io.closed))
        self.assertEqual([(1000.0, False), (1120.0, False), (1240.0, True), (1360.0, False)], reads[:4])  # a start's wait forces no live read

    def test_a_load_that_rises_on_the_way_up_holds_back_the_replacement_until_it_falls(self):
        io = Steered([issue(n) for n in range(1, 5)])
        self.load = 0.0

        def script(starts):
            if self.clock >= 3000:
                return io.gates
            if len(starts) < 2:
                return ()
            self.load = 8.1 if self.clock < 2000 else 8.0
            return (1,)

        starts, _ = self.drive(io, script)
        self.assertEqual([(1, 1000.0), (2, 1120.0)], starts[:2])
        self.assertGreaterEqual(starts[2][1], 2000)  # none replaced story 1 while the load stayed above the cores
        self.assertEqual(120, starts[3][1] - starts[2][1])
        self.assertEqual([1, 2, 3, 4], sorted(io.closed))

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

    def test_a_stop_releases_the_stories_in_flight_and_writes_no_ready_card(self):
        """#1076: Ctrl-C or SIGTERM releases the claim on every story the run was building and does not wait for their builders."""
        io = Held([issue(1), issue(2)], cap=2)
        self.addCleanup(io.gate.set)
        with mock.patch.object(cmd_drain, "wait", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            cmd_drain.drain(io, state(), sleep=lambda s: None, say=lambda t: None)
        self.assertEqual(([1, 2], [1, 2], []), (sorted(io.kept), sorted(io.released), [c for c in getattr(io, "cards", []) if c[1].get("status") == "Ready"]))

    def test_sigterm_releases_the_run_lock_and_the_handler_is_put_back(self):
        """#1076: SIGTERM raises inside the run, so the process ends with 130 after the lock is released."""
        levels = limits.state_file()
        levels.parent.mkdir(parents=True, exist_ok=True)
        levels.write_text("{}")  # the limits an earlier run left

        def stopped(io, st, sleep=None):
            self.assertFalse(levels.exists())
            os.kill(os.getpid(), signal.SIGTERM)
            time.sleep(5)  # the handler raises before this returns
            return 0

        ended = []
        previous = signal.getsignal(signal.SIGTERM)
        with mock.patch.object(cmd_drain, "resolve_repo", return_value=Path("/x")), mock.patch.object(cmd_drain, "backlog_config", return_value={"repoOwner": "o", "repoName": "r"}), \
                mock.patch.object(cmd_drain.cmd_dispatch, "origin_slug", return_value="o/r"), mock.patch.object(cmd_drain, "drain", side_effect=stopped):
            code, _ = quiet(cmd_drain.command_drain, ["r", "--foreground"], lambda repo, slug, parallel=None: FakeIo([]), exit_now=ended.append)
        self.assertEqual([130], ended)
        self.assertFalse(run_lock.path("o/r").exists())
        self.assertEqual(previous, signal.getsignal(signal.SIGTERM))

    def test_a_new_run_releases_the_local_claims_no_live_run_holds_and_leaves_other_repos_alone(self):
        """#1076: a claim a stopped run left behind is released when the next run takes the lock, so the story is eligible in its normal order."""
        now = time.time()
        claims.write("o/r", 7, now, "drain")
        claims.write("o/s", 8, now, "drain")
        claims.write("o/r", 9, now, "drain")
        io = FakeIo([])
        out = []
        self.assertTrue(cmd_drain.take_run(io, "o/r", "drain r", say=out.append))
        self.assertEqual([7, 9], io.released)
        self.assertIn("Released the claims no run holds: #7, #9", out[-1])
        self.assertEqual("held by drain", claims.read("o/s", 8, now))
        with self.subTest("a run that handed over still finishes #7"):
            io = FakeIo([])
            held = {"pid": 1, "building": [7]}
            with mock.patch.object(cmd_drain.run_lock, "finisher", return_value=held):
                self.assertTrue(cmd_drain.take_run(io, "o/r", "drain r", say=out.append))
            self.assertEqual([], io.released)

    def test_a_drain_hands_off_only_when_no_earlier_drain_is_still_finishing(self):
        for finishing, handed in (({"pid": 1, "building": [7]}, False), ({}, True)):
            with self.subTest(finishing=bool(finishing)), \
                    mock.patch.object(cmd_drain.run_lock, "finisher", return_value=finishing), \
                    mock.patch.object(cmd_drain.run_lock, "hand_off") as lock, \
                    mock.patch.object(cmd_drain, "start_again") as again:
                st = {"moved": "head1"}
                self.assertEqual(handed, cmd_drain.hand_off([], Path("/x"), "o/r", 2, st, None))
                self.assertEqual(handed, lock.called and again.called)

    def test_a_new_run_leaves_a_chat_sessions_claim_which_counts_as_free_once_stale(self):
        """#1536: only a runner's claim is released, so a story a chat session is building is skipped as claimed until its claim ages out."""
        now = time.time()
        claims.write("o/r", 7, now, "238bb789-a732-4d0d-871f-97cec369e8a4")
        io = FakeIo([])
        self.assertTrue(cmd_drain.take_run(io, "o/r", "drain r", say=lambda t: None))
        self.assertEqual([], io.released)
        reader = drain_io.Io(Path("/x"), "o/r")
        self.assertTrue(reader.claimed({"number": 7}))
        with mock.patch.object(cmd_drain.time, "time", return_value=now + claims.log_action.CLAIM_HOURS * 3600 + 1):
            self.assertFalse(reader.claimed({"number": 7}))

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

    def test_once_the_time_passes_the_builders_and_landings_finish_no_builder_starts_and_the_run_end_says_so(self):
        io = Held([issue(1), issue(2), issue(3)], cap=2)
        claimed = []

        def claim(n, size=""):
            claimed.append(n)
            io.clock = END_AT if len(claimed) == 2 else 0.0  # the time passes while both builders still run

        io.claim = claim
        with mock.patch.object(cmd_drain, "wait", lambda *a, **k: io.gate.set() or wait(*a, **k)):
            code, out, spawned, rows = self.command(io)
        self.assertEqual((0, [1, 2], [1, 2], []), (code, sorted(io.started), sorted(io.closed), spawned))
        self.assertEqual((2, cmd_drain.END_REACHED), (rows[-1]["landed"], rows[-1]["reason"]))
        self.assertEqual(1, out.count("No new story starts."))

    def test_a_time_moved_to_now_starts_no_new_story_at_the_next_check(self):
        self.file.write_text("2027-01-01T00:00+00:00")
        io = FakeIo([issue(1, SHARED), issue(2, SHARED)], cap=1)
        io.clock = END_AT
        land = io.land
        io.land = lambda wt, n: self.file.write_text(END) and land(wt, n)
        _, _, _, rows = self.command(io)
        self.assertEqual(([1], [1]), (io.started, io.closed))
        self.assertEqual(cmd_drain.END_REACHED, rows[-1]["reason"])

    def test_a_builder_that_crashed_after_the_end_time_is_not_restarted(self):
        io = FakeIo([issue(1)], builds={1: [{"done": False, "reason": "crashed"}]})
        self.passes_during_the_build(io)
        io.save_work = mock.Mock()
        _, _, _, rows = self.command(io)
        self.assertEqual(([1], [1], [1]), (io.started, io.kept, io.released))
        io.save_work.assert_not_called()
        self.assertEqual(1, len(io.comments))
        self.assertIn("end time was reached, so the builder was not restarted. Last reason: crashed", io.comments[0][1])
        self.assertEqual(1, rows[-1]["stopped"])

    def test_the_variable_leaves_the_builders_environment_and_goes_to_the_restart(self):
        io = FakeIo([issue(1)])
        io.moves_on_land = True
        seen, build = [], io.build
        io.build = lambda *a: seen.append(os.environ.get(cmd_drain.END_ENV)) or build(*a)
        _, _, spawned, _ = self.command(io)
        self.assertEqual([None], seen)
        self.assertEqual([str(self.file)], [kw["env"][cmd_drain.END_ENV] for kw in spawned])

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
        cmd_headsdown.record_path().unlink()
        with self.subTest("no cap asked for"):
            self.assertEqual(0, self.command("--goal", "clear the P1s", a, "--no-cap")[0])
            self.assertIsNone(cmd_headsdown.read()["cap"])

    def test_wrong_use_prints_the_use_and_starts_nothing(self):
        a, b, _ = self.repos
        wrong = [[], [a, b], [a, b, "--parallel", "2"], ["--hours", "2"], [a, "--bogus"],
                 [a, "--stop", "--stop"], [a, b, "--stop"], [a, "--hours"],
                 [a, "--hours", "2", "--goal"], [a, "--hours", "2", "--goal", "--cap"],
                 [a, "--hours", "2", "--parallel", "2"], [a, "--hours", "2", "--foreground"], [a, "--parallel", "1.5"],
                 [a, "--no-cap"], [a, "--hours", "2", "--cap", "5", "--no-cap"]]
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

    def test_one_repo_and_no_run_option_drains_as_before(self):
        self.assertEqual(0, self.command(self.repos[0], "--parallel", "2", "--cap", "20")[0])
        self.assertEqual(["drain", self.repos[0], "--parallel", "2", "--cap", "20", "--foreground"], self.spawned[0][0][-7:])
        self.assertEqual({}, cmd_headsdown.read())
        b = Path(self.repos[1])  # #1802: a config still holding the example's placeholders is refused before anything detaches
        shutil.copy(REPO_ROOT / "shared" / "backlog-config.example.json", b / "docs" / "backlog-config.json")
        for argv in ([str(b)], [str(b), "--foreground"]):
            with self.subTest(argv=argv):
                code, out = self.command(*argv)
                self.assertEqual(1, code, out)
                self.assertIn(f"`olivercode backlog-setup {b} --apply`", out)
        self.assertEqual(1, len(self.spawned))
        with mock.patch.dict(os.environ, {cmd_drain.END_ENV: str(cmd_headsdown.end_path())}):  # a heads down run's own drain is unchanged
            self.assertEqual(0, self.command(str(b))[0])
        (b / "docs" / "backlog-config.local.json").write_text("{}")  # a repo with its own local config is not checked
        self.assertEqual(0, self.command(str(b))[0])
        self.assertEqual(3, len(self.spawned))

    def test_stop_with_a_repo_tells_only_that_repos_drain_to_stop(self):  # #3240
        a, b, _ = self.repos
        slugs = [cmd_drain.slug_of(Path(r)) for r in (a, b)]
        for slug in slugs:
            run_lock.acquire(slug, "drain", time.time())
        self.assertEqual(0, self.command(a, "--stop")[0])
        self.assertEqual([True, False], [run_lock.stopping(slug, os.getpid()) for slug in slugs])
        self.assertFalse(cmd_headsdown.stop_path().exists())
        self.assertEqual(1, self.command(a, b, "--hours", "2")[0])  # the owner's stop holds against a new start
        run_lock.clear_repo_stop()
        with self.subTest("a heads down run keeps the repo stopped"):
            self.command(a, b, "--hours", "2")
            self.assertEqual(0, self.command(a, "--stop")[0])
            record = cmd_headsdown.read()
            self.assertEqual([slugs[0]], record["stopped"])
            stale = {"stopped": [], "repos": record["repos"]}
            cmd_headsdown.take_written(stale)
            self.assertEqual([slugs[0]], stale["stopped"])

    def test_stop_tells_the_run_in_progress_to_stop(self):
        self.command(self.repos[0], "--hours", "2")
        self.assertEqual(0, self.command("--stop")[0])
        self.assertTrue(cmd_headsdown.stop_path().exists())
        self.assertEqual(1, len(self.spawned))

    def test_a_repo_the_run_names_gets_no_drain_from_anything_but_the_run(self):
        self.command(*self.repos[:2], "--hours", "2")
        del self.spawned[:]
        other = Path(os.environ["OLIVERCODE_HOME"]) / "other-end"
        for env in ({}, {cmd_drain.END_ENV: str(other)}):
            for argv in ([self.repos[0]], [self.repos[1], "--foreground"]):
                with self.subTest(env=env, argv=argv), mock.patch.dict(os.environ, env):
                    code, out = self.command(*argv)
                    self.assertEqual((1, 1), (code, out.count("\n")), out)
                    for part in ("starts that repo's drains itself", "`olivercode drain --stop`"):
                        self.assertIn(part, out)
        self.assertEqual([], self.spawned)
        self.assertFalse(run_lock.path("o/a").exists())

    def test_the_runs_own_drains_and_their_restarts_pass(self):
        self.command(self.repos[0], "--hours", "2")
        del self.spawned[:]

        def moved(io, state, sleep=None):
            state.update(head="head0", moved="head1")
            return 0

        mine = {cmd_drain.END_ENV: str(cmd_headsdown.end_path())}
        with mock.patch.dict(os.environ, mine), mock.patch.object(cmd_drain, "drain", side_effect=moved), mock.patch.object(drain_io, "notify"):
            self.assertEqual(0, self.command(self.repos[0], "--foreground", factory=lambda *a, **k: FakeIo([]))[0])
        restart = self.spawned[0][1]["env"]
        self.assertEqual(mine[cmd_drain.END_ENV], restart[cmd_drain.END_ENV])
        self.assertNotIn(cmd_drain.SPEND_ENV, restart)  # only the run's own cap applies to its drains (#1844)
        with mock.patch.dict(os.environ, restart):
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

    def test_a_moved_head_starts_no_new_story_and_restarts_the_drain_once_with_the_same_flags(self):
        io = FakeIo([issue(1, SHARED), issue(2, SHARED)], cap=1)  # story 2 shares a file, so it cannot start before story 1 lands
        io.moves_on_land = True
        code, spawned, rows = self.command(io, ["r", "--parallel", "1", "--foreground"])
        self.assertEqual((0, [1], [1]), (code, io.started, io.closed))
        self.assertEqual(1, len(spawned))
        cmd, locked = spawned[0]
        self.assertEqual(["drain", "r", "--parallel", "1", "--foreground"], cmd[-5:])
        self.assertEqual(1, cmd.count("--foreground"))
        self.assertFalse(locked)  # the new process can take the run lock
        self.assertEqual(1, len(rows))
        self.assertIn("from head0 to head1", rows[0]["reason"])
        with self.subTest("an unmoved head"):
            _, spawned, rows = self.command(FakeIo([issue(1)]), ["r", "--foreground"])
            self.assertEqual(([], 1), (spawned, len(rows)))  # the one row is the restart above

    def test_a_moved_head_starts_the_new_drain_at_once_while_the_stories_being_built_finish(self):
        io = Held([issue(1), issue(2), issue(3)], cap=2)
        claimed, seen = [], []
        io.claim = lambda n, size="": claimed.append(n)
        io.code_head = lambda: f"head{int(len(claimed) >= 2)}"  # the head moves while both builders still run

        def spawn(cmd, **kw):  # what the new drain finds when it starts
            seen.append((len(io.closed), saved_state.read(run_lock.path("o/r"))))
            io.gate.set()  # the builders finish only once the new drain has started

        with mock.patch.object(cmd_drain, "RECHECK", 0.02):
            quiet(cmd_drain.command_drain, ["r", "--foreground"],
                  lambda repo, slug, parallel=None: io, spawn=spawn)
        self.assertEqual(([1, 2], [1, 2]), (sorted(io.started), sorted(io.closed)))
        self.assertEqual(1, len(seen))  # one new drain, and no second start once these finish
        closed, rec = seen[0]
        self.assertEqual((0, True), (closed, rec.get("handing")))  # before either story landed
        stages = [r["stage"] for r in self.rows() if r["stage"] != "queued"][-3:]
        self.assertEqual(["handing-off", "restarting", "run-end"], stages)
        self.assertFalse(run_lock.path("o/r").exists())  # the old run left the lock to the new one

    def test_a_restarted_drain_leaves_a_stopped_story_until_its_text_changes_and_a_new_run_takes_it(self):  # #1783
        envs = []

        def run(*stories):
            io = FakeIo(stories, cap=1, builds={1: [{"done": False, "fatal": True, "reason": "x"}]})
            io.moves_on_land = True
            build = io.build

            def base_fails_on_2(i, wt, note):
                if i["number"] == 2:
                    raise drain_io.BaseFails("FAIL: x")
                return build(i, wt, note)

            io.build = base_fails_on_2
            quiet(cmd_drain.command_drain, ["r", "--foreground"], lambda repo, slug, parallel=None: io, spawn=lambda cmd, **kw: envs.append(kw["env"]))
            return io

        run(issue(1), issue(2), issue(3))  # 1 stops, 2 is held for the base, and 3 lands, which moves the head
        handed = {cmd_drain.STOPPED_ENV: envs[0][cmd_drain.STOPPED_ENV]}
        with mock.patch.dict(os.environ, handed):
            io = run(issue(1), issue(2), issue(4))
            self.assertNotIn(cmd_drain.STOPPED_ENV, os.environ)  # no builder inherits it
        self.assertEqual([4], io.started)
        self.assertEqual(json.loads(handed[cmd_drain.STOPPED_ENV]), json.loads(envs[1][cmd_drain.STOPPED_ENV]))  # a second restart gets them too
        log = [json.loads(l) for l in (self.home / "run-log.jsonl").read_text().splitlines()]
        self.assertEqual((2, 1), (log[-1]["stopped"], cmd_status.run_total(cmd_status.run_rows(log, "r"))["stopped"]))
        for name, env, story in (("edited", handed, issue(1, "A new scenario.")), ("new run", {}, issue(1))):
            with self.subTest(name), mock.patch.dict(os.environ, env):
                self.assertEqual([1], run(story).started)

    def test_a_gone_command_in_a_landing_starts_no_fix_round_and_notifies_once(self):
        io = FakeIo([issue(1, SHARED), issue(2), issue(3, SHARED)], cap=2)
        io.land = mock.Mock(side_effect=drain_io.CommandGone(GONE_LINE))
        st = state()
        quiet(cmd_drain.drain, io, st, sleep=lambda s: None)
        quiet(cmd_drain.drain, io, st, sleep=lambda s: None)  # the pass a queued story earns neither builds nor notifies again
        self.assertEqual(([1, 2], [1, 2], [], [1, 2]), (sorted(io.started), sorted(list(st["stops"])), drain_story.blamed(st), sorted(io.kept)))
        self.assertEqual([1, 2], sorted(io.released))
        self.notify.assert_called_once()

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

    def test_a_restart_reads_no_bugs_and_removes_nothing_and_the_drain_that_ends_does(self):
        first = FakeIo([issue(1)])
        first.moves_on_land = True
        self.command(first)
        self.assertEqual((1, 0), (len(self.spawned), getattr(first, "cleared", 0)))
        last = FakeIo([])
        self.command(last)
        self.assertEqual((1, 1), (len(self.spawned), last.cleared))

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

    def test_a_short_disk_clears_once_starts_no_builder_and_ends_naming_the_disk(self):
        for cap in (2, 0):  # with a full machine too, it ends at once
            with self.subTest(cap=cap):
                io = FakeIo([issue(1), issue(2)], cap=cap)
                io.disk = [4 * GB]
                code, out, row = self.command(io)
                self.assertEqual((0, [], [], 2, None), (code, io.started, self.naps, io.cleared, getattr(io, "base_checks", None)))  # at the pick and the end
                self.assertIn("No builder starts: the disk that holds the worktrees has 4.0 GB free, under 10.0 GB.", out)
                self.assertEqual("The run stopped: the disk is nearly full, with 4.0 GB free.", row["reason"])
                self.assertIn("The disk is nearly full: 4.0 GB free.", self.notify.call_args.args[0])

    def test_removals_that_make_room_let_the_builders_start(self):
        io = FakeIo([issue(1)])
        io.disk = [GB, 10 * GB]
        _, out, row = self.command(io)
        self.assertEqual(([1], 2, None), (io.started, io.cleared, row.get("reason")))
        self.assertNotIn("No builder starts", out)
        self.assertNotIn("disk", self.notify.call_args.args[0])

    def test_a_free_space_read_that_fails_counts_as_room(self):
        io = FakeIo([issue(1)])
        io.free_space = drain_io.Io(Path("/nonexistent"), "o/r").free_space
        with mock.patch.object(shutil, "disk_usage", side_effect=OSError("gone")):
            DrainCase.run_drain(self, io)
        self.assertEqual(([1], False), (io.started, hasattr(io, "cleared")))

class DetachedRun(DrainStubs):
    """A story another session claims is one the drain cannot start (#1570)."""

    def test_a_story_another_session_claims_is_not_one_the_drain_can_start(self):  # #1570
        io = FakeIo([issue(1)])
        io.claims = {1}
        quiet(cmd_drain.drain, io, cmd_drain.new_state(), sleep=lambda s: None)
        self.assertEqual("", cmd_status.next_ready(self.rows(), "o/r"))
        self.assertEqual([[]], [r["ready"] for r in self.rows() if r["stage"] == "queue"])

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

    def test_a_beat_says_once_what_held_each_story_after_30_minutes_with_no_landing(self):
        io = self.io()
        io.dry, io.ready, io.hold_since = float("-inf"), [1, 3], time.monotonic()
        at = {"slug": "o/r", "at": drain_io.failure_log.stamp()}
        refused = {"story": "story-4", "stage": "stopped", "reason": "Landing refused: unplanned-file"}
        for row in ({"check": "validation", "story": "story-2", "waited": 720},
                    {"story": "story-2-review", "round": 1}, refused):
            agent_loop.append_run_log({**row, **at})
        load = "a load hold, busiest outside process node 340%"
        busy = mock.patch.object(agent_loop, "processes", return_value=[("node", 340.0, False)])
        with mock.patch.object(drain_io.run_lock, "beat"), busy:
            _, out = quiet(io.beat, [2])
            self.assertEqual("No story has landed for 30 minutes while Ready stories wait: "
                             f"#1 {load}; #2 a review round, a validation wait; "
                             f"#3 {load}; #4 refused for unplanned-file.", out.strip())
            self.assertEqual("", quiet(io.beat, [2])[1])
            io.dry = float("-inf")
            agent_loop.append_run_log({"story": "story-5", "stage": "landed", **at})
            self.assertEqual("", quiet(io.beat, [2])[1])

class CloseByScript(Patched):
    pass

    def test_drain_start_closes_qa_stories_on_staging_and_names_the_rest(self):
        a, b, c, d = dict(issue(1), status="QA"), dict(issue(2), status="QA"), dict(issue(3), status="Backlog"), dict(issue(4), status="Ready")
        e = dict(issue(5), on_board=False)  # #3135: an issue never put on the board stays open
        io = FakeIo([a, b, c, d, e])
        io.on_main = {1, 4, 5}
        cmd_drain.close_waiting_in_qa(io, io.list_open(), lambda _: None)
        self.assertEqual([], io.closed)  # a repo with no engine branch
        io.staged = lambda: True
        io.blocker = "the installed checkout is edited (a.py)"  # #2094: a blocked checkout closes nothing and the next read closes once it is clear
        lines, counted = [], []
        cmd_drain.close_waiting_in_qa(io, io.list_open(), lines.append, counted)
        self.assertEqual(([], []), (io.closed, counted))
        io.blocker = ""
        lines.clear()
        cmd_drain.close_waiting_in_qa(io, io.list_open(), lines.append, counted)
        self.assertEqual(([1, 4], [1, 4]), (io.closed, counted))  # the Ready story counts as landed
        self.assertEqual(2, len(lines))
        self.assertIn("#2", lines[0])
        self.assertIn("#5", lines[1])

    def test_qa_close_leaves_a_reopened_or_owner_gated_story_open(self):
        reopened, gated = {**issue(1), "status": "QA", "state_reason": "reopened"}, issue(2, labels=("owner",), status="QA")
        io = FakeIo([reopened, gated])
        io.staged, io.on_main = lambda: True, {1, 2}
        cmd_drain.close_waiting_in_qa(io, io.list_open(), lambda _: None)
        self.assertEqual([], io.closed)

    def test_a_pass_reads_the_board_once_and_closes_qa_before_a_claim(self):  # #1345, #2468
        qa, new = dict(issue(1), status="QA"), issue(2)
        io = FakeIo([qa, new])
        io.staged = lambda: True
        io.on_main = {1}
        real, reads, order = io.list_open, [], []
        io.list_open = lambda: reads.append(1) or real()
        close, build, claim = io.close_by_script, io.build, io.claim
        io.close_by_script = lambda wt, n, *a, **k: order.append(f"close {n}") or close(wt, n, *a, **k)
        io.claim = lambda n, size="": order.append(f"claim {n}") or claim(n, size)
        io.build = lambda i, wt, note: order.append(f"build {i['number']}") or build(i, wt, note)
        with mock.patch.object(cmd_drain, "close_waiting_in_qa", wraps=cmd_drain.close_waiting_in_qa) as passes:
            cmd_drain.drain(io, state(), sleep=lambda s: None, say=lambda t: None)
        self.assertEqual(["close 1", "claim 2", "build 2"], order[:3])  # the QA story closes before the new story is claimed
        self.assertEqual(passes.call_count, len(reads))  # one board read a pass
class NotTheStorysFailure(DrainStubs):
    """#1481: the loop holds a story whose failure the base shares, and counts it as one that tries again."""

    def setUp(self):
        super().setUp()
        self.repo = temp_dir(self)
        scratch_repo(self.repo, branch="main")

    def test_the_story_is_held_with_the_reason_and_is_neither_restarted_nor_blocked(self):
        io = FakeIo([issue(1), issue(2)], cap=1)
        real = io.build
        def build(i, wt, note):
            if i["number"] == 1:
                io.started.append(1)
                raise drain_io.BaseFails(BROKEN)
            return real(i, wt, note)
        io.build = build
        st = state()
        quiet(cmd_drain.drain, io, st, sleep=lambda s: None)
        quiet(cmd_drain.drain, io, st, sleep=lambda s: None)  # a second pass of the same run does not take the held story again
        self.assertEqual(([1, 2], [2], [1], [1]), (io.started, io.closed, list(st["stops"]), io.kept))  # held for the base, and counted with the stops that blame no story
        self.assertEqual([1], [n for n, _ in io.comments])
        self.assertEqual([], told(self.notify))
        self.assertEqual([False, True], io.fresh_checks[:2])  # the held story has the base validated again before the next pick
        self.assertIn("base branch fails validation with the same failing line", io.comments[0][1])
        self.assertIn(BROKEN, io.comments[0][1])

    def test_a_landing_that_fails_like_the_base_holds_the_story_with_no_fix_round(self):
        io = FakeIo([issue(1)], cap=1)
        io.land = mock.Mock(side_effect=drain_io.BaseFails(BROKEN))
        st = state()
        quiet(cmd_drain.drain, io, st, sleep=lambda s: None)
        self.assertEqual(([1], [1], [1], [1]), (io.started, list(st["stops"]), io.kept, io.released))
        self.assertIn(BROKEN, io.comments[0][1])
        self.notify.assert_not_called()

    def test_the_runs_last_message_counts_a_story_the_base_held_as_one_that_tries_again(self):
        io = FakeIo([issue(1)], cap=1)
        io.land = mock.Mock(side_effect=drain_io.BaseFails(BROKEN))
        io.red = ["", BROKEN]  # the base passes at the pick and fails once the story is held
        with mock.patch.object(cmd_drain, "resolve_repo", return_value=self.repo), mock.patch.object(cmd_drain, "slug_of", return_value="o/r"), \
                mock.patch.object(cmd_drain.cmd_dispatch, "is_engine", return_value=False):
            quiet(cmd_drain.command_drain, ["r", "--foreground"], io_factory=lambda *a, **k: io, sleep=lambda s: None)
        self.assertEqual(mock.call("Done: 0 stories landed. 1 will try again. Run under a minute: 0 landed, 0 stopped, 0 left."), self.notify.call_args)
        self.assertEqual([BROKEN], io.asked_fix)  # with no other story to pick, the base is still checked and its fix story asked for (#1787)
