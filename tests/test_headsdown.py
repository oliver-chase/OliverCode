"""#1651: a heads down run over several repos, with fake drains and a fake clock."""

import json
import os
import shutil
import sys
import time
from pathlib import Path
from unittest import mock

from _support import load_script, quiet, temp_dir

from lib import (agent_loop, cli, cmd_drain, cmd_headsdown, cmd_status,  # noqa: E402
                 drain_io, drain_story, failure_log, figures, owner_queue, report_days, run_lock, settle_stopped)
from lib import cmd_repo  # noqa: E402
from _headsdown_case import FakeDrains, HeadsDownCase, ask, cost_row, run_end  # noqa: E402

session = load_script("scripts/hooks/session_check.py")


class TestHeadsDown(HeadsDownCase):
    def test_a_start_writes_the_record_and_starts_each_drain_detached_in_the_order_named(self):
        io = FakeDrains()
        self.start(io, repos=self.repos[::-1], hours=2, goal="clear the P1s")
        record = cmd_headsdown.read()
        self.assertEqual(("clear the P1s", cli.SPEND_CAP, io.clock, None),  # a goal run named no cap, so it holds the default
                         (record["goal"], record["cap"], record["start"], record["ended"]))
        self.assertTrue(io.runs[0][1]["start_new_session"])
        self.assertEqual(["-m", "lib.cmd_headsdown"], io.runs[0][0][-2:])
        self.assertEqual([], io.grooms, "a start grooms nothing; the run does, before any drain")
        quiet(cmd_headsdown.run, io)
        self.assertEqual(["b", "a", "b", "a"], io.started())
        self.assertEqual([("b", 0), ("a", 1)], io.grooms, "every repo is groomed once, at its first drain, and before it")
        self.assertEqual([("b", 0), ("a", 1), ("b", 2), ("a", 3), ("b", 4), ("a", 4)], io.sent)  # a send before each of the four drains, and one before each repo's reread at its end
        # a promote before each repo's first drain, and again at each drain that builds nothing
        self.assertEqual([("b", 0), ("a", 1), ("b", 2), ("a", 2), ("b", 4), ("a", 4)], io.promoted)
        for _, kwargs in io.drains:
            self.assertTrue(kwargs["start_new_session"])
            self.assertEqual(str(cmd_headsdown.end_path()), kwargs["env"][cmd_drain.END_ENV])
        self.assertAlmostEqual(record["start"] + 7200, self.end_time(), places=3)
        # the next run: 11 repos, a builder limit of 2
        io, seen, looks = FakeDrains(), [], []
        io.cause = "memory pressure was high"
        io.stories = {"k": [{"number": 1, "blocked_by": [], "held": "", "body": "Priority: P0"}]}  # the P0 repo goes first, though named last

        def tune(calm):  # a limit of 2, then room grew to 3 at the second look with no drain asking
            looks.append(1)
            io.limit = min(len(looks) + 1, 3)

        def look(io):
            seen.append((io.started(), cmd_headsdown.read()["plan"]))
            return True
        io.tune, io.ticks = tune, [look, look, passes(cmd_status.DROUGHT)]  # then 30 minutes pass with nothing landed
        self.run_it(io, repos=self.add_repos("cdefghijk"))
        (first, plan), (second, _) = seen
        self.assertEqual((["k", "a"], 9, 2), (first, len(plan["queued"]), plan["limit"]))
        self.assertEqual(["k", "a", "b"], second)  # the limit rose; no drain had ended
        self.assertEqual(["k", "a", "b", "c", "d", "e"], io.started()[:6])  # ended drains' slots go to repos not yet drained
        self.assertEqual(11, len(set(io.started())))
        texts = [text for _, text in io.notices]
        self.assertEqual("Building o/a, o/k; 9 queued: o/b, o/c, o/d, o/e, o/f, o/g, o/h, o/i, o/j; 2 builders at once because memory pressure was high.", texts[0])
        self.assertTrue(texts[1].startswith("Building o/a, o/b, o/k; 8 queued") and io.notices[1][0] - io.notices[0][0] >= cmd_headsdown.PLAN_GAP, texts)  # a changed plan waits out ten minutes
        self.assertEqual(1, len([t for t in texts if t.startswith("No story has landed for 30 minutes while Ready stories wait. Cause: memory pressure was high. Busiest: Chrome")]))

    def test_a_run_with_no_hours_gives_its_drains_an_end_time_that_never_passes(self):
        io = FakeDrains()
        self.start(io)
        state = {"end_file": str(cmd_headsdown.end_path())}
        self.assertFalse(cmd_drain.past_end(io, state, say=self.fail))

    def test_a_drain_starts_again_after_a_landing_until_two_drains_in_a_row_land_nothing(self):  # #1952
        # the empty drain after the first landing counts toward the end: its stopped stories go back to Ready once, and the landing before it restarts the count (#1783, #1952)
        io = FakeDrains({"a": [(0, 0), (1, 1), (0, 3, 1), (0, 0)]}, stops={"a": [[], [], [9, 8], [7]]})
        record = self.run_it(io)
        self.assertEqual(["a", "b", "a", "b", "a", "a"], io.started())
        a, b = record["repos"]
        self.assertEqual((1, 3, 4, cmd_headsdown.NO_PROGRESS), (a["landed"], a["stopped"], a["starts"], a["why"]))
        self.assertEqual((2, cmd_headsdown.NO_PROGRESS), (b["starts"], b["why"]))
        # the landing drain of a, started at 3, promotes nothing
        self.assertEqual([("a", 0), ("b", 1), ("a", 2), ("b", 2),
                          ("b", 4), ("a", 5), ("a", 6)], io.promoted)
        self.assertEqual([("a", [9, 8])], io.relaunched)  # the second empty drain ends the repo without returning its stopped story
        self.assertEqual([9, 8], a["relaunched"])

    def test_a_left_story_whose_newest_stop_a_rebuild_repeats_stays_left_and_any_other_stop_goes_back_once(self):  # #3544
        # the same two empty drains: a "leave" after reader-held or idle stays in Backlog, while another stop or a "waits" verdict is put back on Ready once
        for stop, verdict, put_back in (("reader-held", "leave", []), ("idle", "leave", []),
                                        ("end-or-cap", "leave", [9]), ("reader-held", "waits", [9])):
            with self.subTest(stop=stop, verdict=verdict):
                io = FakeDrains({"a": [(0, 0), (1, 1), (0, 3, 1), (0, 0)]}, stops={"a": [[], [], [(9, stop, verdict)], []]})
                record = self.run_it(io)
                self.assertEqual([("a", put_back)] if put_back else [], io.relaunched)
                self.assertEqual(put_back, record["repos"][0].get("relaunched", []))

    def test_a_story_filed_in_a_done_repo_starts_its_drain_at_the_look_ten_minutes_after_the_last_and_a_stopped_one_starts_none(self):  # #3747
        # repo b is done after two empty drains at T; a's one drain works on. Each tick is one 15-second look.
        def filed(io):
            io.stories["b"] = [{"number": 8, "held": "", "blocked_by": []}]
            io.clock += 60
            return True

        def a_still_builds(io):  # b's third drain starts at T+630, while a's first drain is still live
            self.assertEqual(["a", "b", "b", "b"], io.started())
            self.assertIn("a", io.live)
            return True

        def left_to_backlog(io):  # the "leave" verdict takes story 8 off Ready, as the board does, so the repo's hold rule has nothing to try
            io.stories["b"] = []
            return ending(a={}, b={})(io)

        io = FakeDrains({"a": [(0, 0)]}, stops={"b": [[], [], [(8, "idle", "leave")]]},
                        ticks=[ending(b={}), ending(b={}), filed, *[working] * 34, sees(self, "a", "b", "b"), a_still_builds, left_to_backlog])
        record = self.run_it(io)
        self.assertEqual("leave", record["repos"][1]["judgements"]["8"]["outcome"])
        # after the leave, b's one more empty drain ends it, and the look that ends it reopens nothing for the story left
        self.assertEqual(["a", "b", "b", "b", "a", "b"], io.started())

    def test_a_done_repo_with_no_new_story_stays_done_for_ten_minutes_while_another_repo_builds(self):  # #3747
        io = FakeDrains({"a": [(0, 0)]}, ticks=[ending(b={}), ending(b={}), *[working] * 40, sees(self, "a", "b", "b"), ending(a={})])
        record = self.run_it(io)
        self.assertEqual(["a", "b", "b", "a"], io.started())  # a's second drain lands nothing and ends the run; b is never started again
        self.assertEqual(cmd_headsdown.NO_PROGRESS, record["repos"][1]["why"])

    def test_a_stop_goes_back_to_ready_once_when_idle_with_files_or_fixed_by_a_newer_commit_and_other_stops_stay(self):  # #3649, #3716
        io = FakeDrains({"a": [(0, 0)] * 4}, stops={"a": [[], [(9, "idle", "leave", ["x.py"]), (8, "idle", "leave"), (7, "idle", "owner", ["y.py"])]]})
        self.run_it(io, repos=[self.repos[0]])
        self.assertEqual([("a", [9])], io.relaunched)  # the second empty drain gives 9 one more build; 8 has no saved files and 7 an owner verdict, so both stay
        self.assertEqual(["a"] * 4, io.started())  # the relaunch restarts the drain count, so the repo is given up only after two more empty drains

        # #3716, #3748: a machine-fault stop (crashed or environment) goes back to Ready once for each newer OliverCode commit, unless another hold stands on
        # its full Backlog card; the run is on commit "new". Each board row is read as board_open reads it, so `held` says why a drain would not start it now.
        setups = {"capped": lambda name, n: cost_row(agent_loop.BACKSTOP, slug=f"o/{name}", story=f"story-{n}"),
                  "owner-question": lambda name, n: ask(n, slug=f"o/{name}")}
        cases = (("a", "environment", "old", {}), ("b", "crashed", "old", {}), ("c", "environment", "new", {}), ("d", "reader-held", "old", {}),  # (repo, newest stop, its commit, card changes)
                 ("owner-gated", "environment", "old", {"labels": ["owner-gated"]}), ("labelled", "environment", "old", {"labels": ["held-in-backlog"]}),
                 ("blocked", "environment", "old", {"blocked_by": [99]}), ("unsized", "environment", "old", {"size": None}),
                 ("capped", "environment", "old", {}), ("owner-question", "environment", "old", {}))
        fault_io, repos = FakeDrains(), []
        for n, (name, code, written, changes) in enumerate(cases, 10):
            agent_loop.append_run_log({"story": f"story-{n}", "repo": name, "stage": "stopped", "reason": "stopped", "code": code, "commit": written, "at": "2026-12-24T00:00:00Z"})
            repo = {"name": name, "slug": f"o/{name}", "path": str(self.root / name), "state": "done", "why": cmd_headsdown.NO_PROGRESS,
                    "left": [n], "judgements": {str(n): {"outcome": "leave"}}}
            card = {"number": n, "status": "Backlog", "labels": [], "body": "Files area: x.py", "size": "S", "author_association": "OWNER", **changes}
            fault_io.stories[name] = [{**card, "blocked_by": card.get("blocked_by", []), "held": drain_io.skip_reason(card, Path(repo["path"]))[1]}]
            if name in setups:
                setups[name](name, n)
            repos.append(repo)
        record, put_back = {"why": "", "start": 0, "repos": repos}, [("a", [10]), ("b", [11])]

        def look():
            quiet(cmd_headsdown.reopen_new, fault_io, record)

        with mock.patch.object(failure_log, "engine_commit", return_value="new"):
            look()
            self.assertEqual(put_back, fault_io.relaunched)
            self.assertEqual({"a": "waiting", "b": "waiting"}, {r["name"]: r["state"] for r in repos if r["state"] != "done"})  # every hold keeps its repo done
            self.assertEqual(({}, {"10": "new"}), (repos[0]["judgements"], repos[0]["retried"]))  # the judgement is dropped, and the retry is kept for this commit
            for r in repos:  # the same stops and the same commit: the look again puts nothing back on Ready
                r.update(state="done", why=cmd_headsdown.NO_PROGRESS)
            look()
        self.assertEqual((put_back, ["done"] * len(cases)), (fault_io.relaunched, [r["state"] for r in repos]))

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

        self.run_it(Judging(ticks=[limited, lambda io: True]), repos=self.repos[:1], hours=0.01)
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

    def test_a_restarted_drain_reads_as_ended_while_another_repos_drain_is_alive(self):
        agent_loop.log_stage("run-a", "a", "restarting")
        run_end("a", landed=1)
        repo = {"name": "a", "slug": "o/a"}
        seen = lambda mine: type("Io", (), {"now": lambda self: 0.0, "runner_alive": lambda self, name="": mine == name})()
        done = mock.Mock(poll=lambda: 0)
        self.assertFalse(cmd_headsdown.drain_running(seen("b"), repo, done, []))  # only repo b's drain lives
        self.assertTrue(cmd_headsdown.drain_running(seen("a"), repo, done, []))

    def test_a_landed_engine_change_restarts_the_run_once_on_its_record_and_no_change_does_not(self):  # #3110
        revision = {"engine.py": 1}  # what loaded_code reads: the run loaded engine.py at revision 1
        with mock.patch.object(cmd_headsdown, "loaded_code", lambda: dict(revision)):
            io = FakeDrains(ticks=[engine_lands(revision)])
            record = self.run_it(io, repos=self.repos[:1])
            self.assertEqual(["a", "a", "a"], io.started())  # the landing drain is followed by one more start, then one that lands nothing
            self.assertEqual(1, len(io.restarted))
            restarted = io.restarted[0]
            self.assertEqual((1, record["start"], record["until"], record["goal"], record["cap"], record["spent"]),
                             (restarted["restarts"], restarted["start"], restarted["until"], restarted["goal"], restarted["cap"], restarted["spent"]))
            self.assertEqual(1, record["repos"][0]["landed"])
            self.assertIsNotNone(record["ended"])
            def imports_later(io):  # a module the run first loads now is no change to what it loaded
                revision["later.py"] = 1
                return False

            unchanged = FakeDrains({"a": [(0, 1)]}, ticks=[imports_later])
            self.run_it(unchanged, repos=self.repos[:1])
            self.assertEqual([], unchanged.restarted)

    def test_a_run_with_a_refused_story_waiting_ends_stopped_and_names_it(self):  # #2095
        io = FakeDrains()
        io.open_stories = lambda repo: ([{"number": 7}, {"number": 8}], "")  # story 9 closed
        stop = {"stage": "stopped", "runner": "drain", "slug": "o/a", "at": "2999-01-01T00:00:00"}
        rows = [{**stop, "story": "story-7", "reason": "Landing refused: weakened-test"},
                {**stop, "story": "story-8", "reason": "Close refused: no commit\nmore", "code": "close-refused"},
                {**stop, "story": "story-9", "reason": "Close refused: gone", "code": "close-refused"}]
        with mock.patch.object(cmd_headsdown.settle_stopped.agent_loop, "run_log_rows", return_value=rows), \
                mock.patch.object(cmd_headsdown.settle_stopped.intake, "runner", return_value="drain"):
            record = self.run_it(io, repos=self.repos[:1])
        self.assertTrue(record["why"].startswith("Stopped, not done"))
        self.assertIn("#7 (o/a) needs the skip or `" + "|" + "| true`", record["why"])
        self.assertIn("#8 (o/a) landed and stays open: Close refused: no commit.",
                      record["why"])
        self.assertNotIn("#9", record["why"])
        record = self.run_it(FakeDrains({"a": [(0, 10)]}), repos=self.repos[:1])  # ten stopped and none landed ends the run with its own reason, ahead of the refused stories
        self.assertEqual((cmd_headsdown.STOPS_REACHED, 10), (record["why"], record["repos"][0]["stopped"]))

    def test_a_start_after_a_run_whose_process_is_gone_is_taken(self):
        io = FakeDrains()
        self.start(io)
        code, out = self.start(io)
        self.assertEqual((1, 1), (code, len(io.runs)))  # a second start is refused and starts no drain
        self.assertIn("already holds o/a, o/b", out)
        with mock.patch.object(run_lock, "pid_alive", return_value=False):
            self.assertEqual(0, self.start(io)[0])

    def test_a_goal_run_holds_the_default_cap_and_a_cap_set_on_it_is_held_and_reported(self):  # #3650
        io = FakeDrains()

        def ends():  # the run ends and writes its report, so the next start is a run of its own
            with mock.patch.object(cmd_repo, "command_clean", return_value=0):
                return quiet(cmd_headsdown.main, [], io)[0]

        self.start(io, repos=self.repos[:1], goal="clear the P1s", no_cap=True)  # a run with no cap, which a cap is set on
        self.assertEqual(0, cmd_headsdown.cap_change(25.0, io=io))
        self.assertEqual(0, ends())
        self.assertEqual(25.0, cmd_headsdown.read()["cap"])
        self.assertIn("The spending cap was no cap from", cmd_status.report_path().read_text())
        for goal, cap, held in (("clear the P1s", None, cli.SPEND_CAP), ("", None, cli.SPEND_CAP), ("clear the P1s", 25.0, 25.0)):
            with self.subTest(goal=goal, cap=cap):
                code, out = self.start(io, repos=self.repos[:1], goal=goal, cap=cap)
                self.assertEqual((0, held), (code, cmd_headsdown.read()["cap"]))
                self.assertIn("with a spending cap of", out)
                ends()
        code, out = self.start(io, repos=self.repos[:1], no_cap=True)
        self.assertEqual((0, None), (code, cmd_headsdown.read()["cap"]))
        self.assertIn("with no spending cap", out)
        ends()
        self.assertEqual(1, quiet(cmd_headsdown.main, ["start", self.repos[0], "--cap", "5", "--no-cap"], io)[0])

    def test_a_start_with_an_unknown_repo_or_a_cap_of_nothing_writes_no_record(self):
        for kwargs in ({"repos": ["no-such-repo"]}, {"cap": 0}, {"hours": 0}):
            self.assertEqual(1, self.start(FakeDrains(), **kwargs)[0])
        self.assertEqual({}, cmd_headsdown.read())

    def test_a_start_while_a_run_is_live_adds_new_repos_to_that_run_and_refuses_one_it_holds(self):
        io = FakeDrains()
        code, out = self.start(io, repos=self.repos[:1])  # start on a only
        self.assertEqual(0, code)
        self.assertIn("Heads down run started", out)
        record = cmd_headsdown.read()
        self.assertEqual(["o/a"], [r["slug"] for r in record["repos"]])
        running = cmd_headsdown.read()  # what the run's own process holds in memory
        code, out = self.start(io, repos=self.repos[1:], hours=2, goal="g")  # start on b while a run is live
        self.assertEqual(0, code)
        self.assertIn("The run now holds o/a, o/b", out)
        self.assertIn("--hours, --goal are ignored", out)
        self.assertEqual(["o/a", "o/b"], [r["slug"] for r in cmd_headsdown.read()["repos"]])
        with cmd_headsdown.failure_log.locked(cmd_headsdown.record_path()):
            cmd_headsdown.take_written(running)  # the run's next look keeps the added repo
        self.assertEqual(["o/a", "o/b"], [r["slug"] for r in running["repos"]])
        code, out = self.start(io, repos=self.repos[:1])  # a again while the run holds both
        self.assertEqual(1, code)
        self.assertIn("already holds o/a, o/b", out)
        self.assertEqual(["o/a", "o/b"], [r["slug"] for r in cmd_headsdown.read()["repos"]])
        done = cmd_headsdown.read()  # a done repo is not refused: the run reopens it
        done["repos"][0]["state"] = "done"
        cmd_headsdown.write(done)
        self.assertEqual(0, self.start(io, repos=self.repos[:1])[0])
        cmd_headsdown.take_written(running)
        self.assertEqual(["waiting", "waiting"], [r["state"] for r in running["repos"]])

    def test_a_start_that_names_a_cap_while_a_run_is_going_is_refused_with_the_runs_cap_and_spend(self):  # #3379
        io = FakeDrains()
        code, out = self.start(io, repos=self.repos[:1], cap=20.0)  # start with 20 dollar cap
        self.assertEqual(0, code)
        self.assertIn("Heads down run started", out)
        cmd_headsdown.write({**cmd_headsdown.read(), "spent": 18.07})  # simulate some spending
        code, out = self.start(io, repos=self.repos[1:], cap=10.0)  # try to start with 10 dollar cap while run is live
        self.assertEqual(1, code)
        self.assertIn("Refused: a heads down run is in progress with a cap of", out)
        self.assertIn("$18.07 spent", out)
        self.assertIn("cap 10.00", out)
        self.assertEqual(["o/a"], [r["slug"] for r in cmd_headsdown.read()["repos"]])  # b was not added

    def test_a_start_without_a_cap_still_joins_a_run_in_progress(self):  # #3379
        io = FakeDrains()
        code, out = self.start(io, repos=self.repos[:1], cap=20.0)
        self.assertEqual(0, code)
        code, out = self.start(io, repos=self.repos[1:])  # no cap
        self.assertEqual(0, code)
        self.assertIn("The run now holds o/a, o/b", out)
        self.assertEqual(["o/a", "o/b"], [r["slug"] for r in cmd_headsdown.read()["repos"]])

    def test_a_start_that_names_a_cap_while_a_run_with_the_default_cap_is_going_is_refused(self):  # #3379
        io = FakeDrains()
        code, out = self.start(io, repos=self.repos[:1])  # start with no cap
        self.assertEqual(0, code)
        self.assertIn(f"with a spending cap of {figures.cost_words(cli.SPEND_CAP)}", out)
        cmd_headsdown.write({**cmd_headsdown.read(), "spent": 10.5})  # simulate some spending
        code, out = self.start(io, repos=self.repos[1:], cap=10.0)  # try to start with cap while run has no cap
        self.assertEqual(1, code)
        self.assertIn("a cap of", out)
        self.assertIn("$10.50 spent", out)
        self.assertIn("cap 10.00", out)
        self.assertEqual(["o/a"], [r["slug"] for r in cmd_headsdown.read()["repos"]])  # b was not added

    def test_stop_with_nothing_running_says_so_and_a_plain_drain_is_marked_to_stop_after_its_work(self):  # #3239
        io = FakeDrains()
        failure_log.write_private(run_lock.path("o/a"), json.dumps({"pid": 5555, "beat": io.now(), "who": "drain a"}))
        with mock.patch.object(run_lock, "pid_alive", return_value=True):
            self.assertEqual((0, "The run was told to stop. No new story starts, and it ends after the work in progress.\n"),
                             quiet(cmd_headsdown.stop, io))
        self.assertTrue(run_lock.stopping("o/a", 5555))
        run_lock.release("o/a", 5555)
        code, out = self.start(io, repos=self.repos[:1])  # the owner's stop holds against a new start
        self.assertEqual((1, {}), (code, cmd_headsdown.read()))
        self.assertIn("only the owner starts it again, with `olivercode resume o/a`", out)
        self.assertEqual((1, "Nothing is running.\n"), quiet(cmd_headsdown.stop, io))
        with mock.patch.object(run_lock, "finishers", return_value=[("o/a", {"pid": 7})]):  # a run only finishing is still running
            self.assertEqual(0, quiet(cmd_headsdown.stop, io)[0])
        failure_log.write_private(run_lock.path("o/a"), json.dumps({"pid": 5555, "beat": io.now(), "who": "drain a"}))
        with mock.patch.object(run_lock, "pid_alive", return_value=True), mock.patch.object(run_lock, "finishers", return_value=[("o/b", {"pid": 7})]), \
                mock.patch.object(cmd_headsdown.os, "kill") as kill:
            self.assertEqual(0, quiet(cmd_headsdown.stop, io, True)[0])  # --now
        kill.assert_called_once_with(5555, cmd_headsdown.signal.SIGTERM)  # a run only finishing is told to stop, not killed


    def test_a_restart_that_cannot_exec_ends_the_run_with_its_reason(self):
        revision = {"engine.py": 1}
        cannot = FakeDrains(ticks=[engine_lands(revision)])
        with mock.patch.object(cmd_headsdown, "loaded_code", lambda: dict(revision)), \
                mock.patch.object(cannot, "restart", return_value="OSError: no exec"):
            self.start(cannot, repos=self.repos[:1])
            quiet(cmd_headsdown.run, cannot)
        self.assertEqual(["a"], cannot.started())  # no drain starts once the run ends with its reason
        self.assertIn(f"{cmd_headsdown.RESTART_FAILED}: OSError: no exec.", cmd_headsdown.read()["why"])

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
        def stop_resume_rejoin(io):  # the owner stops a, resumes it and adds it back while its drain runs; b is never stopped
            self.assertEqual(0, quiet(cmd_headsdown.stop, io, False, "o/a")[0])
            self.assertEqual(["o/a"], cmd_headsdown.read()["stopped"])
            run_lock.clear_repo_stop("o/a")
            rejoin, _ = self.start(io, repos=self.repos[:1])
            self.assertEqual(0, rejoin)
            self.assertEqual([], cmd_headsdown.read()["stopped"])  # the rejoin lifts the stop in the record
            return True

        def tell(io):
            self.assertEqual(0, quiet(cmd_headsdown.stop, io)[0])
            io.clock += 1
            self.assertTrue(cmd_drain.past_end(io, {"end_file": str(cmd_headsdown.end_path())}))  # the drain's own check
            return True

        def working(io):
            self.assertIsNone(cmd_headsdown.read()["ended"])
            return True

        io = FakeDrains({"a": [(1, 1)]}, ticks=[stop_resume_rejoin, tell, working])
        record = self.run_it(io, hours=5)
        self.assertEqual(["a", "b"], io.started())
        self.assertEqual((cmd_headsdown.STOPPED, 1), (record["why"], record["repos"][0]["landed"]))
        self.assertNotIn("the owner stopped this repo", [r["why"] for r in record["repos"]])
        self.assertEqual(1, quiet(cmd_headsdown.stop, io)[0])  # nothing is left to stop

    def test_stop_now_ends_every_live_drain_and_a_plain_drain_with_no_run_is_marked_to_stop(self):
        io = FakeDrains()
        self.assertEqual(0, self.start(io)[0])
        for slug, pid in (("o/a", 1111), ("o/b", 4242)):  # two drains hold the repos, one of them with no run around it
            failure_log.write_private(run_lock.path(slug), json.dumps({"pid": pid, "beat": io.now(), "who": "drain"}))
        with mock.patch.object(run_lock, "pid_alive", return_value=True), mock.patch.object(cmd_headsdown.os, "kill") as kill:
            self.assertEqual(0, quiet(cmd_headsdown.stop, io, True)[0])
        self.assertEqual([mock.call(1111, cmd_headsdown.signal.SIGTERM), mock.call(4242, cmd_headsdown.signal.SIGTERM)], kill.call_args_list)
        self.assertTrue(run_lock.stopping("o/b", 4242))


