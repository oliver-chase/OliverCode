"""#992: one run per repo, whichever thread starts it. The lock, the joined queue, the takeover, the session line."""

import os
import threading
import time
from pathlib import Path
from unittest import mock

from _support import HomeCase, load_script, quiet, temp_dir

from lib import cmd_drain, run_lock  # noqa: E402
from _drain_case import FakeIo, issue  # noqa: E402

session = load_script("scripts/hooks/session_check.py")
NOW = 1_700_000_000.0


class LockCase(HomeCase):
    def setUp(self):
        super().setUp()
        self.alive = {111: True, 222: True}
        self.enterContext(mock.patch("lib.health_machine.memory_pressure", return_value=(1, "", 0)))  # #3247: the drain reads this computer's memory, as in DrainStubs
        self.enterContext(mock.patch("lib.health_machine.memory_report", return_value=([], [])))  # #3247: no restart warning holds the drain
        self.enterContext(mock.patch.object(run_lock.process_table, "listing", return_value=""))  # #3674: the made-up pids must not read this machine's processes

    def acquire(self, who, pid, now=NOW, want=None):
        return run_lock.acquire("o/r", who, now, want=want, pid=pid, alive=lambda p: self.alive.get(p, False))


class TestRunLock(LockCase):
    def test_a_long_build_beats_the_held_lock_each_interval(self):  # #2048
        self.acquire("drain r", 111)
        beaten, calls = threading.Event(), []

        def also():  # a claim refresh that fails once never ends the beats of a run waiting to validate
            calls.append(1)
            if len(calls) == 1:
                raise ValueError("unreadable")
            beaten.set()

        with run_lock.Heartbeat("o/r", 111, every=0.01, clock=lambda: NOW + 60, also=also):
            self.assertTrue(beaten.wait(5))
        self.assertEqual(NOW + 60, run_lock.active("o/r", NOW + 61, lambda p: True)["beat"])

    def test_a_run_whose_code_moved_hands_over_and_its_builders_count_until_it_exits(self):
        self.acquire("drain r", 111)
        run_lock.beat("o/r", 111, NOW + 5, [42, 43])
        run_lock.hand_off("o/r", 111, [41, 42, 43])  # 41 is built and waits to validate
        # the new run takes the lock at once
        self.assertEqual(({}, {}, ""), self.acquire("drain r", 222, NOW + 10))
        alive = lambda p: self.alive.get(p, False)  # noqa: E731
        self.assertEqual([42, 43], run_lock.finisher("o/r", alive)["building"])
        run_lock.beat("o/r", 111, NOW + 20, [43])  # the old run's builders count as they finish
        self.assertEqual([43], run_lock.finisher("o/r", alive)["building"])
        self.assertEqual(222, run_lock.active("o/r", NOW + 21, alive)["pid"])
        self.alive[111] = False  # a finisher that died counts nothing
        self.assertEqual({}, run_lock.finisher("o/r", alive))
        self.alive[111] = True
        run_lock.release("o/r", 222)  # the new run ends first, and a third one starts
        self.assertEqual(({}, {}, ""), self.acquire("drain r", 222, NOW + 30))
        io = FakeIo([issue(41), issue(44)])
        with mock.patch.object(run_lock, "pid_alive", alive):
            quiet(cmd_drain.drain, io, cmd_drain.new_state(), say=lambda text: None)
        self.assertEqual([44], io.started)
        run_lock.release("o/r", 111)  # the old run ends and its record goes
        self.assertEqual({}, run_lock.finisher("o/r", alive))
        self.assertEqual(222, run_lock.active("o/r", NOW + 31, alive)["pid"])
        run_lock.release("o/r", 222)
        self.assertFalse(run_lock.path("o/r").exists())  # nothing left but the version, so no record and no false takeover
        self.assertEqual(({}, {}, ""), self.acquire("drain r", 222, NOW + 40))

    def test_a_second_run_starts_no_builder_and_its_stories_join_the_queue(self):
        self.assertEqual(({}, {}, ""), self.acquire("drain r", 111))
        run_lock.beat("o/r", 111, NOW + 5, [42])
        held, taken, _ = self.acquire("dispatch 77", 222, NOW + 10, want=[77])
        self.assertEqual((111, [77], {}), (held["pid"], held["queue"], taken))
        self.assertEqual(({}, {}, ""), run_lock.acquire("o/other", "drain other", NOW, pid=222, alive=lambda p: True))  # another repo's lock is its own
        text = run_lock.describe(held, NOW + 10)
        for part in ("drain r", "process 111", "building #42"):
            self.assertIn(part, text)
        self.assertEqual([77], run_lock.release("o/r", 111))
        self.assertEqual([], run_lock.release("o/r", 111))
        self.assertEqual({}, run_lock.active("o/r", NOW + 10, lambda p: True))

    def test_a_dead_process_or_a_silent_run_does_not_block(self):
        self.acquire("drain r", 111)
        self.alive[111] = False
        held, taken, why = self.acquire("drain r", 222, NOW + 1)
        self.assertEqual(({}, 111, "its process 111 is gone"), (held, taken["pid"], why))
        self.alive[222] = True
        held, taken, why = self.acquire("drain r", 111, NOW + 1 + (run_lock.STALL_MINUTES + 1) * 60)
        self.assertEqual(({}, 222), (held, taken["pid"]))
        self.assertIn("has not reported for 31 minutes", why)
        real, rec = time.time(), {"pid": os.getpid(), "since": time.time() - 60, "beat": time.time()}  # read by the real check
        for etime, gone in (("00:10", True), ("1-00:00:00", False), ("", False)):  # began after the lock, before it, unreadable
            with mock.patch.object(run_lock.process_table, "listing", return_value=etime):
                self.assertEqual(gone, bool(run_lock.dead_reason(rec, real)))

    def test_a_record_with_no_pid_reads_as_dead_and_a_live_pid_refuses(self):  # #2053, real pid_alive
        run_lock._write(run_lock.path("o/r"), {"who": "corrupt", "beat": NOW})
        held, taken, _ = run_lock.acquire("o/r", "drain r", NOW, pid=222)
        self.assertEqual(({}, "corrupt"), (held, taken["who"]))
        run_lock._write(run_lock.path("o/r"), {"pid": os.getpid(), "who": "live", "beat": NOW})
        held, taken, _ = run_lock.acquire("o/r", "drain r", NOW, pid=222)
        self.assertEqual((os.getpid(), {}), (held["pid"], taken))

    def test_a_beat_keeps_the_lock_live_and_a_displaced_holder_cannot_rewrite_it(self):
        self.acquire("drain r", 111)
        run_lock.beat("o/r", 111, NOW + 25 * 60)
        run_lock.wait("o/r", 111, True)
        run_lock.beat("o/r", 111, NOW + 25 * 60, [])
        self.assertTrue(run_lock.active("o/r", NOW + 25 * 60, lambda p: True).get("waiting"))  # #3549: an empty build keeps the mark
        run_lock.beat("o/r", 111, NOW + 25 * 60, [7])
        self.assertNotIn("waiting", run_lock.active("o/r", NOW + 25 * 60, lambda p: True))  # a story in building drops it
        self.assertEqual(111, self.acquire("dispatch 1", 222, NOW + 40 * 60, want=[1])[0]["pid"])
        self.alive[111] = False
        self.acquire("drain r", 222, NOW + 41 * 60)
        run_lock.beat("o/r", 111, NOW + 42 * 60, [9])
        self.assertEqual(222, run_lock.active("o/r", NOW + 42 * 60, lambda p: True)["pid"])

