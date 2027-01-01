"""The figures cmd_status shares with watch, the drain and the hooks."""

import contextlib
import io
import json
import os
import re
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo
from unittest import mock

from _support import HomeCase, temp_dir

from lib import cmd_drain, cmd_status, drain_io, failure_log, figures, report_days, run_lock  # noqa: E402


def stage(story: str, name: str, hhmm: str, seconds: int = 0, repo: str = "r") -> dict:
    return {"story": story, "repo": repo, "stage": name, "at": f"2026-11-22T{hhmm}:00Z", "seconds": seconds}


def queue(ready: list, slug: str = "o/r", hhmm: str = "09:00") -> dict:
    repo = slug.rsplit("/", 1)[-1]
    return {**stage(f"run-{repo}", "queue", hhmm, repo=repo), "slug": slug, "ready": ready}


class TestRunLog(unittest.TestCase):
    def test_a_run_log_row_carries_the_time_it_was_written(self):
        """#987: each row says when it was written, so the status line can tell a stalled builder from a slow one."""
        from lib import agent_loop
        with tempfile.TemporaryDirectory() as home, mock.patch.dict(os.environ, {"OLIVERCODE_HOME": home}):
            agent_loop.log_round("story-7", 1, "m", {"stop": "end_turn"})
            row = cmd_status.run_log()[-1]
        self.assertRegex(row["at"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")

    def test_the_clock_follows_the_timeZone_setting(self):
        at = datetime(2026, 12, 31, 12, 0, tzinfo=timezone.utc).timestamp()
        with mock.patch.object(cmd_status.local_config, "zone", return_value=ZoneInfo("Asia/Tokyo")):
            self.assertEqual("9:00 p.m. JST", cmd_status.clock(at, at))


class TestRunnerAlive(unittest.TestCase):
    def test_the_process_table_is_read_with_pgrep_full_command_so_the_caller_can_see_itself(self):
        with mock.patch.object(cmd_status.subprocess, "run", return_value=mock.Mock(returncode=0)) as run:
            self.assertTrue(cmd_status.runner_alive())
        pattern = "(^|/)olivercode (drain)( |$)"
        self.assertEqual(["pgrep", "-fa", pattern], run.call_args.args[0])
        for line, drain in (("python3 -u /x/scripts/olivercode drain r --foreground", True), ("python3 -c sleep olivercode drain", False)):  # #1907
            with self.subTest(line=line):
                self.assertEqual(drain, bool(re.search(pattern, line)))

    def test_no_drain_process_or_a_missing_pgrep_reads_as_not_alive(self):
        for name, kwargs in (("no match", {"return_value": mock.Mock(returncode=1)}), ("no pgrep", {"side_effect": OSError})):
            with self.subTest(name), mock.patch.object(cmd_status.subprocess, "run", **kwargs):
                self.assertFalse(cmd_status.runner_alive())

    def test_a_named_repo_matches_only_its_own_drain_by_name_or_path(self):
        with mock.patch.object(cmd_status.subprocess, "run", return_value=mock.Mock(returncode=0)) as run:
            cmd_status.runner_alive("app")
        pattern = run.call_args.args[0][2]
        for line, mine in (("python3 /x/olivercode drain app --foreground", True), ("/x/olivercode drain /r/app", True),
                           ("/x/olivercode drain app2", False), ("/x/olivercode drain OliverCode", False)):
            with self.subTest(line=line):
                self.assertEqual(mine, bool(re.search(pattern, line)))


class TestWindowSplit(unittest.TestCase):
    def test_a_session_in_a_story_worktree_in_either_folder_counts_for_its_repo(self):  # #2423
        caught = {}
        def split_in(windows, logged, repo_of):
            caught["repo_of"] = repo_of
            return [], set(), None, 0
        with mock.patch.object(figures.usage_sessions, "split_in", side_effect=split_in):
            figures.window_split([], [{"slug": "o/app", "name": "app"}], [])
        for cwd, slug in (("/r/_worktrees/app-7/src", "o/app"), ("/r/_worktrees.noindex/app-7", "o/app"),
                          ("/r/_worktrees.noindex/app-base-ab12cd34", "o/app"), ("/r/elsewhere/app-7", None)):
            with self.subTest(cwd=cwd):
                self.assertEqual(slug, caught["repo_of"](cwd))


class TestWatchUntilExit(unittest.TestCase):
    """#1490: `watch REPO --until-exit` prints nothing while the drain runs and one line when it ends."""

    def watch(self, batches, alive=True):
        """Run the watch over a log that grows by one batch at each sleep. Returns the lines it printed and the sleeps it took."""
        log, lines, steps = list(batches[0]), [], []

        def sleep(seconds):
            steps.append(1)
            self.assertEqual(10, seconds)
            self.assertEqual([], lines)
            self.assertLess(len(steps), 20)
            log.extend(batches[len(steps)] if len(steps) < len(batches) else [])

        with mock.patch.object(cmd_status, "run_log", side_effect=lambda: list(log)), mock.patch.object(cmd_status.run_lock, "active", return_value={}), \
                mock.patch.object(cmd_status, "runner_alive", return_value=False), mock.patch("lib.drain_io.resolve_repo", return_value=Path("/x/r")), \
                mock.patch("lib.cmd_drain.slug_of", return_value="o/r"):
            code = cmd_status.command_watch(["r", "--until-exit"], sleep=sleep, out=lines.append, alive=(lambda: True) if alive else None)
        self.assertEqual(0, code)
        return lines, len(steps)

    def end(self, hhmm, landed, stopped, **extra):
        return {**stage("run-r", "run-end", hhmm), "landed": landed, "stopped": stopped, **extra}

    def test_a_run_that_landed_nothing_never_says_to_start_the_drain_again(self):
        lines, _ = self.watch([[self.end("09:00", 0, 2, skipped={"7": "blocker"})]], alive=False)
        self.assertNotIn("start the drain", "\n".join(lines))
        self.assertIn("Next: wait for the usage limit or GitHub hold to clear, or diagnose the failure and file it", "\n".join(lines))

    def test_a_run_that_ended_at_its_end_time_never_says_to_start_the_drain_again(self):  # #1650
        for reason in (cmd_drain.END_REACHED, f"The run stopped: GitHub's rate-limit hold was still on. {cmd_drain.END_REACHED}"):
            lines, _ = self.watch([[self.end("09:00", 1, 1, reason=reason, skipped={"7": "blocker"})]], alive=False)
            text = "\n".join(lines)
            self.assertIn(cmd_drain.END_REACHED, text)
            self.assertEqual("Next: start no new run, since this one reached its end time.", text.split("\n")[-1])
            self.assertNotIn("start the drain", text)

    def test_a_run_the_owner_stopped_never_says_to_start_the_drain_again(self):
        lines, _ = self.watch([[self.end("09:00", 1, 1, reason=cmd_drain.OWNER_STOPPED, skipped={"7": "blocker"})]], alive=False)
        text = "\n".join(lines)
        self.assertEqual("Next: start no new run, since the owner stopped this one.", text.split("\n")[-1])
        self.assertNotIn("start the drain", text)

    def test_a_run_a_github_hold_stopped_says_to_wait_for_the_hold_and_never_that_nothing_is_left(self):  # #1578
        hold = "The run stopped: GitHub has 100 GraphQL points left, under the shared reserve of 500, so gh calls hold until about 10:00. Queue the pending work."
        lines, _ = self.watch([[queue([[5, "P1 #5 Open story"]], hhmm="07:50"), self.end("08:00", 9, 0)],
                               [stage("run-r", "stopped", "09:00"), self.end("09:00", 0, 0, reason=hold)]])
        text = "\n".join(lines)
        self.assertEqual("Next: wait for GitHub's hold to lift, then start the drain again: `olivercode drain r`.", text.split("\n")[-1])
        self.assertNotIn("nothing is left to build", text)


class TestWhere(unittest.TestCase):
    def setUp(self):
        self.enterContext(mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(temp_dir(self))}))  # the run log is read from here

    def where(self, argv, problem="", held=None, log=None, items=None, alive=None):
        lines = []
        read = mock.patch.object(cmd_status.failure_log, "run_log_rows", return_value=log) if log is not None else contextlib.nullcontext()
        with read, mock.patch.object(cmd_status, "claims", return_value=held or {}), \
                mock.patch.object(cmd_status, "run_holders", return_value={}), mock.patch.object(cmd_status, "next_ready", return_value=None), \
                mock.patch.object(cmd_status, "problem_line", return_value=problem), \
                mock.patch.object(cmd_status.owner_queue, "open_items", return_value=items if items is not None else [{"id": 4, "step": "Pick a name"}]), \
                mock.patch("lib.drain_io.resolve_repo", side_effect=lambda n: Path("/x/r") if n == "r" else None), mock.patch("lib.cmd_drain.slug_of", return_value="o/r"):
            code = cmd_status.command_where(argv, out=lines.append, alive=alive or (lambda: True))
        return code, lines

    def test_where_asks_whether_the_run_is_alive_once(self):  # F31
        asked = mock.Mock(return_value=True)
        code, _ = self.where(["r"], alive=asked)
        self.assertEqual(0, code)
        asked.assert_called_once_with()

    def test_where_answers_in_one_read_and_json_carries_the_same_parts(self):
        code, lines = self.where(["r"], problem="Problem: hooks: stale")
        self.assertEqual(0, code)
        self.assertIn("Next Ready for o/r: unknown until a drain runs.", lines)
        self.assertEqual(["Needs you: Pick a name. Your choice.", "Drain spend today: none recorded.", "Problem: hooks: stale"], lines[-3:])
        _, [raw] = self.where(["r", "--json"], problem="Problem: hooks: stale")
        self.assertEqual({"lines", "needs", "spend", "problem", "building", "landed", "landed_by", "updated", "runs"}, set(json.loads(raw)))
        self.assertEqual((0, 0, None, []), tuple(json.loads(raw)[k] for k in ("building", "landed", "updated", "runs")))
        self.assertEqual([{"repo": "", "line": "Pick a name. Your choice.", "full": "#4 Pick a name"}], json.loads(raw)["needs"])
        since = datetime(2026, 11, 22, 9, 0, tzinfo=timezone.utc).timestamp()
        row = {**queue([[n, f"#{n}"] for n in range(10)]), "waiting": 24}
        self.assertIn("24 left", cmd_status.where_banner(since + 60, {}, [row], "o/r", since))
        self.assertIn("10 left", cmd_status.where_banner(since + 60, {}, [queue([[n, f"#{n}"] for n in range(10)])], "o/r", since))
        dry = cmd_status.where_banner(since + cmd_status.DROUGHT + 60, {}, [row], "o/r", since)  # 31 minutes with 24 stories left and none landed
        self.assertTrue(dry.startswith("No story has landed for 31 minutes."), dry)
        self.assertNotIn("nothing needs you", dry)
        now = time.time()  # the strip's answer is shared: 25 seconds, unless --fresh
        with mock.patch.object(cmd_status.time, "time", return_value=now):
            _, [first] = self.where(["--json"], problem="Problem: first")
        with mock.patch.object(cmd_status.time, "time", return_value=now + 10), \
                mock.patch.object(cmd_status.failure_log, "run_log_rows", side_effect=AssertionError("the run log was read")):
            _, [again] = self.where(["--json"], problem="Problem: second")
        self.assertEqual(first, again)
        with mock.patch.object(cmd_status.time, "time", return_value=now + 10):
            _, [fresh] = self.where(["--json", "--fresh"], problem="Problem: second")
        self.assertIn("Problem: second", fresh)
        with mock.patch.object(cmd_status.time, "time", return_value=now + 36):  # 26 seconds after the fresh answer was saved
            _, [late] = self.where(["--json"], problem="Problem: third")
        self.assertIn("Problem: third", late)

    def test_a_landed_story_whose_claim_is_still_held_is_not_building(self):  # #3554
        log = [stage("story-5", "claimed", "09:00"), stage("story-5", "landed", "09:10")]
        _, lines = self.where(["r"], held={"o/r#5": {"at": time.time() - 600, "agent": "builder"}}, log=log)
        self.assertTrue(lines[0].startswith("Working, nothing needs you. Run "), lines[0])  # the banner names no story
        self.assertFalse(any(line.startswith("#5 in") or "Now:" in line for line in lines))  # no building line for it
        self.assertIn("The runner is running and no story is building.", lines)

    def test_the_needs_line_for_a_repo_counts_the_items_of_others(self):  # #3554
        _, lines = self.where(["r"], items=[{"id": 9, "repo": "other", "step": "Story #1472 waits on your answer"}])
        self.assertIn("Needs you: nothing in this repo (1 in others; see `olivercode owner list`).", lines)

    def test_with_no_repo_each_needs_line_names_its_repo_before_the_question(self):  # #3554
        items = [{"id": 9, "repo": "other", "step": "Pick a color"}, {"id": 4, "repo": "r", "step": "Pick a name"}]
        _, lines = self.where([], items=items)
        self.assertIn("Needs you: other: Pick a color. Your choice.; r: Pick a name. Your choice.", lines)

    def test_needs_lines_carry_no_path_or_output_and_a_story_is_one_line(self):  # #3241
        tool = {"id": 7, "repo": "ThirdRepo", "recommend": "Save or discard by hand",
                "step": "Two folders could not be backed up (secret scan). The gate said: scripts/lib/x.py:12 `token=abc`"}
        [line] = cmd_status.needs_list([tool])
        self.assertEqual(("ThirdRepo", "Two folders could not be backed up (secret scan). Recommended: Save or discard by hand."), (line["repo"], line["line"]))
        self.assertIn("scripts/lib/x.py:12", line["full"])  # Details still shows the whole text
        [one] = cmd_status.needs_list([{"id": i, "repo": "SecondRepo", "story": 199, "step": f"Story 199 step {i}. More detail"} for i in (1, 2, 3)])
        self.assertEqual(3, one["full"].count("\n") + 1)
        branches = [{"id": i, "repo": f"Repo{i % 3}", "step": f"Unlanded work: branch {i} has commits not on main.", "recommend": "Merge it if its checks pass."}
                    for i in range(1, 8)]
        [many] = cmd_status.needs_list(branches)  # seven items, one decision, in three repos
        self.assertEqual(("", "7 items in Repo0, Repo1, Repo2 (#1, #2, #3, #4, #5, #6, #7): Unlanded work: branch 1 has commits not on main. "
                              "Recommended: Merge it if its checks pass."), (many["repo"], many["line"]))
        self.assertEqual(7, many["full"].count("\n") + 1)
        stops = [{"id": 10 + n, "repo": "SecondRepo", "story": 300 + n, "recommend": "Change the story as recommended.",
                  "step": f"Story #{300 + n} waits on your answer (review): the reader returned findings twice."} for n in range(5)]
        [stopped] = cmd_status.needs_list(stops)  # five stories stopped the same way
        self.assertIn("5 items in SecondRepo (#300, #301, #302, #303, #304): Story #300 waits on your answer (review)", stopped["line"])
        self.assertTrue(stopped["line"].endswith("Recommended: Change the story as recommended."))
        groom = {"id": 20, "repo": "SecondRepo", "story": 305, "recommend": "Approve the caption.", "step": "Story #305 needs your decision: caption."}
        self.assertEqual(2, len(cmd_status.needs_list([groom, *stops[:1]])))  # different questions stay two lines

    def test_a_waiting_run_and_a_died_run_are_listed_with_their_landed_and_left_counts(self):  # #3240
        now = datetime(2026, 11, 22, 11, 0, tzinfo=timezone.utc).timestamp()
        log = [queue([[1, "#1 a"], [2, "#2 b"], [3, "#3 c"]], slug="o/a", hhmm="08:00"), stage("story-1", "claimed", "09:00", repo="a"),
               stage("story-1", "landed", "09:10", repo="a"), queue([[4, "#4 d"], [5, "#5 e"]], slug="o/b", hhmm="08:00")]
        locks = [("o/a", {"pid": 1, "since": now - 7200, "beat": now - 600, "waiting": True}, ""),
                 ("o/b", {"pid": 2, "since": now - 7200, "beat": now - 3600}, "its process 2 is gone")]
        with mock.patch.object(cmd_status.run_lock, "locks", return_value=locks):
            waiting, died = cmd_status.run_entries(now, log, {}, {"repos": [{"slug": "o/a"}], "until": None, "cap": None})
        self.assertEqual(("waiting", "for a free builder, 110 min", 1, 2, "heads down, no end time, no cap"),
                         tuple(waiting[k] for k in ("state", "detail", "landed", "left", "heads_down")))
        self.assertEqual(("died", 0, 2), (died["state"], died["landed"], died["left"]))
        self.assertRegex(died["detail"], r"^at \d+:\d\d [ap]\.m\. \S+$|^at 2026-")
        locks = [("o/a", {"pid": 1, "since": now - 7200, "waiting": True, "stopping": True}, "")]
        with mock.patch.object(cmd_status.run_lock, "locks", return_value=locks):
            [stopping] = cmd_status.run_entries(now, [], {}, {})
        self.assertEqual(("stopping", "after its work in progress"), (stopping["state"], stopping["detail"]))
        rows = [{"repo": repo, "stage": name} for repo, name in (("r", "claimed"), ("r", "run-end"), ("r", "claimed"), ("r", "restarting"), ("r", "run-end"), ("r", "landed"), ("x", "run-end"))]
        self.assertEqual(["claimed", "restarting", "run-end", "landed"], [r["stage"] for r in cmd_status.run_rows(rows, "r")])  # the latest run starts after the last run-end that is no restart
        self.assertEqual(2, len(cmd_status.run_rows(rows[:2], "r")))  # a last row never starts a run

    def test_a_run_record_that_only_keeps_a_finishing_run_reads_as_running_while_its_process_lives(self):  # #3327
        record = run_lock.path("o/r")
        record.parent.mkdir(parents=True, exist_ok=True)
        now = time.time()
        for pid, live in ((os.getpid(), True), (2 ** 22 + 1, False)):
            record.write_text(json.dumps({"finishing": {"pid": pid, "building": [57], "stories": [56, 57, 58]}}))
            self.assertEqual(live, bool(cmd_status.live_run("o/r", now)))
            [entry] = [e for e in cmd_status.run_entries(now, [], {}, {})] if live else [None]
            if live:
                self.assertEqual(("building", ["#57"]), (entry["state"], entry["stories"]))
            else:
                self.assertEqual([], cmd_status.run_entries(now, [], {}, {}))
        record.write_text(json.dumps({"finishing": {"pid": os.getpid(), "building": [57], "stories": [57]}}))
        claim = {"o/r#57": {"at": now}}
        lines = cmd_status.activity(now, claim, [], True, None, cmd_status.run_holders(claim, "o/r", now), "o/r")
        self.assertFalse(any("nothing is building" in line for line in lines))
        waited = []
        with mock.patch.object(cmd_status, "run_log", return_value=[]), mock.patch.object(cmd_status, "runner_alive", return_value=False), \
                mock.patch("lib.drain_io.resolve_repo", return_value=Path("/x/r")), mock.patch("lib.cmd_drain.slug_of", return_value="o/r"):
            cmd_status.command_watch(["r", "--until-exit"], sleep=lambda _s: (waited.append(1), record.unlink(missing_ok=True)), out=lambda l: self.assertFalse(record.exists()))
        self.assertTrue(waited)

    def test_a_days_spend_never_goes_down_when_rows_roll_away(self):  # #3240
        row = {"story": "story-1", "round": 1, "cost_usd": 2.0, "input": 10, "output": 0, "cache_read": 0, "cache_write": 0, "slug": "o/r"}
        now = time.time()
        first = cmd_status.day_spend([row], now)
        self.assertEqual(first, cmd_status.day_spend([], now))

    def test_an_unknown_repo_and_a_watch_without_until_exit_print_usage(self):
        self.assertEqual(1, self.where(["nope"])[0])
        lines = []
        self.assertEqual(1, cmd_status.command_watch(["r"], out=lines.append))
        self.assertIn("--until-exit", lines[0])


    def test_watch_shows_only_the_named_repos_stop_and_landings(self):  # #2477
        log = [queue(["x"], slug="o/a", hhmm="08:00"), queue(["y"], slug="o/b", hhmm="08:00"), stage("story-5", "landed", "09:00", repo="a"),
               stage("story-7", "landed", "09:10", repo="b"), stage("story-8", "landed", "09:20", repo="b"), stage("story-9", "landed", "09:30", repo="b"),
               {**stage("story-7", "stopped", "09:40", repo="b"), "stop": "usage limit"}]
        now = datetime(2026, 11, 22, 10, 0, tzinfo=timezone.utc).timestamp()
        for slug, landed, warned in (("o/a", ["#5 in a"], False), ("o/b", ["#9 in b", "#8 in b", "#7 in b"], True)):
            with self.subTest(slug=slug):
                text = "\n".join(cmd_status.activity(now, {}, log, False, None, {}, slug))
                self.assertEqual(landed, [line.split(" at ")[0].split(": ")[-1] for line in text.split("\n") if "landed" in line.lower()])
                self.assertEqual(warned, "the last run on story-7 stopped with usage limit" in text)
                self.assertNotRegex(text, r"#\d+ in %s\b" % ("b" if slug == "o/a" else "a"))

        def reads_for(stories: int) -> int:  # the landed list reads the log a fixed number of times, however many stories landed
            counted = []

            class Counted(list):
                def __iter__(self):
                    counted.append(1)
                    return super().__iter__()
            rows = Counted(row for n in range(stories) for row in (stage(f"story-{n}", "claimed", "09:00"), stage(f"story-{n}", "landed", "09:10")))
            self.assertEqual(stories, len(cmd_status.landings(rows)))
            return len(counted)
        self.assertEqual(reads_for(20), reads_for(200))

    def test_status_names_each_holders_share_of_the_last_hours_turns_and_the_longest_wait(self):  # #2585
        now = time.time()
        rows = [{"check": "validation", "at": failure_log.stamp(now - ago), "holder": h, "seconds": s, "waited": w}
                for ago, h, s, w in ((1800, "builder", 60, 5), (1200, "landing", 180, 90), (600, "builder", 60, 0), (7200, "drain", 999, 999))]
        (failure_log.home_path() / "run-log.jsonl").write_text("".join(json.dumps(row) + "\n" for row in rows))
        _, lines = self.where(["r"])
        self.assertIn("Validation turns, the last hour: landing 60%, builder 40% of the held seconds. Longest wait 90 seconds.", lines)

    def test_a_run_with_a_cap_shows_its_repos_spend_and_cap(self):  # #3380
        now = time.time()
        plan = {"building": ["o/app"], "queued": ["o/web", "o/api"], "limit": 1, "cause": "memory pressure was high"}
        record = {"repos": [{"slug": "o/app"}, {"slug": "o/web"}], "spent": 18.07, "cap": 20.0, "until": now + 3600, "plan": plan}
        lines = []
        with mock.patch.object(cmd_status, "claims", return_value={}), \
                mock.patch.object(cmd_status, "run_holders", return_value={}), mock.patch.object(cmd_status, "next_ready", return_value=None), \
                mock.patch.object(cmd_status, "problem_line", return_value=""), \
                mock.patch.object(cmd_status.owner_queue, "open_items", return_value=[]), \
                mock.patch("lib.cmd_headsdown.active", return_value=record), \
                mock.patch("lib.drain_io.resolve_repo", return_value=None), \
                mock.patch("lib.cmd_drain.slug_of", return_value=""):
            code = cmd_status.command_where([], out=lines.append, alive=lambda: True)
        self.assertEqual(0, code)
        run_line_text = "\n".join(lines)
        self.assertIn("Heads down: o/app, o/web, spent $18.07, $20.00 cap, until", run_line_text)
        self.assertIn("Building o/app; 2 queued: o/web, o/api; 1 builder at once because memory pressure was high.", run_line_text)

    def test_a_run_with_no_cap_shows_no_spending_cap(self):  # #3380
        record = {"repos": [{"slug": "o/repo"}], "spent": 5.5, "cap": None, "until": None}
        lines = []
        with mock.patch.object(cmd_status, "claims", return_value={}), \
                mock.patch.object(cmd_status, "run_holders", return_value={}), mock.patch.object(cmd_status, "next_ready", return_value=None), \
                mock.patch.object(cmd_status, "problem_line", return_value=""), \
                mock.patch.object(cmd_status.owner_queue, "open_items", return_value=[]), \
                mock.patch("lib.cmd_headsdown.active", return_value=record), \
                mock.patch("lib.drain_io.resolve_repo", return_value=None), \
                mock.patch("lib.cmd_drain.slug_of", return_value=""):
            code = cmd_status.command_where([], out=lines.append, alive=lambda: True)
        self.assertEqual(0, code)
        run_line_text = "\n".join(lines)
        self.assertIn("Heads down: o/repo, spent $5.50, no spending cap, no end time", run_line_text)

    def test_no_run_line_when_no_run_is_in_progress(self):  # #3380
        lines = []
        with mock.patch.object(cmd_status, "claims", return_value={}), \
                mock.patch.object(cmd_status, "run_holders", return_value={}), mock.patch.object(cmd_status, "next_ready", return_value=None), \
                mock.patch.object(cmd_status, "problem_line", return_value=""), \
                mock.patch.object(cmd_status.owner_queue, "open_items", return_value=[]), \
                mock.patch("lib.cmd_headsdown.active", return_value={}), \
                mock.patch("lib.drain_io.resolve_repo", return_value=None), \
                mock.patch("lib.cmd_drain.slug_of", return_value=""):
            code = cmd_status.command_where([], out=lines.append, alive=lambda: True)
        self.assertEqual(0, code)
        run_line_text = "\n".join(lines)
        self.assertNotIn("Heads down:", run_line_text)

    def test_the_banner_leads_with_the_state(self):
        now = 10000.0
        for building, lead, first in (([("Fix the drain heartbeat now please", now - 3000, now - 60)], "", "Running long: Fix the drain heartbeat now, 50 minutes."),
                                      ([("Fix the drain", now - 600, now - cmd_status.STALL_MINUTES * 60)], "", "Stuck: Fix the drain,"),
                                      ([("Fix the drain", now - 600, now - 60)], "Needs you: sign", "Needs you: sign Run"),
                                      ([], "", "Working, nothing needs you.")):
            with self.subTest(first):
                self.assertTrue(cmd_status.banner(now, now - 600, (1, 2, 3), building, lead).startswith(first))