class TestHeadsDownReport(HeadsDownCase):
    def test_the_end_writes_one_report_prints_its_path_and_the_next_chat_shows_it_once(self):
        io = FakeDrains()
        self.start(io)
        with mock.patch.object(cmd_repo, "command_clean", return_value=0) as clean:
            code, out = quiet(cmd_headsdown.main, [], io)
        clean.assert_called_once_with(apply=True)
        path = cmd_status.report_path()
        self.assertEqual(0, code)
        self.assertEqual(cmd_headsdown.record_path().parent / "report.md", path)
        self.assertIn(f"Report written to {path}", out)
        text = path.read_text()
        self.assertIn("### o/a", text)
        self.assertIn("### o/b", text)
        self.assertIn("### Total", text)
        self.assertNotIn("systemMessage", session.payload(["note"], []))
        self.assertEqual((0, text), quiet(report_days.command_report, ["--run"]))
        cost_row(1.5, at=time.time() - 60)  # a drain's round in the last hour
        code, period = quiet(report_days.command_report, ["--since", "6"])
        self.assertEqual(0, code)
        self.assertIn("# Report for the last 6 hours", period)
        for heading in ("## What we did", "## Speed and cost", "### o/a", "The same length of time before it"):
            self.assertIn(heading, period)
        self.assertEqual(1, quiet(report_days.command_report, ["--since", "0"])[0])

    def test_a_period_report_prints_with_check_and_unnamed_rows_and_only_an_unpriced_round_is_partial(self):  # #3687
        now = time.time()
        at = failure_log.stamp(now - 60)
        agent_loop.append_run_log({"check": "validation", "exit": 0, "holder": "session", "at": at})
        agent_loop.append_run_log({"story": "story-2", "stage": "building", "at": at})  # a drain row that names no repo
        cost_row(1.5, at=now - 60)
        code, period = quiet(report_days.command_report, ["--since", "2"])
        self.assertEqual(code, 0, "the two hour report exits 0 with unnamed rows in the log")
        self.assertIn("### o/a", period)
        self.assertNotIn("None", period)
        rows = failure_log.run_log_rows()
        self.assertFalse(cmd_status.period_record(2, now, rows)["partial"], "a stage row without a price is not a partial spend")
        unpriced = {"story": "story-1", "round": 2, "cost_usd": None, "slug": "o/a", "at": at}
        self.assertTrue(cmd_status.period_record(2, now, rows + [unpriced])["partial"])

    def test_a_board_that_raises_still_ends_in_a_report(self):
        # an unread board or unsent card moves keep the repo waiting, never done, until the run's time ends
        for name, patch in (("raises", {"open_stories": mock.Mock(side_effect=OSError("no network"))}), ("none", {"open_stories": lambda self, repo: (None, "no network")}),
                            ("unsent", {"send_cards": lambda self, repo: False})):
            with self.subTest(name), mock.patch.object(cmd_headsdown, "UNREAD_WAIT", 15):
                io = type("Held", (FakeDrains,), patch)()
                a = self.run_it(io, repos=self.repos[:1], hours=0.05)["repos"][0]
                self.assertEqual((True, cmd_headsdown.ENDING), (len(io.started()) > 3, a["why"]))
                if name == "raises":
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


