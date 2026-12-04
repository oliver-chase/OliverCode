"""#992: one run per repo, whichever thread starts it. The lock, the joined queue, the takeover, the session line and the status line.
#1651: a heads down run over several repos, with fake drains and a fake clock."""

import json
import os
import shutil
import sys
import threading
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))  # so `-m unittest tests.test_run_lock` finds _support
from _support import REPO_ROOT, load_script, quiet, temp_dir

sys.path.insert(0, str(REPO_ROOT / "scripts"))
from lib import agent_loop, cmd_drain, cmd_headsdown, cmd_status, run_lock  # noqa: E402

session = load_script("scripts/hooks/session_check.py")
NOW = 1_700_000_000.0


class FakeIo:
    def __init__(self, slug="o/r"):
        self.slug, self.released = slug, []

    def release(self, n): self.released.append(n)
    def write_refusal(self): return ""


class LockCase(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(temp_dir(self))})
        patcher.start()
        os.environ.pop("OLIVERCODE_HEADLESS", None)  # restored with the patch when the test ends
        self.addCleanup(patcher.stop)
        self.alive = {111: True, 222: True}

    def acquire(self, who, pid, now=NOW, want=None):
        return run_lock.acquire("o/r", who, now, page="/h/status.md", want=want, pid=pid, alive=lambda p: self.alive.get(p, False))


class TestRunLock(LockCase):
    def test_a_long_build_beats_the_held_lock_each_interval(self):  # #2048
        self.acquire("drain r", 111)
        beaten = threading.Event()
        with run_lock.Heartbeat("o/r", 111, every=0.01, clock=lambda: NOW + 60, also=beaten.set):
            self.assertTrue(beaten.wait(5))
        self.assertEqual(NOW + 60, run_lock.active("o/r", NOW + 61, lambda p: True)["beat"])

    def test_a_second_run_starts_no_builder_and_its_stories_join_the_queue(self):
        self.assertEqual(({}, {}, ""), self.acquire("drain r", 111))
        run_lock.beat("o/r", 111, NOW + 5, [42])
        held, taken, _ = self.acquire("dispatch 77", 222, NOW + 10, want=[77])
        self.assertEqual((111, [77], {}), (held["pid"], held["queue"], taken))
        text = run_lock.describe(held, NOW + 10)
        for part in ("drain r", "process 111", "building #42", "/h/status.md"):
            self.assertIn(part, text)
        self.assertEqual([77], run_lock.release("o/r", 111))
        self.assertEqual([], run_lock.release("o/r", 111))
        self.acquire("drain r", 111)
        self.acquire("dispatch 5", 222, NOW + 1, want=[5])
        self.assertEqual([5], run_lock.release("o/r", 111))
        self.assertEqual([], run_lock.release("o/r", 111))
        self.assertEqual({}, run_lock.active("o/r", NOW + 2, lambda p: True))

    def test_a_dead_process_or_a_silent_run_does_not_block(self):
        self.acquire("drain r", 111)
        self.alive[111] = False
        held, taken, why = self.acquire("drain r", 222, NOW + 1)
        self.assertEqual(({}, 111, "its process 111 is gone"), (held, taken["pid"], why))
        self.alive[222] = True
        held, taken, why = self.acquire("drain r", 111, NOW + 1 + (run_lock.STALL_MINUTES + 1) * 60)
        self.assertEqual(({}, 222), (held, taken["pid"]))
        self.assertIn("has not reported for 31 minutes", why)

    def test_a_record_with_no_pid_reads_as_dead_and_a_live_pid_refuses(self):  # #2053, real pid_alive
        run_lock._write(run_lock.path("o/r"), {"who": "corrupt", "beat": NOW})
        held, taken, _ = run_lock.acquire("o/r", "drain r", NOW, page="/h/status.md", pid=222)
        self.assertEqual(({}, "corrupt"), (held, taken["who"]))
        run_lock._write(run_lock.path("o/r"), {"pid": os.getpid(), "who": "live", "beat": NOW})
        held, taken, _ = run_lock.acquire("o/r", "drain r", NOW, page="/h/status.md", pid=222)
        self.assertEqual((os.getpid(), {}), (held["pid"], taken))

    def test_a_beat_keeps_the_lock_live_and_a_displaced_holder_cannot_rewrite_it(self):
        self.acquire("drain r", 111)
        run_lock.beat("o/r", 111, NOW + 25 * 60)
        self.assertEqual(111, self.acquire("dispatch 1", 222, NOW + 40 * 60, want=[1])[0]["pid"])
        self.alive[111] = False
        self.acquire("drain r", 222, NOW + 41 * 60)
        run_lock.beat("o/r", 111, NOW + 42 * 60, [9])
        self.assertEqual(222, run_lock.active("o/r", NOW + 42 * 60, lambda p: True)["pid"])

    def test_different_repos_hold_separate_locks(self):
        self.acquire("drain r", 111)
        self.assertEqual(({}, {}, ""), run_lock.acquire("o/other", "drain other", NOW, pid=222, alive=lambda p: True))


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
        self.assertEqual(2, run_lock.building_elsewhere("o/s", NOW, alive))
        self.assertEqual(5, run_lock.building_elsewhere("o/u", NOW, alive))