class TestRunReport(unittest.TestCase):  # #1662
    START = datetime(2026, 11, 22, 10, tzinfo=timezone.utc).timestamp()

    def record(self, **extra) -> dict:
        repos = [{"slug": f"o/{n}", "name": n, "path": f"/x/{n}", "why": "", "landed": 0} for n in ("a", "b")]
        return {"start": self.START, "ended": self.START + 3600, "why": "Every repo is done.", "goal": "", "cap": 100.0, "spent": 2.5,
                "partial": False, "cap_reached": False, "repos": repos, **extra}

    def log(self) -> list[dict]:
        a = {"repo": "a"}
        return [
            {**stage("story-1", "claimed", "09:10", **a)}, {**stage("story-1", "landed", "09:20", **a)},  # before the run
            {**stage("story-5", "claimed", "10:01", **a)}, {**stage("story-5", "building", "10:01", **a)},
            {"story": "story-5", "round": 1, "slug": "o/a", "cost_usd": 2.5, "input": 10, "output": 20, "cache_read": 70, "cache_write": 0, "at": "2026-11-22T10:05:00Z"},
            stage("story-5", "validating", "10:06", 300, **a), stage("story-5", "landed", "10:09", 60, **a),
            stage("story-7", "claimed", "10:10", **a),
            {**stage("story-7", "stopped", "10:20", **a),  # the stop reason is past 160 characters
             "reason": "failed validation, " * 10 + "stop reason max_turns after 3 resumes."},
            {**stage("story-8", "landed", "10:25", **a), "runner": "thread"},  # a chat build is not the run's work
            {**stage("run-a", "run-end", "10:30", **a), "slug": "o/a", "skipped": {"9": "it is owner-gated", "12": "it needs Status Ready (it is Backlog)"}},
            {**stage("story-5", "landed", "10:40", repo="b"), "slug": "o/b"}]

    def boards(self) -> dict:
        def card(n, title, held="", blocked=()):
            return {"number": n, "title": title, "body": "", "labels": [], "held": held, "blocked_by": list(blocked)}
        return {"o/a": ([card(7, "Seven"), card(9, "Nine", "it is owner-gated"), card(10, "Ten", "it is blocked by open #9", [9]), card(11, "Eleven"),
                         card(12, "Twelve")], ""),
                "o/b": ([], "")}

    def report(self, record=None, log=None, boards=None, queued=None, changes=None) -> str:
        return cmd_status.build_report(record or self.record(), self.log() if log is None else log, boards or self.boards(),
                                       [] if queued is None else queued, [] if changes is None else changes)

    def test_the_owner_queue_groups_by_kind_in_a_section_under_4000_bytes_and_a_short_queue_lists_each_item(self):  # #2593
        story = [{"id": n, "step": f"After-landing step pending for story #{n}: read it in the story", "created": f"2026-12-01T09:{n:02}:00"} for n in range(1, 14)]
        kinds = [{"id": 100 + 2 * n + i, "step": f"Check area {n}: decide the next step", "created": "2026-12-02T09:00:00"} for n in range(60) for i in range(2)]
        section = self.report(queued=story + kinds).split("## Where we need you")[1].split("## What is still open")[0]
        self.assertLess(len(section.encode()), 4000)
        self.assertIn("the oldest #1 from 2026-12-01: After-landing step pending for story #1: "
                      "read it in the story.", section)
        self.assertTrue(section.rstrip().endswith(cmd_status.QUEUE_POINTER))
        self.assertIn("- Question 1: Pick a price. Recommendation: unknown.", self.report(queued=[{"id": 1, "step": "Pick a price"}]))
        for kind, named in (("settle", " in o/a"), ("policy-stop", "")):
            asked = [{"id": 1, "step": "Pick a price", "story": 5, "key": f"{kind}:o/a#5"}]
            self.assertIn(f"Waits on it: story #5{named}.", self.report(queued=asked))

    def test_speed_and_cost_adds_a_line_per_model_largest_cost_first(self):
        calls = [{"story": "story-5", "round": 2, "kind": "build", "model": "haiku", "slug": "o/a",
                  "cost_usd": 0.5, "output": 100, "at": "2026-11-22T10:12:00Z"},
                 {"story": "story-5", "round": 3, "kind": "build", "model": "sonnet", "slug": "o/a",
                  "cost_usd": 3.0, "output": 200, "at": "2026-11-22T10:13:00Z"},
                 {"story": "story-5-review", "round": 1, "kind": "read", "model": "haiku",
                  "slug": "o/a", "cost_usd": 0.1, "output": 10, "at": "2026-11-22T10:14:00Z"},
                 {"story": "run-a", "round": 1, "kind": "overhead", "model": "haiku", "slug": "o/a",
                  "cost_usd": None, "output": 5, "at": "2026-11-22T10:15:00Z"}]
        text = self.report(log=self.log() + calls)
        self.assertIn("- Model sonnet: build 1, read 0, overhead 0 calls, output 200 tokens", text)
        self.assertIn("- Model haiku: build 1, read 1, overhead 1 calls, output 115 tokens", text)
        self.assertIn("cost $3.00", text)
        self.assertIn("cost $0.60", text)
        self.assertIn("unknown for 1 of 3 calls.", text)
        self.assertLess(text.index("- Model sonnet"), text.index("- Model haiku"))
        self.assertNotIn("- Model", self.report())

    def test_it_is_narrow_and_holds_no_secret_or_email_address(self):
        self.assertIn("stop reason max_turns after 3 resumes.", self.report())
        address = "someone" + chr(64) + "example.com"
        secret = "gh" + "p_" + "a1" * 18
        boards = self.boards()
        boards["o/a"][0][0]["title"] = f"Mail {address} today"
        boards["o/a"][0][1]["title"] = "x" * 50 + " " + secret
        record = self.record(goal="password: hunter2")
        text = self.report(record, boards=boards, queued=[{"id": 1, "step": f"Use {secret}", "after": "token=abc123"}], changes=[f"links: {address}"])
        for leaked in (address, secret, secret[:12], "hunter2", "abc123"):
            self.assertNotIn(leaked, text)
        self.assertIn("(email left out)", text)
        self.assertNotIn("|", text)
        self.enterContext(mock.patch.object(cmd_status, "OC_ROOT", temp_dir(self)))  # #1863: no pattern file withholds the values and the report still finishes
        self.assertNotIn(address, self.report(record, boards=boards, changes=[f"links: {address}"]))

    def test_the_totals_are_whole_when_every_session_recorded_and_keep_awake_shows_time_only(self):
        sessions = {"time": [60.0], "tokens": [100], "dollars": [0.5]}
        parts = {key: dict(sessions) for key in ("chats", "builders", "readers", "overhead")}
        parts["keep-awake"] = {"time": [3600.0], "tokens": [], "dollars": []}
        lines = figures.split_lines(parts, "")
        self.assertIn("- All parts: time 4 minutes, tokens 400 tokens, dollars $2.00.", lines)
        self.assertEqual(["- Keep-awake: time 60 minutes."], [l for l in lines if l.startswith("- Keep-awake")])
        self.assertNotIn("partial", "\n".join(lines))
        self.assertNotIn("unknown", "\n".join(lines))

    def test_the_board_read_marks_why_each_story_is_held_and_leaves_epics_out(self):
        issues = [{"number": 1, "body": "Work type: Epic", "labels": [{"name": "epic"}]},
                  {"number": 2, "body": "", "labels": [{"name": "owner-action"}], "author_association": "OWNER"},
                  {"number": 3, "body": "Blocked by: #2", "labels": [], "author_association": "OWNER", "status": "Ready", "size": "S"}]
        repo = {"slug": "o/a", "path": "/x/a"}
        with mock.patch.object(cmd_drain.Io, "list_open", return_value=issues), mock.patch.object(drain_io, "skip_reason", side_effect=[("other", "it is owner-gated"), ("", "")]):
            found, why = cmd_status.board_open(repo)
        self.assertEqual([(2, [], "it is owner-gated"), (3, [2], "it is blocked by open #2")], [(i["number"], i["blocked_by"], i["held"]) for i in found])
        with mock.patch.object(cmd_drain.Io, "list_open", return_value=None):
            self.assertEqual((None, "the board or the issues did not answer"), cmd_status.board_open(repo))