class WithStory9(FakeDrains):
    """Fake drains whose repo always has one open Ready story, #9, so a run checking what is buildable is exercised."""
    def open_stories(self, repo):
        return ([{"number": 9, "held": "", "blocked_by": []}], "")


class RealHold(FakeDrains):
    """Fake drains, but the real hold: `Io.keep_awake` runs the fake caffeinate."""
    keep_awake = cmd_headsdown.Io.keep_awake


class TestKeepAwake(HeadsDownCase):
    def mac(self):
        return mock.patch.object(cmd_headsdown.sys, "platform", "darwin")

    def end_dead_run(self, io, answer, repos=None):
        """Start a run, let its process die and read its state: each claim its drain left is released, and `answer(attempt)` says whether GitHub took
        the release. Returns the record and each release attempted (#2158)."""
        self.start(io, repos=repos)
        attempts = []
        with mock.patch.object(run_lock, "pid_alive", return_value=False), mock.patch.object(cmd_drain, "local_claims", return_value=[5]), \
                mock.patch.object(cmd_headsdown.Io, "release_claim", lambda _io, repo, n: attempts.append(n) or answer(len(attempts))), \
                mock.patch.object(cmd_headsdown.Io, "open_stories", staticmethod(lambda repo: ([], ""))):
            self.assertEqual({}, cmd_headsdown.active(io.now()))
        return cmd_headsdown.read(), attempts

    def test_a_release_github_refuses_is_retried_three_times_then_left_to_the_timeout(self):
        for refusals, calls in ((0, 1), (2, 3), (9, 4)):  # a dead run's claim is released, then retried on each refusal
            with self.subTest(refusals=refusals):
                record, attempts = self.end_dead_run(FakeDrains(), lambda attempt: attempt > refusals, repos=self.repos[:1])
                self.assertEqual((calls, "#5 keeps its claim until the timeout" in record["why"]), (len(attempts), refusals > 3))
                self.assertEqual(([5] * calls, None, True),
                                 (attempts, record["held_seconds"], "its process died" in record["why"] and record["ended"] is not None))

    def test_no_caffeinate_runs_on_and_says_sleep_is_not_prevented(self):
        path = temp_dir(self)
        (path / "git").symlink_to(shutil.which("git"))  # git is needed to name the repos; caffeinate is not on this PATH
        with mock.patch.dict(os.environ, {"PATH": str(path)}), self.mac():
            io = RealHold()
            code, out = quiet(cmd_headsdown.start, self.repos, io=io, hours=1)
        self.assertEqual((0, False, 1), (code, cmd_headsdown.read()["awake"], len(io.runs)))
        self.assertIn("Sleep is not prevented", out)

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