class TestBuildingElsewhere(LockCase):
    def test_it_counts_the_live_builders_of_other_repos_only(self):
        """#1055: the machine-wide limit counts what other runs are building, never this repo's own run or a dead one."""
        alive = lambda p: self.alive.get(p, False)
        run_lock.acquire("o/r", "drain r", NOW, pid=111, alive=alive)
        run_lock.beat("o/r", 111, NOW, [1, 2])
        run_lock.acquire("o/s", "drain s", NOW, pid=222, alive=alive)
        run_lock.beat("o/s", 222, NOW, [3, 4, 5])
        run_lock.acquire("o/t", "drain t", NOW, pid=333, alive=alive)
        run_lock.beat("o/t", 333, NOW, [6])
        self.assertEqual(3, run_lock.building_elsewhere("o/r", NOW, alive))
        self.assertEqual(5, run_lock.building_elsewhere("o/u", NOW, alive))


class TestTakeRun(LockCase):
    def take(self, io, who, pid=None):
        with mock.patch.object(run_lock.os, "getpid", return_value=pid), \
                mock.patch.object(run_lock, "pid_alive", lambda p: self.alive.get(p, False)), mock.patch.object(cmd_drain.time, "time", return_value=NOW):
            return quiet(cmd_drain.take_run, io, "o/r", who)

    def test_a_takeover_says_so_and_releases_the_dead_runs_claims(self):
        self.take(FakeIo([]), "drain r", pid=111)
        run_lock.beat("o/r", 111, NOW, [42])
        self.alive[111] = False
        io = FakeIo([issue(42, status="In Progress"), issue(43, status="In Progress"), issue(44)])
        io.claims = {43}  # a live builder holds #43, so its card stays
        io.set_card, io.send_cards = mock.Mock(), mock.Mock()
        started, out = self.take(io, "drain r", pid=222)
        self.assertEqual((True, [42], [mock.call(42, {"status": "Ready"})], 1), (started, io.released, io.set_card.call_args_list, io.send_cards.call_count))
        self.assertEqual(1, len(out.splitlines()))  # lock, claim and card in one line
        for part in ("Took over the run lock", "Released the claims no run holds: #42", "to Ready: #42."):
            self.assertIn(part, out)

    def test_a_drain_that_finds_a_live_run_builds_nothing(self):
        factory = lambda repo, slug, parallel=None: FakeIo([])
        run_lock.acquire("o/r", "drain r", time.time(), pid=os.getpid())
        with mock.patch.object(cmd_drain, "resolve_repo", return_value=Path("/x")), mock.patch.object(cmd_drain, "backlog_config", return_value={"repoOwner": "o", "repoName": "r"}), \
                mock.patch.object(cmd_drain, "drain", side_effect=AssertionError("a second run started")), mock.patch.object(run_lock.os, "getpid", return_value=os.getpid() + 1):
            code, out = quiet(cmd_drain.command_drain, ["r", "--foreground"], factory)
        self.assertEqual(0, code)
        self.assertIn("No second run starts", out)
        self.assertIn("every open story joins its queue in priority order", out)


class TestNotices(LockCase):
    def test_a_session_in_a_repo_with_an_active_run_is_told_the_story_in_flight(self):
        repo = temp_dir(self)
        self.acquire("drain r", 111)
        run_lock.beat("o/r", 111, time.time(), [42])
        with mock.patch.object(session.repo_gates, "repo_root", return_value=repo), mock.patch("lib.repo_state.origin", return_value="o/r"), \
                mock.patch.object(run_lock, "pid_alive", return_value=True):
            lines = session.run_notes(repo)
        self.assertEqual(1, len(lines))
        self.assertIn("building #42", lines[0])
        self.assertIn("filed as a story and joins the queue", lines[0])

    def test_no_line_without_a_run_and_none_in_a_headless_builder(self):
        repo = temp_dir(self)
        with mock.patch.object(session.repo_gates, "repo_root", return_value=repo), mock.patch("lib.repo_state.origin", return_value="o/r"):
            self.assertEqual([], session.run_notes(repo))
        self.acquire("drain r", 111)
        with mock.patch.dict(os.environ, {"OLIVERCODE_HEADLESS": "1"}):
            self.assertEqual([], session.run_notes(repo))