class TestTakeRun(LockCase):
    def take(self, io, who, want=None, pid=None):
        with mock.patch.object(run_lock.os, "getpid", return_value=pid), mock.patch.object(cmd_drain, "status_page", return_value="/h/status.md"), \
                mock.patch.object(run_lock, "pid_alive", lambda p: self.alive.get(p, False)), mock.patch.object(cmd_drain.time, "time", return_value=NOW):
            return quiet(cmd_drain.take_run, io, "o/r", who, want)

    def test_the_second_start_names_the_holder_and_the_page(self):
        self.assertEqual(True, self.take(FakeIo(), "drain r", pid=111)[0])
        started, out = self.take(FakeIo(), "dispatch 77", [77], pid=222)
        self.assertEqual(False, started)
        for part in ("No second run starts", "drain r", "process 111", "/h/status.md", "Story #77 joins its queue"):
            self.assertIn(part, out)

    def test_a_takeover_says_so_and_releases_the_dead_runs_claims(self):
        self.take(FakeIo(), "drain r", pid=111)
        run_lock.beat("o/r", 111, NOW, [42])
        self.alive[111] = False
        io = FakeIo()
        started, out = self.take(io, "drain r", pid=222)
        self.assertEqual((True, [42]), (started, io.released))
        self.assertIn("Took over the run lock", out)
        self.assertIn("resumes from the board", out)

    def test_a_drain_that_finds_a_live_run_builds_nothing(self):
        factory = lambda repo, slug, parallel=None: FakeIo(slug)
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

    def test_status_names_the_run(self):
        run_lock.acquire("o/r", "drain r", 0.0, pid=os.getpid())
        lines = []
        with mock.patch.object(run_lock, "dead_reason", return_value=""), mock.patch.object(cmd_status, "live_lines", return_value=[]):
            cmd_status.run("o/r", count=lambda s, st: 1, fetch=lambda s, since: [], out=lines.append)
        self.assertTrue(any(l.startswith("Run: drain r") for l in lines))


class FakeProcess:
    def __init__(self, pid=None):
        self.pid, self.code = pid or os.getpid(), None

    def poll(self):
        return self.code


def run_end(name, landed=0, stopped=0, carried=0, **extra):
    agent_loop.log_stage(f"run-{name}", name, "run-end", slug=f"o/{name}", landed=landed, stopped=stopped, carried=carried, **extra)