def working(io):
    """A tick: the drains keep working through this look, and the clock moves on by the sleep alone."""
    return True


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


def engine_lands(revision):
    """A tick: the drain it ends lands a change to engine.py, the file the run loaded at its revision (#3110)."""
    def tick(io):
        revision["engine.py"] = 2
        return ending(a={"landed": 1})(io)

    return tick


def told(io):
    """A tick: the owner's stop arrives, as `olivercode drain --stop` sends it."""
    quiet(cmd_headsdown.stop, io)
    return True


HOUR = cmd_drain.WAIT_MAX


class TestHeadsDownLimit(HeadsDownCase):  # #1681
    def test_buildable_stories_are_the_open_ones_no_hold_or_blocker_keeps_back(self):  # #2027
        io = mock.Mock()
        io.open_stories.return_value = ([{"number": 4, "held": "", "blocked_by": []}, {"number": 5, "held": "owner-gated", "blocked_by": []},
                                         {"number": 6, "held": "", "blocked_by": [4]}], "")
        self.assertEqual([4], cmd_headsdown.buildable(cmd_headsdown.board_stories(io, {"slug": "o/r"}), {"slug": "o/r"}))
        io.open_stories.side_effect = OSError("no network")
        self.assertIsNone(cmd_headsdown.buildable(cmd_headsdown.board_stories(io, {"slug": "o/r"}), {"slug": "o/r"}))  # an unread board is not an empty one

    def test_a_story_that_spent_its_cap_is_not_buildable(self):  # #3325
        cost_row(agent_loop.BACKSTOP, slug="o/r", story="story-4")
        io = mock.Mock()
        io.open_stories.return_value = ([{"number": 4, "held": "", "blocked_by": []}, {"number": 5, "held": "", "blocked_by": []}], "")
        self.assertEqual([5], cmd_headsdown.buildable(cmd_headsdown.board_stories(io, {"slug": "o/r"}), {"slug": "o/r"}))

    def run_story9(self):
        io = WithStory9()
        return io, self.run_it(io, repos=self.repos[:1])["repos"][0]

    def test_an_empty_drain_whose_only_ready_stories_are_capped_leaves_the_repo_done(self):  # #3325
        cost_row(agent_loop.BACKSTOP, slug="o/a", story="story-9")
        io, a = self.run_story9()
        self.assertEqual((["a", "a"], "done", cmd_headsdown.NO_PROGRESS), (io.started(), a["state"], a["why"]))
        arrives = {"on": False}  # a story filed after the repo is done is drained again, and a seen one is not

        class Late(FakeDrains):
            def open_stories(self, repo):
                return ([{"number": 8, "held": "", "blocked_by": []}] if arrives["on"] else [], "")

        def file_it(io):
            arrives["on"] = True
            return True

        io = Late({"b": [(0, 0)] * 6}, ticks=[passes(1), passes(1), passes(1), file_it])
        a = self.run_it(io)["repos"][0]
        self.assertGreater(io.started().count("a"), 2)
        self.assertEqual(([8], cmd_headsdown.NO_PROGRESS), (a["left"], a["why"]))

    def test_a_repo_whose_seen_is_settle_stopped_dict_runs_out_of_passes_and_is_done(self):  # #3586, #3587
        def judged(record, repo, may_review):  # settle_stopped records each stop's time under `seen`, as a dict, in the record the run holds
            repo.setdefault("seen", {})["172"] = "2026-12-24T00:00:00"
            return []

        io = WithStory9()
        io.settle = judged
        a = self.run_it(io, repos=self.repos[:1])["repos"][0]
        self.assertEqual((cmd_headsdown.NO_PROGRESS, [9], {"172": "2026-12-24T00:00:00"}), (a["why"], a["left"], a["seen"]))  # the stop time is still there

    def test_an_empty_drain_with_a_story_under_the_backstop_holds_the_repo_and_tries_again(self):  # #3325
        io, a = self.run_story9()
        self.assertEqual((["a", "a", "a"], cmd_headsdown.HOLDS), (io.started()[:3], a["holds"]))

    def test_each_try_at_the_limit_waits_longer_than_the_last_up_to_an_hour(self):
        gaps = []

        def gap(io):
            gaps.append(cmd_headsdown.read()["limit"]["next"] - io.now())
            return True

        io = FakeDrains(ticks=[ending(a=LIMITED), gap, passes(HOUR), ending(a=LIMITED), gap, passes(HOUR), ending(a=LIMITED), gap, passes(HOUR), told])
        self.run_it(io, repos=self.repos[:1])
        self.assertEqual([60, 120, 240], [g + cmd_headsdown.CHECK_SECONDS for g in gaps])  # each look is one check later

    def test_a_stop_or_the_cap_ends_the_wait_with_no_drain(self):
        def spend(io):
            cost_row(10)
            io.clock += HOUR  # the wait ends at the same look that reads the cost
            return True

        for tick, why in ((told, cmd_headsdown.STOPPED), (spend, cmd_headsdown.CAP_REACHED)):
            for limit in (LIMITED, {**LIMITED, "reset": HOUR}):
                (Path(os.environ["OLIVERCODE_HOME"]) / "run-log.jsonl").unlink(missing_ok=True)  # an earlier case's cost would count again
                run_lock.clear_repo_stop()  # the owner's stop of the last case would refuse this start
                io = FakeDrains(ticks=[ending(a=limit), tick])
                record = self.run_it(io, repos=self.repos[:1], cap=10)
                self.assertEqual((["a"], why, cmd_headsdown.ENDING), (io.started(), record["why"], record["repos"][0]["why"]))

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

    def test_with_no_usable_reset_one_builder_tries_after_each_longer_wait_until_a_try_lands(self):
        def tries(io):
            self.assertEqual((["a", "b", "a"], ["--parallel", "1", "--foreground"]), (io.started(), io.flags[-1]))
            return True

        io = FakeDrains(ticks=[ending(a=LIMITED, b={**LIMITED, "reset": -600}),  # b names a reset earlier than its own start
                               passes(30), sees(self, "a", "b"), passes(60), tries, sees(self, "a", "b", "a"),
                               ending(a=LIMITED), passes(60), sees(self, "a", "b", "a"), passes(90), sees(self, "a", "b", "a", "a"),
                               ending(a={**LIMITED, "landed": 1})])
        record = self.run_it(io)
        self.assertEqual(["a", "b", "a", "a", "a", "b", "a", "b"], io.started())
        self.assertEqual([["--foreground"]] * 2, io.flags[-2:])
        self.assertEqual([None] * 4, [w["reset"] for w in record["waits"][:4]])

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

    def test_no_try_is_waited_for_beyond_the_runs_time(self):
        io = FakeDrains(ticks=[passes(1720), ending(a=LIMITED)])
        record = self.run_it(io, repos=self.repos[:1], hours=0.5)
        self.assertEqual((["a"], cmd_headsdown.NO_TIME), (io.started(), record["why"]))
        self.assertLess(record["ended"], record["until"])

    def test_a_reset_after_the_runs_end_is_recorded_and_not_waited_for(self):
        io = FakeDrains(ticks=[ending(a={**LIMITED, "reset": 7200}, b={"landed": 1})])
        record = self.run_it(io, hours=1)
        self.assertEqual((["a", "b"], cmd_headsdown.LIMIT_LATE), (io.started(), record["why"]))
        self.assertGreater(record["waits"][0]["reset"], record["until"])
        self.assertLess(record["ended"], record["until"])