class TestReportDays(HomeCase):
    DAY = "2026-12-07"

    def rows(self):
        stopped = {**stage("story-9", "stopped", "12:00", repo="a"), "reason": "no words a pattern reads", "code": "usage-limit",
                   "at": f"{self.DAY}T12:00:00Z"}
        validated = {"check": "validation", "at": f"{self.DAY}T11:00:00Z", "seconds": 300,
                    "waited": 20}
        return [{"story": "story-5", "round": 1, "kind": "build", "model": "sonnet", "slug": "o/a", "stop": "max_turns",
                 "cost_usd": 1.5, "output": 100, "at": f"{self.DAY}T10:00:00Z"},
                validated, stopped]

    def total(self):
        parts = {"builders": {"time": [3600.0], "tokens": [500], "dollars": [1.5]},
                 "chats": {"time": [], "tokens": [200], "dollars": [0.1]}}
        return [{"total": parts, "repos": {}, "chats": ""}]

    def test_a_missing_source_is_unknown_and_a_known_figure_outlives_a_later_blank_read(self):
        self.enterContext(mock.patch.object(report_days.local_config, "zone",
                                            return_value=timezone.utc))
        self.enterContext(mock.patch.object(figures, "window_split",
                                            return_value=self.total()))
        self.enterContext(mock.patch.object(report_days, "_gh_count", return_value=None))
        saved = report_days.save_day(self.DAY, rows=self.rows())  # gh cannot answer yet
        self.assertIsNone(saved["completed"])
        self.assertEqual(500, saved["builder_tokens"])
        self.assertEqual(1.0, saved["active_hours"])
        self.assertEqual({"sonnet": 100}, saved["model_tokens"])
        self.assertEqual({"usage limit": 1}, saved["stops"])
        self.assertEqual((1, 1), (saved["builder_calls"], saved["turn_limit_calls"]))
        self.assertEqual(1.5, saved["cost"])
        with mock.patch.object(report_days, "_gh_count", side_effect=[5, 3, 1]):
            report_days.save_day(self.DAY, rows=self.rows())  # gh now answers
        grown = self.rows() + [{**self.rows()[2], "story": "story-10"}]  # a second stop that day
        saved = report_days.save_day(self.DAY, rows=grown)
        self.assertEqual({"usage limit": 2}, saved["stops"])
        saved = report_days.save_day(self.DAY, rows=[])  # sources are gone; nothing is lost
        self.assertEqual(5, saved["completed"])
        self.assertEqual(500, saved["builder_tokens"])
        self.assertEqual({"usage limit": 2}, saved["stops"])  # not replaced by the smaller count
        self.assertEqual(1, saved["builder_calls"])

    def test_builder_efficiency_line_gives_tokens_per_story_and_the_turn_limit_share_or_says_why_not(self):
        busy = {"completed": 20, "builder_tokens": 60_000_000, "builder_calls": 100, "turn_limit_calls": 30}
        self.assertIn("- Builder efficiency: 3.0 million tokens per completed story; turn-limit share: 30 percent of 100 builder calls.",
                      report_days.day_lines(busy))
        none = {**busy, "completed": 0, "builder_tokens": 0}
        self.assertIn("- Builder efficiency: no completed story; turn-limit share: 30 percent of 100 builder calls.",
                      report_days.day_lines(none))
        before_counts = {"completed": 20, "builder_tokens": 60_000_000}  # saved before the call counts existed
        self.assertIn("- Builder efficiency: 3.0 million tokens per completed story; turn-limit share: unknown.",
                      report_days.day_lines(before_counts))

    def test_printed_lines_reuse_the_heads_down_reports_words_and_say_unknown_when_missing(self):
        record = {"completed": 5, "added": 3, "not_planned": None, "builder_tokens": 500_000,
                  "chat_tokens": 200_000, "model_tokens": {"sonnet": 100}, "active_hours": 1.0,
                  "validation_seconds": 300, "validation_wait_seconds": 20,
                  "stops": {"usage limit": 1}, "cost": 1.5}
        text = "\n".join(report_days.day_lines(record))
        self.assertIn(figures.token_words(500_000), text)
        self.assertIn(figures.PRICE_NOTE, text)
        self.assertIn("usage limit 1", text)
        self.assertIn("not_planned unknown", text)
        self.assertEqual(["- No record is saved for this day."], report_days.day_lines(None))

    def test_command_report_opens_with_todays_split_and_catches_up_only_the_unsaved_day_and_rejects_bad_usage(self):
        self.assertEqual(1, report_days.command_report(["--days", "0"]))
        self.assertEqual(1, report_days.command_report(["bad"]))
        now = 1_765_000_000.0
        days = [figures.day(now - 86400 * n) for n in (1, 2, 3)]
        known = {"completed": 9, "added": 1, "not_planned": 0}
        report_days.failure_log.write_private(report_days.path(), json.dumps({days[0]: {**known, "saved_at": now}, days[1]: {**known, "saved_at": now - 86400 * 2}, days[2]: {**known, "added": None, "saved_at": now}}))
        at = datetime.fromtimestamp(now - 1, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")  # a round of today, a dollar cost of 2.00
        (report_days.failure_log.home() / "run-log.jsonl").write_text(json.dumps({"story": "story-1", "round": 1, "cost_usd": 2.0, "at": at}) + "\n")
        out = io.StringIO()
        with mock.patch.object(report_days, "time", mock.Mock(time=lambda: now)), \
                mock.patch.object(report_days, "save_day", return_value={}) as save, \
                mock.patch.object(report_days.usage_sessions, "day_spend", return_value=({"sessions": {"chat": 0.5}}, False)), \
                contextlib.redirect_stdout(out):
            self.assertEqual(0, report_days.command_report(["--days", "3"]))
        self.assertEqual("Today: drain $2.00, chats $0.50, total $2.50 (API-price dollars).", out.getvalue().splitlines()[2])
        self.assertEqual([mock.call(days[1]), mock.call(days[2])], save.call_args_list)  # the day saved before it ended and the one saved while GitHub was unreadable