def cost_row(cost, slug="o/a", at=None, story="story-1"):
    stamp = datetime.fromtimestamp(at or time.time() + 1, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    agent_loop.append_run_log({"story": story, "round": 1, "cost_usd": cost, "at": stamp, **({"slug": slug} if slug else {})})


class FakeDrains(cmd_headsdown.Io):
    """Fake drains and a fake clock. A started drain ends at the next sleep with its repo's next (landed, stopped[, carried]) in `plan`, or (0, 0) when none is left.
    `ticks` are run one per sleep before that, and a drain a tick returns True for stays running."""

    def __init__(self, plan=None, ticks=(), stops=None):
        self.clock, self.plan, self.ticks = time.time(), plan or {}, list(ticks)
        self.drains, self.runs, self.live, self.back, self.successor, self.slept = [], [], {}, {}, False, 0
        self.holds, self.awake = [], True
        self.flags, self.reading = [], {}  # each drain's flags after the repo, and what a fresh GitHub points reading says
        self.grooms = []  # (repo name, drains started so far) for each groom the run asks for (#1667)
        self.stops, self.judging, self.relaunched = stops or {}, {}, []  # each drain's stopped stories, the ones its settle judges to be left, and each relaunch (#1952)

    def now(self):
        return self.clock

    def groom(self, record, repo, may_review):
        self.grooms.append((repo["name"], len(self.drains)))
        return False

    def keep_awake(self, pid):
        self.holds.append(pid)
        return self.awake

    def points(self):
        return self.reading

    def spawn(self, argv, **kwargs):
        process = FakeProcess()
        if "drain" in argv:
            name = Path(argv[argv.index("drain") + 1]).name
            self.drains.append((name, kwargs))
            self.flags.append(argv[argv.index("drain") + 2:])
            self.live[name] = process
            numbers = self.stops.get(name, []).pop(0) if self.stops.get(name) else []
            stamp = datetime.fromtimestamp(self.clock, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            for n in numbers:
                agent_loop.append_run_log({"story": f"story-{n}", "repo": name, "stage": "stopped", "reason": "stopped", "at": stamp})
            self.judging[name] = numbers
        else:
            self.runs.append((argv, kwargs))
        return process

    def runner_alive(self):
        return self.successor

    def settle(self, record, repo, may_review):
        for n in self.judging.pop(repo["name"], []):  # the reviewer judges each story this drain stopped to be left
            repo.setdefault("judgements", {})[str(n)] = {"outcome": "leave", "posted": True}
        return self.back.pop(repo["name"], [])

    def relaunch(self, repo, numbers):
        self.relaunched.append((repo["name"], list(numbers)))

    def open_stories(self, repo):
        return [], ""

    def sleep(self, seconds):
        self.clock += seconds
        self.slept += 1
        if self.slept > 100:
            raise AssertionError("the run never ended")
        if self.ticks and self.ticks.pop(0)(self):
            return
        for name, process in list(self.live.items()):
            planned = self.plan.get(name) or [(0, 0)]
            run_end(name, *planned.pop(0), clock=self.clock)  # `clock` keeps two rows of one second apart
            process.code = 0
            del self.live[name]

    def started(self):
        return [name for name, _ in self.drains]


class HeadsDownCase(LockCase):
    def setUp(self):
        super().setUp()
        root = temp_dir(self, resolve=True)
        self.repos = []
        for name in ("a", "b"):
            (root / name / "docs").mkdir(parents=True)
            (root / name / "docs" / "backlog-config.json").write_text(json.dumps({"repoOwner": "o", "repoName": name}))
            self.repos.append(str(root / name))

    def start(self, io, repos=None, **kwargs):
        return quiet(cmd_headsdown.start, repos or self.repos, io=io, **kwargs)

    def run_it(self, io, **kwargs):
        self.assertEqual(0, self.start(io, **kwargs)[0])
        quiet(cmd_headsdown.run, io)
        return cmd_headsdown.read()

    def end_time(self):
        return datetime.fromisoformat(cmd_headsdown.end_path().read_text()).timestamp()


class TestHeadsDown(HeadsDownCase):
    def test_a_start_writes_the_record_and_starts_each_drain_detached_in_the_order_named(self):
        io = FakeDrains()
        self.start(io, repos=self.repos[::-1], hours=2, goal="clear the P1s")
        record = cmd_headsdown.read()
        self.assertEqual(("clear the P1s", 100.0, io.clock, None), (record["goal"], record["cap"], record["start"], record["ended"]))
        self.assertTrue(io.runs[0][1]["start_new_session"])
        self.assertEqual(["-m", "lib.cmd_headsdown"], io.runs[0][0][-2:])
        quiet(cmd_headsdown.run, io)
        self.assertEqual(["b", "a", "b", "a"], io.started())
        for _, kwargs in io.drains:
            self.assertTrue(kwargs["start_new_session"])
            self.assertEqual(str(cmd_headsdown.end_path()), kwargs["env"][cmd_drain.END_ENV])
        self.assertAlmostEqual(record["start"] + 7200, self.end_time(), places=3)

    def test_a_run_with_no_hours_gives_its_drains_an_end_time_that_never_passes(self):
        io = FakeDrains()
        self.start(io)
        state = {"end_file": str(cmd_headsdown.end_path())}
        self.assertFalse(cmd_drain.past_end(io, state, say=self.fail))

    def test_a_drain_starts_again_after_a_landing_until_two_drains_in_a_row_land_nothing(self):  # #1952
        # the empty drain after the first landing is not the end: its stopped stories go back to Ready once, and the landing before it restarts the count (#1783, #1952)
        io = FakeDrains({"a": [(0, 0), (1, 1), (0, 3, 1), (0, 0)]}, stops={"a": [[], [], [9, 8], [7]]})
        record = self.run_it(io)
        self.assertEqual(["a", "b", "a", "b", "a", "a"], io.started())
        a, b = record["repos"]
        self.assertEqual((1, 3, 4, cmd_headsdown.NO_PROGRESS), (a["landed"], a["stopped"], a["starts"], a["why"]))
        self.assertEqual((2, cmd_headsdown.NO_PROGRESS), (b["starts"], b["why"]))
        self.assertEqual([("a", [9, 8])], io.relaunched)  # the second empty drain ends the repo without returning its stopped story
        self.assertEqual([9, 8], a["relaunched"])

    def test_a_drain_starts_again_after_the_run_returned_a_story_to_ready(self):
        io = FakeDrains()
        io.back = {"a": [7]}
        self.run_it(io)
        self.assertEqual(["a", "b", "a", "b"], io.started())

    def test_the_run_judges_between_drains_and_allows_no_reviewer_at_a_limit_or_the_cap(self):  # #1655
        asked = []

        class Judging(FakeDrains):
            def settle(self, record, repo, may_review):
                asked.append((repo["name"], may_review()))
                return []

        def limited(io):
            run_end("a", stopped=1, usage_limit=True)
            io.live.pop("a").code = 0
            return True

        def spend(io):
            cost_row(5.0)
            return False

        self.run_it(Judging(ticks=[limited, lambda io: True]), repos=self.repos[:1], hours=0.1)
        self.assertEqual([("a", False)], asked)
        del asked[:]
        self.run_it(Judging({"a": [(0, 1)]}), repos=self.repos[:1])
        self.assertEqual([("a", True), ("a", True)], asked)  # its second, empty drain is judged too
        del asked[:]
        self.run_it(Judging({"a": [(0, 1)]}, ticks=[spend]), repos=self.repos[:1], cap=1.0)
        self.assertEqual([("a", False)], asked)

    def test_a_drain_that_restarted_on_new_code_is_followed_with_none_started_beside_it(self):
        def restart(io):
            agent_loop.log_stage("run-a", "a", "restarting")
            run_end("a", landed=1)
            io.live.pop("a").code, io.successor = 0, True
            return True

        def still_building(io):
            self.assertEqual(["a"], io.started())
            run_lock.acquire("o/a", "drain a", io.clock, pid=os.getpid())
            io.successor = False
            agent_loop.log_stage("story-3", "a", "claimed")
            return True

        def ends(io):
            self.assertEqual(["a"], io.started())
            run_lock.release("o/a", os.getpid())
            run_end("a", landed=2)
            return True

        io = FakeDrains(ticks=[restart, still_building, ends])
        record = self.run_it(io, repos=self.repos[:1])
        self.assertEqual(["a", "a", "a"], io.started())  # once more after the chain, since it landed, and once more when that drain lands nothing
        self.assertEqual(3, record["repos"][0]["landed"])

    def test_the_run_ends_when_every_repo_is_done_and_the_record_says_so(self):
        io = FakeDrains()
        record = self.run_it(io, hours=1)
        self.assertEqual(cmd_headsdown.ALL_DONE, record["why"])
        self.assertEqual(["o/a", "o/b"], [r["slug"] for r in record["repos"]])
        self.assertTrue(record["start"] < record["ended"] < record["until"])

    def test_the_run_ends_at_its_time_after_the_work_in_progress_with_no_restart(self):
        def late(io):
            io.clock += 3600
            return True

        io = FakeDrains({"a": [(1, 1)], "b": [(1, 1)]}, ticks=[late])
        record = self.run_it(io, hours=1)
        self.assertEqual(["a", "b"], io.started())
        self.assertEqual((cmd_headsdown.TIME_REACHED, 1), (record["why"], record["repos"][0]["landed"]))
        self.assertGreater(record["ended"], record["until"])

    def test_a_stop_starts_no_new_story_and_ends_the_run_after_the_work_in_progress(self):
        def tell(io):
            self.assertEqual(0, quiet(cmd_headsdown.stop, io)[0])
            io.clock += 1
            self.assertTrue(cmd_drain.past_end(io, {"end_file": str(cmd_headsdown.end_path())}))  # the drain's own check
            return True

        def working(io):
            self.assertIsNone(cmd_headsdown.read()["ended"])
            return True

        io = FakeDrains({"a": [(1, 1)]}, ticks=[tell, working])
        record = self.run_it(io, hours=5)
        self.assertEqual(["a", "b"], io.started())
        self.assertEqual((cmd_headsdown.STOPPED, 1), (record["why"], record["repos"][0]["landed"]))
        self.assertEqual(1, quiet(cmd_headsdown.stop, io)[0])  # nothing is left to stop

    def test_a_second_start_is_refused_and_names_the_running_one(self):
        io = FakeDrains()
        self.start(io)
        code, out = self.start(io, repos=self.repos[:1])
        self.assertEqual((1, 1), (code, len(io.runs)))
        for part in ("already in progress", f"process {os.getpid()}", "o/a, o/b"):
            self.assertIn(part, out)

    def test_a_start_after_a_run_whose_process_is_gone_is_taken(self):
        io = FakeDrains()
        self.start(io)
        for key in ("goal:1", "other:1"):
            cmd_headsdown.cmd_owner.add("headsdown", f"line {key}", extra={"key": key})
        still_open = lambda: [i["key"] for i in cmd_headsdown.cmd_owner.open_items()]
        self.assertEqual(1, self.start(io)[0])
        self.assertEqual(["goal:1", "other:1"], still_open())  # a refused start closes nothing
        with mock.patch.object(run_lock, "pid_alive", return_value=False):
            self.assertEqual(0, self.start(io)[0])
        self.assertEqual(["other:1"], still_open())
        self.assertEqual("a newer heads down run started", cmd_headsdown.cmd_owner.items()[0]["reason"])

    def test_a_start_with_an_unknown_repo_or_a_cap_of_nothing_writes_no_record(self):
        for kwargs in ({"repos": ["no-such-repo"]}, {"cap": 0}, {"hours": 0}):
            self.assertEqual(1, self.start(FakeDrains(), **kwargs)[0])
        self.assertEqual({}, cmd_headsdown.read())


class TestHeadsDownReport(HeadsDownCase):
    def test_the_end_writes_one_report_prints_its_path_and_the_next_chat_shows_it_once(self):
        io = FakeDrains()
        self.start(io)
        code, out = quiet(cmd_headsdown.run, io)
        path = cmd_status.report_path()
        self.assertEqual(0, code)
        self.assertEqual(cmd_headsdown.folder() / "report.md", path)
        self.assertIn(f"Report written to {path}", out)
        text = path.read_text()
        self.assertIn("### o/a", text)
        self.assertIn("### o/b", text)
        with mock.patch.dict(os.environ, {"OLIVERCODE_HEADLESS": "1"}):
            self.assertEqual(("", []), session.run_report())
        shown, told = session.run_report()
        self.assertEqual(text, shown)
        self.assertIn(str(path), told[0])
        self.assertEqual(text, session.payload(told, [], shown)["systemMessage"])
        self.assertNotIn(text, session.payload(told, [], shown)["hookSpecificOutput"]["additionalContext"])
        self.assertEqual(("", []), session.run_report())

    def test_a_board_that_raises_still_ends_in_a_report(self):
        io = FakeDrains()
        io.open_stories = mock.Mock(side_effect=OSError("no network"))
        self.run_it(io, repos=self.repos[:1])
        self.assertIn("not read from the board: OSError: no network.", cmd_status.report_path().read_text())


class FakeCaffeinate:
    """A `caffeinate` on PATH that writes its arguments to a file and exits, so the hold is seen without a Mac."""

    def __init__(self, case):
        self.dir = temp_dir(case)
        self.seen = self.dir / "argv.txt"
        command = self.dir / "caffeinate"
        command.write_text(f'#!/bin/sh\necho "$@" > "{self.seen}"\n')
        command.chmod(0o755)

    def path(self):
        return os.pathsep.join([str(self.dir), os.path.dirname(shutil.which("git"))])  # git names the repos; the fake comes first

    def args(self):
        for _ in range(100):  # the fake runs as its own process, so wait for it to write
            if self.seen.exists() and self.seen.read_text().strip():
                return self.seen.read_text().split()
            time.sleep(0.05)
        raise AssertionError("caffeinate was never run")


class RealHold(FakeDrains):
    """Fake drains, but the real hold: `Io.keep_awake` runs the fake caffeinate."""
    keep_awake = cmd_headsdown.Io.keep_awake


class TestKeepAwake(HeadsDownCase):
    def mac(self):
        return mock.patch.object(cmd_headsdown.sys, "platform", "darwin")

    def test_a_start_holds_the_computer_awake_on_the_run_process_and_says_so(self):
        caffeinate, io = FakeCaffeinate(self), RealHold()
        with mock.patch.dict(os.environ, {"PATH": caffeinate.path()}), self.mac():
            code, out = quiet(cmd_headsdown.start, self.repos, io=io, hours=1)
        record = cmd_headsdown.read()
        self.assertEqual(0, code)
        self.assertTrue(record["awake"])
        self.assertEqual(["-i", "-s", "-w", str(record["pid"])], caffeinate.args())
        self.assertEqual((1, []), (len(io.runs), io.drains))  # only the run's own process; the hold is caffeinate, which no model call uses
        self.assertIn("Sleep is prevented while it runs.", out)

    def test_an_ended_run_gives_its_held_time_and_its_hold_is_tied_to_the_run_process(self):
        def still(io):  # the hold stays while the run waits, and is taken once
            self.assertEqual([os.getpid()], io.holds)
            self.assertTrue(cmd_headsdown.read()["awake"])
            return True

        io = FakeDrains({"a": [(1, 0)]}, ticks=[still, still])
        record = self.run_it(io, repos=self.repos[:1])
        self.assertEqual(round(record["ended"] - record["start"]), record["held_seconds"])
        self.assertEqual([record["pid"]], io.holds)

    def test_a_run_that_died_has_an_unknown_held_time(self):
        io = FakeDrains()
        self.start(io)
        with mock.patch.object(run_lock, "pid_alive", return_value=False):
            record = cmd_headsdown.read()
            self.assertEqual({}, cmd_headsdown.active(io.now()))
        self.assertEqual((None, None), (record["ended"], record["held_seconds"]))

    def test_no_caffeinate_runs_on_and_says_sleep_is_not_prevented(self):
        path = temp_dir(self)
        (path / "git").symlink_to(shutil.which("git"))  # git is needed to name the repos; caffeinate is not on this PATH
        with mock.patch.dict(os.environ, {"PATH": str(path)}), self.mac():
            io = RealHold()
            code, out = quiet(cmd_headsdown.start, self.repos, io=io, hours=1)
        self.assertEqual((0, False, 1), (code, cmd_headsdown.read()["awake"], len(io.runs)))
        self.assertIn("Sleep is not prevented", out)

    def test_a_computer_that_is_not_a_mac_runs_on_and_says_sleep_is_not_prevented(self):
        caffeinate, io = FakeCaffeinate(self), RealHold()
        with mock.patch.dict(os.environ, {"PATH": caffeinate.path()}), mock.patch.object(cmd_headsdown.sys, "platform", "linux"):
            code, out = quiet(cmd_headsdown.start, self.repos, io=io, hours=1)
        self.assertEqual((0, False), (code, cmd_headsdown.read()["awake"]))
        self.assertFalse(caffeinate.seen.exists())
        self.assertIn("Sleep is not prevented", out)


HOLD_END = "The run stopped: GitHub's rate-limit hold was still on after the reset it named, about 10:00."
LIMITED = {"usage_limit": True}


def finish(io, name, **row):
    """End the live drain of `name` with a run-end row of these fields."""
    run_end(name, clock=io.clock, **row)
    io.live.pop(name).code = 0


def ending(**drains):
    """A tick: each drain named ends with its row. A `reset` in a row counts seconds from the tick."""
    def tick(io):
        for name, row in drains.items():
            finish(io, name, **({**row, "reset": int(io.clock + row["reset"])} if "reset" in row else row))
        return True

    return tick


def passes(seconds):
    """A tick: the fake clock moves on, and the next look at the drains follows."""
    def tick(io):
        io.clock += seconds
        return True

    return tick


def sees(case, *started):
    """A tick: these drains, and no others, have started so far."""
    def tick(io):
        case.assertEqual(list(started), io.started())
        return True

    return tick


def low(seconds):
    """A tick: a fresh reading now shows GitHub's points under the reserve, with the reset `seconds` away."""
    def tick(io):
        io.reading = {"remaining": 10, "reset": int(io.clock + seconds)}
        return False

    return tick


def both(*ticks):
    """One tick that runs each in turn."""
    def tick(io):
        return any([each(io) for each in ticks])

    return tick


def recovered(io):
    io.reading = {"remaining": 5000, "reset": int(io.clock + 3600)}


def told(io):
    """A tick: the owner's stop arrives, as `headsdown stop` sends it."""
    quiet(cmd_headsdown.stop, io)
    return True


HOUR = cmd_headsdown.RETRY_SECONDS


class TestHeadsDownLimit(HeadsDownCase):  # #1681
    def test_no_drain_starts_until_the_latest_reset_and_then_each_held_back_repo_starts_again(self):
        def waiting(io):
            record = cmd_headsdown.read()
            self.assertEqual(["paused", "paused"], [r["state"] for r in record["repos"]])
            self.assertEqual(record["limit"]["reset"], record["waits"][1]["reset"])
            return True

        io = FakeDrains(ticks=[ending(a={**LIMITED, "reset": 600}, b={**LIMITED, "reset": 7200}), waiting, passes(3600), sees(self, "a", "b"), passes(3600)])
        record = self.run_it(io, hours=5)
        self.assertEqual(["a", "b", "a", "b", "a", "b"], io.started())
        self.assertEqual([[]] * 6, [flags[:-1] for flags in io.flags])  # only --foreground
        self.assertEqual([("o/a", cmd_headsdown.LIMIT), ("o/b", cmd_headsdown.LIMIT)], [(w["slug"], w["cause"]) for w in record["waits"]])
        self.assertEqual((None, cmd_headsdown.ALL_DONE), (record["limit"], record["why"]))
        self.assertIn("the usage limit resets", record["repos"][0]["waited"][0])

    def test_a_repo_that_landed_beside_a_later_repos_limit_waits_for_the_reset_too(self):
        io = FakeDrains(ticks=[ending(a={"landed": 1}, b={**LIMITED, "reset": 3600}), sees(self, "a", "b"), passes(3600)])
        self.run_it(io)
        self.assertEqual(["a", "b", "a", "b", "a", "b"], io.started())

    def test_with_no_usable_reset_one_builder_tries_each_hour_until_a_try_lands(self):
        def tries(io):
            self.assertEqual((["a", "b", "a"], ["--parallel", "1", "--foreground"]), (io.started(), io.flags[-1]))
            return True

        io = FakeDrains(ticks=[ending(a=LIMITED, b={**LIMITED, "reset": -600}),  # b names a reset earlier than its own start
                               passes(HOUR - 60), sees(self, "a", "b"), passes(60), tries, sees(self, "a", "b", "a"),
                               ending(a=LIMITED), passes(HOUR - 60), sees(self, "a", "b", "a"), passes(60), sees(self, "a", "b", "a", "a"),
                               ending(a={**LIMITED, "landed": 1})])
        record = self.run_it(io)
        self.assertEqual(["a", "b", "a", "a", "a", "b", "a", "b"], io.started())
        self.assertEqual([["--foreground"]] * 2, io.flags[-2:])
        self.assertEqual([None] * 4, [w["reset"] for w in record["waits"][:4]])

    def test_buildable_stories_are_the_open_ones_no_hold_or_blocker_keeps_back(self):  # #2027
        io = mock.Mock()
        io.open_stories.return_value = ([{"number": 4, "held": "", "blocked_by": []}, {"number": 5, "held": "owner-gated", "blocked_by": []},
                                         {"number": 6, "held": "", "blocked_by": [4]}], "")
        self.assertEqual([4], cmd_headsdown.buildable(io, {"slug": "o/r"}))
        io.open_stories.side_effect = OSError("no network")
        self.assertEqual([], cmd_headsdown.buildable(io, {"slug": "o/r"}))

    def test_a_try_that_ends_for_another_reason_starts_the_other_repos(self):
        io = FakeDrains(ticks=[ending(a=LIMITED, b=LIMITED), passes(HOUR), sees(self, "a", "b", "a"), ending(a={})])
        record = self.run_it(io)
        self.assertEqual(["a", "b", "a", "a", "b", "b"], io.started())
        self.assertEqual(cmd_headsdown.NO_PROGRESS, record["repos"][0]["why"])

    def test_the_other_repos_start_as_soon_as_a_try_lands_a_story(self):
        def lands(io):
            agent_loop.log_stage("story-3", "a", "landed", slug="o/a")
            return True

        def others(io):
            self.assertEqual((["a", "b", "a", "b"], ["a", "b"]), (io.started(), sorted(io.live)))
            return False

        io = FakeDrains(ticks=[ending(a=LIMITED, b=LIMITED), passes(HOUR), lands, others])
        self.run_it(io)

    def test_a_try_goes_to_the_first_held_back_repo_no_other_drain_holds(self):
        def held(io):
            run_lock.acquire("o/a", "drain a", io.clock + HOUR, pid=os.getpid())
            io.clock += HOUR
            return True

        def release(io):
            self.assertEqual(["a", "b", "b"], io.started())
            run_lock.release("o/a", os.getpid())
            finish(io, "b")
            return True

        io = FakeDrains(ticks=[ending(a=LIMITED, b=LIMITED), held, release])
        self.run_it(io)
        self.assertEqual(["a", "b", "b", "a", "b", "a"], io.started())

    def test_a_try_that_names_a_reset_is_waited_for_until_it(self):
        io = FakeDrains(ticks=[ending(a=LIMITED), passes(HOUR), ending(a={**LIMITED, "reset": 7200}), passes(7100), sees(self, "a", "a"), passes(100)])
        self.run_it(io, repos=self.repos[:1])
        self.assertEqual(["a", "a", "a", "a"], io.started())
        self.assertEqual(["--foreground"], io.flags[-1])

    def test_the_sixth_try_at_the_limit_ends_the_run_with_the_limit_in_its_record(self):
        io = FakeDrains(ticks=[ending(a=LIMITED, b=LIMITED), *[passes(HOUR), ending(a=LIMITED)] * 6])
        record = self.run_it(io)
        self.assertEqual(["a", "b", *["a"] * cmd_headsdown.MOST_TRIES], io.started())
        self.assertEqual((cmd_headsdown.LIMIT_SPENT, 6), (record["why"], record["limit"]["tries"]))
        self.assertEqual(8, len(record["waits"]))

    def test_no_try_is_waited_for_beyond_the_runs_time(self):
        io = FakeDrains(ticks=[ending(a=LIMITED)])
        record = self.run_it(io, repos=self.repos[:1], hours=0.5)
        self.assertEqual((["a"], cmd_headsdown.NO_TIME), (io.started(), record["why"]))
        self.assertLess(record["ended"], record["until"])

    def test_a_reset_after_the_runs_end_is_recorded_and_not_waited_for(self):
        io = FakeDrains(ticks=[ending(a={**LIMITED, "reset": 7200}, b={"landed": 1})])
        record = self.run_it(io, hours=1)
        self.assertEqual((["a", "b"], cmd_headsdown.LIMIT_LATE), (io.started(), record["why"]))
        self.assertGreater(record["waits"][0]["reset"], record["until"])
        self.assertLess(record["ended"], record["until"])

    def test_a_stop_or_the_cap_ends_the_wait_with_no_drain(self):
        def spend(io):
            cost_row(10)
            io.clock += HOUR  # the wait ends at the same look that reads the cost
            return True

        for tick, why in ((told, cmd_headsdown.STOPPED), (spend, cmd_headsdown.CAP_REACHED)):
            for limit in (LIMITED, {**LIMITED, "reset": HOUR}):
                (Path(os.environ["OLIVERCODE_HOME"]) / "run-log.jsonl").unlink(missing_ok=True)  # an earlier case's cost would count again
                io = FakeDrains(ticks=[ending(a=limit), tick])
                record = self.run_it(io, repos=self.repos[:1], cap=10)
                self.assertEqual((["a"], why, cmd_headsdown.ENDING), (io.started(), record["why"], record["repos"][0]["why"]))


class TestHeadsDownHold(HeadsDownCase):  # #1681
    def one(self, io, **kwargs):
        return self.run_it(io, repos=self.repos[:1], **kwargs)

    def test_points_under_the_reserve_start_the_drain_again_once_at_the_reset(self):
        io = FakeDrains(ticks=[both(low(1800), ending(a={})), passes(1700), sees(self, "a"), both(recovered, passes(100)), sees(self, "a", "a")])
        record = self.one(io, hours=2)
        self.assertEqual((["a", "a", "a"], cmd_headsdown.NO_PROGRESS), (io.started(), record["repos"][0]["why"]))
        self.assertEqual([cmd_headsdown.HOLD], [w["cause"] for w in record["waits"]])
        self.assertIn("GitHub is held until", record["repos"][0]["waited"][0])

    def test_a_recorded_hold_is_waited_for_and_other_repos_go_on(self):
        def hold(io):
            with mock.patch.dict(os.environ, {"OLIVERCODE_GH_PROBE": "0"}):
                cmd_headsdown.gh_budget.note_limit(seconds=1800)
            finish(io, "a")
            return True

        def lifted(io):
            self.assertEqual(["a", "b"], io.started())
            cmd_headsdown.gh_budget.clear()
            finish(io, "b", landed=1)
            io.clock += 1800
            return True

        io = FakeDrains(ticks=[hold, lifted])
        record = self.run_it(io)
        self.assertEqual(["a", "b"], sorted(io.started()[:2]))
        self.assertEqual((3, 3), tuple(r["starts"] for r in record["repos"]))

    def test_a_reason_that_names_a_hold_starts_no_wait_when_gh_budget_reports_none(self):
        record = self.one(FakeDrains(ticks=[ending(a={"reason": HOLD_END})]))
        self.assertEqual((2, [], cmd_headsdown.NO_PROGRESS), (record["repos"][0]["starts"], record["waits"], record["repos"][0]["why"]))

    def test_a_drain_that_lands_nothing_while_github_is_still_held_gets_no_further_drain(self):
        io = FakeDrains(ticks=[both(low(600), ending(a={})), passes(600), both(low(600), ending(a={}))])
        record = self.one(io)
        self.assertEqual((["a", "a"], cmd_headsdown.STILL_HELD, 2), (io.started(), record["repos"][0]["why"], len(record["waits"])))

    def test_a_drain_that_landed_after_a_reset_waits_for_the_next_one(self):
        io = FakeDrains(ticks=[both(low(600), ending(a={})), passes(600), both(low(600), ending(a={"landed": 1})), passes(500), sees(self, "a", "a"),
                               both(recovered, passes(100))])
        self.one(io)
        self.assertEqual(["a", "a", "a", "a"], io.started())

    def test_a_reset_after_the_runs_end_is_recorded_and_not_waited_for(self):
        io = FakeDrains(ticks=[both(low(7200), ending(a={"landed": 1}))])
        record = self.one(io, hours=1)
        self.assertEqual(["a"], io.started())
        self.assertIn("after the run's end", record["repos"][0]["why"])
        self.assertGreater(record["waits"][0]["reset"], record["until"])
        self.assertLess(record["ended"], record["until"])

    def test_a_stop_ends_the_wait_with_no_drain(self):
        io = FakeDrains(ticks=[both(low(600), ending(a={})), told])
        record = self.one(io)
        self.assertEqual((["a"], cmd_headsdown.STOPPED), (io.started(), record["why"]))


class TestHeadsDownHeld(HeadsDownCase):
    def one(self, io, **kwargs):
        return self.run_it(io, repos=self.repos[:1], **kwargs)["repos"][0]

    def test_a_repo_another_run_held_gets_its_drain_when_that_run_ends(self):
        def held(io):
            record = cmd_headsdown.read()["repos"][0]
            self.assertEqual((["b"], "held", [cmd_headsdown.HELD]), (io.started(), record["state"], record["waited"]))
            return True

        def release(io):
            run_lock.release("o/a", os.getpid())
            return True

        io = FakeDrains(ticks=[held, held, release])
        run_lock.acquire("o/a", "drain a", io.clock, pid=os.getpid())
        repo = self.run_it(io, hours=1)["repos"][0]
        self.assertEqual(["b", "a", "a", "b"], io.started())
        self.assertEqual((2, cmd_headsdown.NO_PROGRESS, [cmd_headsdown.HELD]), (repo["starts"], repo["why"], repo["waited"]))

    def test_a_repo_still_held_at_the_runs_time_gets_no_drain(self):
        io = FakeDrains(ticks=[passes(3600)])
        run_lock.acquire("o/a", "drain a", io.clock + 10_000, pid=os.getpid())
        record = self.run_it(io, repos=self.repos[:1], hours=1)
        self.assertEqual([], io.started())
        self.assertEqual((cmd_headsdown.TIME_REACHED, cmd_headsdown.HELD), (record["why"], record["repos"][0]["why"]))

    def test_a_drain_that_lost_the_lock_to_another_run_starts_again_when_that_run_ends(self):
        def lose(io):
            run_lock.acquire("o/a", "drain a", io.clock, pid=os.getpid())
            io.live.pop("a").code = 0  # it found the lock held, so it logged no run-end row
            return True

        def release(io):
            self.assertEqual(["a"], io.started())
            run_lock.release("o/a", os.getpid())
            return True

        repo = self.one(FakeDrains(ticks=[lose, release]))
        self.assertEqual((3, [cmd_headsdown.HELD]), (repo["starts"], repo["waited"]))


class TestHeadsDownCap(HeadsDownCase):
    def test_the_cap_ends_the_drains_now_and_starts_nothing_more(self):
        def spend(io):
            cost_row(60)
            cost_row(40, slug="", story="bug-intake-review")  # a reader that names no repo counts
            return True

        def capped(io):
            record = cmd_headsdown.read()
            self.assertEqual((True, cmd_headsdown.CAP_REACHED, None), (record["cap_reached"], record["why"], record["ended"]))
            self.assertLessEqual(self.end_time(), io.clock)
            cost_row(5)  # the work in progress finishes, and its cost is counted

        io = FakeDrains({"a": [(1, 1)], "b": [(1, 1)]}, ticks=[spend, capped])
        record = self.run_it(io, hours=5)
        self.assertEqual(["a", "b"], io.started())
        self.assertEqual((105.0, False, cmd_headsdown.CAP_REACHED), (record["spent"], record["partial"], record["why"]))

    def test_a_cost_written_as_a_drain_ends_stops_its_restart(self):
        def last_round(io):
            cost_row(12)

        io = FakeDrains({"a": [(1, 1)]}, ticks=[last_round])
        record = self.run_it(io, repos=self.repos[:1], cap=10)
        self.assertEqual((["a"], True), (io.started(), record["cap_reached"]))

    def test_the_total_counts_the_scope_since_the_start_and_outlives_the_log(self):
        record = {"start": time.time(), "spent": 0.0, "partial": False, "repos": [{"slug": "o/a"}]}
        counted = set()
        cost_row(1000, at=record["start"] - 60)
        cost_row(1000, slug="o/other")
        cost_row(3)
        cost_row(2, story="story-1-review")
        cmd_headsdown.read_spend(record, counted)
        cmd_headsdown.read_spend(record, counted)
        self.assertEqual((5.0, False), (record["spent"], record["partial"]))
        (Path(os.environ["OLIVERCODE_HOME"]) / "run-log.jsonl").unlink()
        cost_row(None, story="story-2")
        cmd_headsdown.read_spend(record, counted)
        self.assertEqual((5.0, True), (record["spent"], record["partial"]))

    def test_the_drains_and_the_spend_are_looked_at_within_a_minute(self):
        self.assertLessEqual(cmd_headsdown.CHECK_SECONDS, 60)


class TestHeadsDownGroom(HeadsDownCase):  # #1667: the backlog is groomed before the first drain and as each drain ends
    def test_each_repo_is_groomed_before_any_drain_starts_and_again_when_a_drain_ends(self):
        io = FakeDrains(plan={"a": [(1, 0)], "b": [(0, 0)]})
        self.run_it(io)
        before = [(name, started) for name, started in io.grooms if started == 0]
        self.assertEqual([("a", 0), ("b", 0)], before, "every repo is groomed before its first drain, and no drain has started")
        self.assertTrue(any(started > 0 for _, started in io.grooms[len(before):]), "a drain's end asks again, for the growth groom")

    def test_starting_a_run_alone_grooms_nothing(self):
        io = FakeDrains()
        self.assertEqual(0, self.start(io)[0])
        self.assertEqual([], io.grooms, "no run process is up, so no groom runs")


if __name__ == "__main__":
    unittest.main()