class TestHeadsDownHold(HeadsDownCase):  # #1681
    def one(self, io, **kwargs):
        return self.run_it(io, repos=self.repos[:1], **kwargs)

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

    def test_points_under_the_reserve_start_the_drain_again_once_at_the_reset(self):
        for floor in ("", "abc"):  # a floor that is not a number falls back to the default, so the run goes on
            with self.subTest(floor=floor), mock.patch.dict(os.environ, {"OLIVERCODE_GH_POINTS_FLOOR": floor}):
                io = FakeDrains(ticks=[both(low(1800), ending(a={})), passes(1700), sees(self, "a"), both(recovered, passes(100)), sees(self, "a", "a")])
                record = self.one(io, hours=2)
                self.assertEqual((["a", "a", "a"], cmd_headsdown.NO_PROGRESS), (io.started(), record["repos"][0]["why"]))
                self.assertEqual([cmd_headsdown.HOLD], [w["cause"] for w in record["waits"]])
                self.assertIn("GitHub is held until", record["repos"][0]["waited"][0])

    def test_a_drain_that_landed_after_a_reset_waits_for_the_next_one(self):
        io = FakeDrains(ticks=[both(low(600), ending(a={})), passes(600), both(low(600), ending(a={"landed": 1})), passes(500), sees(self, "a", "a"),
                               both(recovered, passes(100))])
        self.one(io)
        self.assertEqual(["a", "a", "a", "a"], io.started())

    def test_a_github_hold_reset_after_the_runs_end_is_recorded_and_the_repo_is_done_not_waited_for(self):
        io = FakeDrains(ticks=[both(low(7200), ending(a={"landed": 1}))])
        record = self.one(io, hours=1)
        self.assertEqual(["a"], io.started())
        self.assertIn("after the run's end", record["repos"][0]["why"])
        self.assertGreater(record["waits"][0]["reset"], record["until"])
        self.assertLess(record["ended"], record["until"])

class TestHeadsDownHeld(HeadsDownCase):
    def test_a_drain_that_lost_the_lock_to_another_run_starts_again_when_that_run_ends(self):
        def lose(io):
            run_lock.acquire("o/a", "drain a", io.clock, pid=os.getpid())
            io.live.pop("a").code = 0  # it found the lock held, so it logged no run-end row
            return True

        def release(io):
            self.assertEqual(["a"], io.started())
            run_lock.release("o/a", os.getpid())
            return True

        repo = self.run_it(FakeDrains(ticks=[lose, release]), repos=self.repos[:1])["repos"][0]
        self.assertEqual((3, [cmd_headsdown.HELD]), (repo["starts"], repo["waited"]))

    def test_a_drain_that_ends_while_an_earlier_drain_still_finishes_a_story_holds_the_repo_until_it_ends(self):  # #3524
        alive = [True]  # the earlier drain's process: it handed the repo over and still validates its story

        def finishing(io):
            failure_log.write_private(run_lock.path("o/a"), json.dumps({"finishing": {"pid": 7, "building": [], "stories": [4]}}))
            return False

        def ends(io):
            alive[0] = False
            return False

        io = FakeDrains(ticks=[finishing, ends])
        with mock.patch.object(run_lock, "pid_alive", side_effect=lambda pid: pid == 7 and alive[0]):
            repo = self.run_it(io, repos=self.repos[:1])["repos"][0]
        self.assertEqual((["a", "a", "a"], [cmd_headsdown.HELD], cmd_headsdown.NO_PROGRESS), (io.started(), repo["waited"], repo["why"]))

    def test_a_backlog_story_a_drain_can_build_goes_to_ready_and_the_rest_stay(self):  # #2040
        rows = [{"number": 4, "status": "Backlog", "labels": [], "body": ""},
                {"number": 5, "status": "Backlog", "labels": [{"name": "owner"}], "body": ""},
                {"number": 6, "status": "Backlog", "labels": [{"name": "epic"}], "body": ""},
                {"number": 7, "status": "Ready", "labels": [], "body": ""},
                {"number": 8, "status": "Backlog", "labels": [], "body": "", "blocked_by": [4]},
                {"number": 9, "status": "Backlog", "labels": [{"name": "held-in-backlog"}], "body": ""},  # the audit's deletion waits for the owner
                {"number": 10, "status": "Backlog", "labels": [], "body": ""},  # the run judged this one (#3518)
                {"number": 11, "status": "Backlog", "labels": [], "body": ""},  # its owner question is open (#3527)
                {"number": 12, "status": "Backlog", "labels": [], "body": ""}]  # its stop line is open, so a new run keeps it (#3671)
        question = owner_queue.add("headsdown", "Story #11 waits on your answer (permission): ship?", key="settle:o/r#11", decision="permission")
        stop = owner_queue.add("drain", "Story #12 waits on you: a gate", key="policy-stop:o/r#12", decision="permission")
        for name, issues, moved, said in (("promotes", rows, [4], "o/r moves #4 from Backlog to Ready"), ("nothing", [rows[3]], [], "")):
            with self.subTest(name), mock.patch.object(cmd_drain.Io, "set_card") as card, mock.patch.object(cmd_drain.Io, "send_cards") as send:
                board = cmd_headsdown.Io()
                board.open_stories = lambda repo, issues=issues: (issues, "")
                repo = {"slug": "o/r", "path": "/repo", "judgements": {"10": {"outcome": "waits"}}}
                result, printed = quiet(board.promote, repo)
                self.assertEqual([mock.call(n, {"status": "Ready"}) for n in moved], card.call_args_list)
                self.assertEqual(moved, result)
                self.assertEqual(1 if issues is rows else 0, printed.count("keeps #10 in Backlog: the run judged it."))
                self.assertEqual(1 if issues is rows else 0, printed.count("keeps #11, #12 in Backlog: its owner question is open."))
                self.assertEqual(0, quiet(board.promote, repo)[1].count("keeps #10"))  # named once
                card.reset_mock()
                self.assertEqual(bool(moved), send.called)
                self.assertIn(said, printed)
        owner_queue.close(question["id"], "answered")
        owner_queue.close(stop["id"], "the settle pass set the story back on Ready")  # a closed stop line no longer holds (#3671)
        with mock.patch.object(cmd_drain.Io, "set_card") as card, mock.patch.object(cmd_drain.Io, "send_cards"), \
                mock.patch.object(cmd_headsdown.Io, "open_stories", return_value=(rows, "")):
            result = quiet(cmd_headsdown.Io().promote, {"slug": "o/r", "path": "/repo", "judgements": {"10": {"outcome": "waits"}}})[0]
        self.assertEqual([4, 11, 12], result)  # the answered question and the closed stop line let #11 and #12 go to Ready again
        self.assertIn(mock.call(11, {"status": "Ready"}), card.call_args_list)

    def test_a_fault_in_the_judging_never_ends_the_run(self):
        with mock.patch.object(settle_stopped, "settle", side_effect=ValueError("boom")), mock.patch.object(sys, "stderr") as err:
            self.assertEqual([], cmd_headsdown.Io().settle({"start": time.time(), "repos": []}, {"name": "r", "slug": "o/r", "path": "/repo"}, lambda: True))
        self.assertIn("boom", "".join(c.args[0] for c in err.write.call_args_list))
        with mock.patch.object(cmd_repo, "command_clean", side_effect=OSError("disk")), \
                mock.patch.object(sys, "stderr") as err:
            cmd_headsdown.Io().clean()
        self.assertIn("disk", "".join(c.args[0] for c in err.write.call_args_list))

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
        record = self.run_it(io, hours=5, cap=100.0)
        self.assertEqual(["a", "b"], io.started())
        self.assertEqual((105.0, False, cmd_headsdown.CAP_REACHED), (record["spent"], record["partial"], record["why"]))

    def test_an_older_record_with_no_cap_keeps_going_past_100_dollars(self):
        self.start(FakeDrains(), repos=self.repos[:1])
        record = {**cmd_headsdown.read(), "cap": None, "spent": 150.0}
        self.assertIn("with no cap.", figures.speed_lines(record, None, {}, 0, 60)[1])
        self.assertEqual("", drain_story.at_cap({"spend": dict(record), "counted": set()}))

    def test_a_cap_raised_during_a_run_lets_it_go_on_past_the_old_cap(self):
        def spend(io):
            cost_row(30)
            return True

        def raise_cap(io):
            self.assertEqual(0, quiet(cmd_headsdown.main, ["cap", "100"], io)[0])
            return True

        def more(io):
            cost_row(40)  # 70 in all, past the first cap of 50
            return True

        io = FakeDrains({"a": [(1, 0)]}, ticks=[spend, raise_cap, more])
        record = self.run_it(io, repos=self.repos[:1], cap=50.0, hours=5)
        self.assertEqual((70.0, 100.0, False, cmd_headsdown.ALL_DONE),
                         (record["spent"], record["cap"], record["cap_reached"], record["why"]))
        text = cmd_status.report_path().read_text()  # the report lists each cap and when it was set
        self.assertRegex(text, r"The spending cap was \$50\.00 from .+, then \$100\.00 from .+\.")
        self.assertNotIn("### Total", text)  # one repo: its block already holds the Total's figures

    def test_a_cap_below_the_spend_or_with_no_run_is_refused_and_names_the_spend(self):
        self.assertEqual(1, quiet(cmd_headsdown.cap_change, 10.0, FakeDrains())[0])  # no run
        io = FakeDrains()
        self.start(io, repos=self.repos[:1], cap=100.0, hours=5)
        cmd_headsdown.write({**cmd_headsdown.read(), "spent": 60.0})
        code, out = quiet(cmd_headsdown.cap_change, 50.0, io)
        self.assertEqual((1, True, 100.0), (code, "$60.00" in out, cmd_headsdown.read()["cap"]))
        code, out = quiet(cmd_headsdown.cap_change, 60.0, io)  # equal to the spend is refused too
        self.assertEqual((1, True), (code, "must be higher" in out))
        cmd_headsdown.write({**cmd_headsdown.read(), "cap_reached": True})
        self.assertEqual(1, quiet(cmd_headsdown.cap_change, 200.0, io)[0])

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
        loop = cmd_headsdown.agent_loop
        with mock.patch.object(loop, "run_log_rows", wraps=loop.run_log_rows) as parsed:
            cmd_headsdown.read_spend(record, counted)
            cmd_headsdown.read_spend(record, counted)
        self.assertEqual(1, parsed.call_count)  # an unchanged log is parsed once
        self.assertEqual((5.0, False), (record["spent"], record["partial"]))
        (Path(os.environ["OLIVERCODE_HOME"]) / "run-log.jsonl").unlink()
        cost_row(None, story="story-2")
        cmd_headsdown.read_spend(record, counted)
        self.assertEqual((5.0, True), (record["spent"], record["partial"]))


class TestHeadsDownPhrase(HeadsDownCase):
    def test_a_start_takes_a_time_a_cap_both_or_neither(self):  # #1659
        for said, hours, cap in (([], None, 100.0), (["--hours", "2"], 2, 100.0),
                                 (["--cap", "5"], None, 5.0), (["--cap", "250"], None, 250.0),
                                 (["--cap", "5", "--hours", "2"], 2, 5.0),
                                 (["--ask"], None, 100.0), (["--autonomous"], None, 100.0)):
            cmd_headsdown.record_path().unlink(missing_ok=True)
            io_ = FakeDrains()
            self.assertEqual(0, quiet(cmd_headsdown.main, ["start", *self.repos, *said], io_)[0], said)
            record = cmd_headsdown.read()
            expect = (hours and record["start"] + hours * 3600, cap, "--ask" not in said)
            self.assertEqual(expect, (record["until"], record["cap"], record["autonomous"]), said)

    def test_a_wrong_call_prints_the_use_and_starts_nothing(self):
        for argv in (["stop"], ["start", self.repos[0], "--hours", "0"],
                     ["start", self.repos[0], "--cap", "nan"], ["start", self.repos[0], "--hours"],
                     ["follow", self.repos[0]], ["follow", "--after", "x"],
                     ["follow", "--hours", "1"], ["cap", "0"], ["follow", "--no-cap"]):
            code, out = quiet(cmd_headsdown.main, argv, FakeDrains())
            self.assertEqual((2, True), (code, "Usage:" in out), argv)
        self.assertEqual({}, cmd_headsdown.read())


class Following(cmd_headsdown.Io):
    """A fake clock for `follow`: one of `ticks` runs at each sleep, and the run's process lives until `gone`."""

    def __init__(self, *ticks):
        self.clock, self.ticks, self.gone, self.slept = cmd_headsdown.read()["start"], list(ticks), False, 0

    def now(self):
        return self.clock

    def alive(self, pid):
        return not self.gone

    def sleep(self, seconds):
        self.slept += 1
        self.ticks.pop(0)(self)


class TestFollow(HeadsDownCase):
    def setUp(self):
        super().setUp()
        self.start(FakeDrains())

    def follow(self, io_, after=0):
        return quiet(cmd_headsdown.follow, after, io_)[1]

    def test_it_prints_nothing_until_the_run_queues_a_question_and_the_run_carries_on(self):  # #1659
        def others(io_):
            owner_queue.add("drain", "Story #5 waits on you: a gate", extra={"key": "policy-stop:o/a#5"}, decision="permission")
            owner_queue.add("s1", "Pick a price", decision="permission")

        quiet_so_far = []

        def question(io_):
            quiet_so_far.append(sys.stdout.getvalue())
            ask(recommend="Allow it once.", waits="#7, #8")

        io_ = Following(others, question)
        out = self.follow(io_)
        self.assertEqual([""], quiet_so_far)
        for part in ("Question 3: Story #7 waits on your answer", "Recommendation: Allow it once.", "Waits on it: #7, #8 in o/a", "follow --after 3"):
            self.assertIn(part, out)
        self.assertNotIn("Pick a price", out)
        self.assertNotIn("Story #5", out)
        self.assertIsNone(cmd_headsdown.read()["ended"])

    def test_an_asked_question_wakes_no_one_again_and_the_end_is_said_once_the_process_is_gone(self):
        first = ask()

        def ended(io_):
            cmd_headsdown.write({**cmd_headsdown.read(), "ended": io_.clock, "why": cmd_headsdown.ALL_DONE})

        io_ = Following(ended, lambda io_: setattr(io_, "gone", True))
        out = self.follow(io_, after=first["id"])
        self.assertEqual(2, io_.slept)
        self.assertEqual(f"The heads down run ended. {cmd_headsdown.ALL_DONE}\n", out)

    def test_a_run_that_died_is_said(self):
        io_ = Following()
        io_.gone = True
        self.assertIn("stopped without ending: its process", self.follow(io_))
        code, out = quiet(cmd_headsdown.main, ["follow", "--after", "0"], io_)  # an id of 0 is accepted
        self.assertEqual((0, "stopped without ending: its process" in out), (code, True), out)

class TestAutonomous(HeadsDownCase):
    def test_an_autonomous_run_answers_recommended_questions_and_holds_the_rest(self):
        self.start(FakeDrains(), autonomous=True)
        io_ = FakeDrains()
        held = []
        io_.hold = lambda repo, n, why: held.append((n, why)) or True
        question = "Story #8 needs your decision: should it still delete a.txt?"
        scope = owner_queue.add("headsdown", question,
                              extra={"key": "groom:o/a#8", "story": 8, "recommend": "Keep it."}, decision="permission")
        owner = ask(recommend="Allow it once.")
        bare = owner_queue.add("headsdown", "Story #9 needs your decision: merge 9 into 10?",
                             extra={"key": "groom:o/a#9", "story": 9}, decision="permission")
        bare_owner = owner_queue.add("headsdown", "Story #10 waits on your answer (release): ship?",
                                   extra={"key": "settle:o/a#10", "story": 10}, decision="permission")
        fix = owner_queue.add("maintain", "maintain branches: x is off. Fix: `git config a b`", decision="permission")
        plain = owner_queue.add("maintain", "maintain branches: y is stale", decision="permission")
        cmd_headsdown.answer_own(io_, {**cmd_headsdown.read(), "autonomous": False})
        ids = [scope["id"], owner["id"], bare["id"], bare_owner["id"], fix["id"], plain["id"]]
        # off unless the flag is given
        self.assertEqual(ids, [i["id"] for i in owner_queue.open_items()])
        record = cmd_headsdown.read()
        cmd_headsdown.answer_own(io_, record)
        open_ids = [i["id"] for i in owner_queue.open_items()]
        # owner-only items, and items with no story, stay open
        self.assertEqual([owner["id"], bare_owner["id"], plain["id"]], open_ids)
        # the story of a question with no recommendation is held once, and its question closes
        self.assertEqual([(9, "Story #9 needs your decision: merge 9 into 10?")], held)
        self.assertEqual([(scope["id"], "Keep it."), (fix["id"], "git config a b")],
                         [(a["id"], a["answer"]) for a in record["answered"]])
        boards = {r["slug"]: ([], "") for r in record["repos"]}
        record["ended"] = record["start"] + 60
        report = cmd_status.build_report(record, None, boards, [], [])
        self.assertIn("- Answered itself: " + question + " Recommendation given: Keep it.", report)

    def test_a_recommendation_that_holds_a_secret_is_never_answered_by_the_run(self):
        self.start(FakeDrains(), autonomous=True)
        item = ask(recommend="Use password: hunter2hunter2")
        cmd_headsdown.answer_own(FakeDrains(), cmd_headsdown.read())
        self.assertEqual([item["id"]], [i["id"] for i in owner_queue.open_items()])
