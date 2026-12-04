"""`olivercode status` usage report: tokens and cost, the rises, the tasks' rises and the releases."""

import json
import os
import subprocess
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))  # so `-m unittest tests.test_status_usage` finds _support
from _support import NOW, REPO_ROOT, digest_text, git, git_env, issue, only_this_checkout, queue, reply, scheduled_runs, scratch_repo, stage, temp_dir, write_log

sys.path.insert(0, str(REPO_ROOT / "scripts"))
from lib import cmd_status  # noqa: E402


class TestUsageReport(unittest.TestCase):
    """`status usage` (#1608): two periods and two commits from the kept run log, the failure log and the transcripts on this computer."""

    def setUp(self):
        self.home = temp_dir(self)
        self.projects = temp_dir(self)
        self.enterContext(mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(self.home), "OLIVERCODE_FAILURE_LOG": str(self.home / "failures.log")}))
        self.oc = scratch_repo(temp_dir(self) / "OliverCode")  # a checkout with no origin/main, so no release can be told (#1624)
        self.enterContext(mock.patch.object(cmd_status, "OC_ROOT", self.oc))

    def write(self, name: str, rows: list[dict]):
        write_log(self.home, rows, name)

    SIZE = {"test_added": 20, "test_removed": 5, "other_added": 20, "other_removed": 5}

    def story(self, n: int, day: int, commit: str, repo: str = "r", cost: float | None = 0.5, again: bool = False, size: dict | None = None) -> list[dict]:
        def row(name: str, minute: int, seconds: int = 0, **extra):
            return {"commit": commit, "story": f"story-{n}", "repo": repo, "stage": name, "at": f"2026-11-{day:02d}T10:{minute:02d}:00Z", "seconds": seconds, **extra}

        def session(suffix: str, minute: int):
            return {"commit": commit, "story": f"story-{n}{suffix}", "round": 1, "input": 10, "output": 20, "cache_read": 60, "cache_write": 30,
                    "cost_usd": cost, "at": f"2026-11-{day:02d}T10:{minute:02d}:00Z"}

        retry = [row("validating", 5, 240), row("building", 6, 60)] if again else []
        return [row("claimed", 0), row("building", 0), session("", 4), *retry, row("validating", 7, 120), session("-review", 8), row("landing", 9, 60),
                row("landed", 10, 30, **(size or {}))]

    def transcript(self, name: str, *messages, model: str | None = None, summaries: tuple = ()):
        folder = self.projects / "secret-client-folder"
        folder.mkdir(exist_ok=True)
        lines = [json.dumps({"type": "assistant", "timestamp": at, "message": {"id": mid, "content": "private words", "usage": {"input_tokens": n}, **({"model": model} if model else {})}})
                 for mid, at, n in messages]
        lines += [json.dumps({"type": "system", "subtype": "compact_boundary", "timestamp": at}) for at in summaries]  # a summary in place of older messages (#1817)
        (folder / f"{name}.jsonl").write_text("\n".join(lines), encoding="utf-8")

    def report(self, days: int = 7):
        out = []
        code = cmd_status.usage_report(days, now=NOW.timestamp(), out=out.append, projects=self.projects)
        return code, "\n".join(out)

    def full(self):
        """Rows from 1 Nov, so both periods of 7 days (8 to 15 Nov and 15 to 22 Nov) are covered."""
        self.write("backups/run-log.jsonl.5", self.story(1, 1, "aaaaaaaa11"))
        self.write("run-log.jsonl.1", self.story(2, 10, "aaaaaaaa11", again=True))
        stop = {"commit": "bbbbbbbb22", "story": "story-4", "repo": "r", "at": "2026-11-20T11:00:00Z", "stage": "stopped"}
        self.write("run-log.jsonl", self.story(3, 20, "bbbbbbbb22", size=self.SIZE) + [{**stop, "reason": "Landing refused: weakened-test"},
                                                                       {**stop, "reason": "Drain blocked: Landing failed: again"},
                                                                       {"check": "daily", "commit": "cccccccc33", "at": "2026-11-20T12:00:00Z"}])
        (self.home / "failures.log").write_text("".join(f"{at}\t{repo}\t{gate}\twhy\n" for at, repo, gate in (
            ("2026-11-01T00:00:00Z", "r", "Secrets"), ("2026-11-10T00:00:00Z", "r", "PII"), ("2026-11-20T00:00:00Z", "r-3", "Commit message"),
            ("2026-11-20T00:00:00Z", "r", "gh_guard"), ("2026-11-20T00:00:00Z", "r", "maintain"))), encoding="utf-8")

    def test_each_period_prints_each_repo_its_figures_stops_and_gate_blocks(self):
        self.full()
        code, text = self.report()
        current, previous = text.split("Current period")[1].split("Previous period")[:2]
        self.assertEqual(0, code)
        for want in ("  r:", "Stories landed: 1.", "Sessions per story: 1.0 build and 1.0 review, over 1. Passed first time: 100% of 1.",
                     "Median minutes: building 2.0, validating 1.0, landing 0.5.",
                     "Tokens: input 20, output 40, cache read 120, cache write 60. Cache read share of input: 60%.",
                     "Reported cost: $1.00 (API-price equivalent, not billed), from 2 of 2 sessions.", "Stops by reason: landing refused: weakened-test 1.",
                     "Commit gate blocks by gate: Commit message 1.",
                     "Per 100 changed lines: 7.0 work minutes. Reported cost (API-price equivalent, not billed): $2.00. Stories counted: 1.\n",
                     "Changed lines per story, the average: test files 20.0 added and 5.0 removed, other files 20.0 added and 5.0 removed."):
            self.assertIn(want, current)
        self.assertNotIn("r-3", text)
        for want in ("Passed first time: 0% of 1.", "Median minutes: building 6.0, validating 2.0, landing 0.5.", "Stops by reason: none recorded.",
                     "Commit gate blocks by gate: PII 1.", "Per 100 changed lines: unknown, no changed line is counted. "
                     "Left out, with no changed lines recorded or claimed before the kept rows: 1."):
            self.assertIn(want, previous)
        unpriced = self.story(5, 20, "", size={**self.SIZE, "test_added": 70})
        unpriced[2]["cost_usd"] = None  # #1761: one session of a counted story reports no cost
        stories = cmd_status.usage_stories(cmd_status.tag_repos(self.story(3, 20, "", size=self.SIZE) + unpriced + self.story(6, 20, "")))
        self.assertEqual(["Per 100 changed lines: 4.7 work minutes. Reported cost (API-price equivalent, not billed): $1.00 (partial). Stories counted: 2. "
                          "Left out, with no changed lines recorded or claimed before the kept rows: 1.",
                          "Changed lines per story, the average: test files 45.0 added and 5.0 removed, other files 20.0 added and 5.0 removed."],
                         cmd_status.line_figures(stories))

    def blocks(self, *lines):
        (self.home / "failures.log").write_text("".join(f"{at}\t{folder}\t{gate}\twhy\n" for at, folder, gate in lines), encoding="utf-8")

    def two_folders(self):
        """Rows of one repo from its main checkout folder and its drain folder, with its origin named by one queue row and by a cost row with no folder (#1623)."""
        queue = {"story": "run-oc-drain", "repo": "oc-drain", "slug": "acme/widgets", "stage": "queue", "commit": "aaaaaaaa11", "at": "2026-11-20T09:00:00Z"}
        cost = {"story": "story-6", "slug": "acme/widgets", "round": 1, "input": 5, "output": 0, "commit": "aaaaaaaa11", "at": "2026-11-20T10:30:00Z"}
        self.write("run-log.jsonl", [*self.story(1, 1, "", "widgets"), queue, *self.story(5, 20, "aaaaaaaa11", "widgets"),
                                     *self.story(6, 20, "aaaaaaaa11", "oc-drain"), cost])

    def test_a_repos_main_checkout_and_drain_folder_share_the_heading_of_its_origins_name_and_no_row_is_rewritten(self):
        self.two_folders()
        before = (self.home / "run-log.jsonl").read_bytes()
        text = self.report()[1]
        current, releases = text.split("Current period")[1].split("Previous period")[0], text.split("Releases,")[1].split("All Claude Code")[0]
        self.assertEqual(1, current.count("widgets:"))
        self.assertIn("Stories landed: 2.", current)
        self.assertIn("Tokens: input 45, output 80", current)
        self.assertEqual(1, releases.count("widgets:"))
        self.assertIn("Stories landed: 3.", releases)  # every kept row counts, the 1 Nov story too
        self.assertIn("Tokens: input 65, output 120", releases)
        self.assertNotIn("oc-drain", text)
        self.assertEqual(before, (self.home / "run-log.jsonl").read_bytes())

    def test_gate_blocks_in_a_repos_folders_and_their_worktrees_count_under_its_heading(self):
        self.two_folders()
        self.blocks(("2026-11-01T00:00:00Z", "x", "PII"), *(("2026-11-20T00:00:00Z", folder, "Secrets") for folder in
                    ("widgets", "widgets-12", "widgets-base-ab_12xyz", "oc-drain", "oc-drain-7", "oc-drain-base-q0w9e8r7")))
        current = self.report()[1].split("Current period")[1].split("Previous period")[0]
        self.assertEqual(1, current.count("widgets:"))
        self.assertIn("Commit gate blocks by gate: Secrets 6.", current)
        self.assertNotIn("Other folders", current)

    def test_other_folders_print_one_block_a_period_with_their_count_and_gates_and_no_name(self):
        self.two_folders()
        before = [("2026-11-10T00:00:00Z", "elsewhere", "PII")]
        now = [("2026-11-20T00:00:00Z", folder, gate) for folder, gate in
               (("scratch-one", "PII"), ("scratch-one", "Secrets"), ("hidden-two-44", "PII"), ("widgets-base-notes", "PII"))]
        self.blocks(("2026-11-01T00:00:00Z", "oldest", "PII"), *before, *now)
        text = self.report()[1]
        current, previous = text.split("Current period")[1].split("Previous period")[:2]
        previous = previous.split("Releases,")[0]
        for part, count, gates in ((current, 3, "PII 3, Secrets 1"), (previous, 1, "PII 1")):
            self.assertEqual(1, part.count("Other folders"))
            self.assertIn(f"  Other folders, {count}:\n    Commit gate blocks by gate: {gates}.", part)
        for name in ("elsewhere", "oldest", "scratch-one", "hidden-two", "widgets-base-notes"):
            self.assertNotIn(name, text)

    def test_all_sessions_count_each_message_once_beside_the_runner_and_print_no_text_or_name(self):
        self.full()
        self.transcript("old", ("a", "2026-11-01T00:00:00Z", 999))
        self.transcript("one", ("b", "2026-11-20T00:00:00Z", 100), ("b", "2026-11-20T00:00:01Z", 100), ("c", "2026-11-10T00:00:00Z", 7))
        self.transcript("resumed", ("b", "2026-11-20T00:00:00Z", 100), ("d", "2026-11-21T00:00:00Z", 1))
        text = self.report()[1]
        chat = text.split("All Claude Code sessions on this computer")[1]
        self.assertIn("Current period, all sessions: input 101, output 0", chat)
        self.assertIn("Current period, runner: input 20, output 40", chat)
        self.assertIn("Previous period, all sessions: input 7, ", chat)
        self.assertIn("Current period, chat steps: 2, cost per step unknown, no reply names a model with a price, and 0 summaries.", chat)
        self.assertIn("Previous period, chat steps: 1, cost per step unknown, no reply names a model with a price, and 0 summaries.", chat)
        for private in ("private words", "secret-client-folder", "resumed.jsonl"):
            self.assertNotIn(private, text)

    def test_chat_steps_average_the_price_of_the_priced_replies_count_summaries_and_leave_builders_out(self):  # #1817
        self.write("run-log.jsonl", [{"story": "story-1", "repo": "r", "round": 1, "input": 5, "output": 0, "at": "2026-11-10T10:05:00Z", "session": "built"}])
        self.transcript("priced", ("x", "2026-11-20T00:00:00Z", 1_000_000), model="claude-sonnet-5-5", summaries=("2026-11-20T00:00:05Z",))
        self.transcript("unpriced", ("y", "2026-11-21T00:00:00Z", 1000))
        self.transcript("built", ("z", "2026-11-10T00:00:00Z", 1_000_000), model="claude-sonnet-5-5", summaries=("2026-11-10T00:00:05Z",))
        text = self.report()[1]
        self.assertIn("Current period, chat steps: 2, cost per step $2.00 (API-price equivalent, not billed, partial: 1 of 2 steps have no price), "
                      "and 1 summary.", text)
        self.assertRegex(text, r"Previous period, chat steps[^:\n]*: 0, cost per step unknown, no chat reply is recorded, and 0 summaries\.")  # the note names the start

    def test_a_gap_reads_unknown_with_the_first_date_covered_and_never_zero(self):
        self.write("run-log.jsonl", self.story(3, 20, "", cost=None))
        self.transcript("one", ("b", "2026-11-20T00:00:00Z", 100))
        code, text = self.report()
        self.assertEqual(0, code)
        for want in ("Run log: kept from 2026-11-20.", "The run log covers this period from 2026-11-20 only.",
                     "Run-log figures: unknown. The run log starts on 2026-11-20.", "Reported cost: unknown, no session reports one.",
                     "Commit gate blocks by gate: unknown, because no failure log is kept.", "Release unknown:", "unknown, because this checkout has no origin/main.",
                     "Previous period, all sessions: unknown. The transcript history starts on 2026-11-19.",
                     "Previous period, runner: unknown. The run log starts on 2026-11-20."):
            self.assertIn(want, text)
        self.assertNotRegex(text, r"\$0\.00|: 0[.,]| 0 build")

    def test_gate_blocks_in_the_cut_copies_and_the_live_log_count_once_from_the_oldest_kept_line(self):
        self.full()
        (self.home / "backups").mkdir(exist_ok=True)
        (self.home / "backups" / "failures.log.10").write_text("2026-10-05T00:00:00Z\tr\tSecrets\twhy\n")
        (self.home / "backups" / "failures.log.9").write_text("2026-10-01T00:00:00Z\tr\tPII\twhy\n")
        blocks, first = cmd_status.gate_blocks()
        self.assertEqual(5, len(blocks))
        self.assertEqual(cmd_status._epoch("2026-10-01T00:00:00Z"), first)

    def test_a_cut_copy_that_cannot_be_read_makes_the_gate_figures_unknown_and_exits_1(self):
        self.full()
        (self.home / "backups").mkdir(exist_ok=True)
        (self.home / "backups" / "failures.log.1").mkdir()
        code, text = self.report()
        self.assertEqual(1, code)
        self.assertIn("Commit gate blocks by gate: unknown, because the failure log could not be read", text)

    def test_chat_rows_that_name_no_session_are_in_no_token_total_and_read_unknown(self):
        """#1621: the older rows of one session summed the same messages, so only a row that names its session is counted. No row is rewritten."""
        def chat(n: int, runner: str, **extra):
            return {"story": f"story-{n}", "repo": "r", "runner": runner, "round": 1, "input": 5000, "output": 0, "at": "2026-11-20T10:05:00Z", **extra}

        def stamp_row(n: int, name: str):
            return {"story": f"story-{n}", "repo": "r", "stage": name, "runner": "thread", "size": "S", "at": "2026-11-20T10:06:00Z"}

        old = [stamp_row(7, "claimed"), chat(7, "thread"), chat(7, "subagent"), stamp_row(7, "landed")]
        self.write("run-log.jsonl", old)
        before = (self.home / "run-log.jsonl").read_bytes()
        text = self.report()[1]
        self.assertIn("Tokens: unknown, no session usage is recorded. Unknown for 2 of 2 sessions.", text)
        self.assertNotIn("5,000", text)
        self.assertEqual(0, cmd_status.landings(old)[0]["tokens"])
        self.assertIn("not recorded", cmd_status.tokens_per_story([dict(issue("2026-11-01", "2026-11-20"), number=7)], old))
        self.assertEqual(before, (self.home / "run-log.jsonl").read_bytes())
        new = [stamp_row(8, "claimed"), chat(8, "thread", session="secret-session", input=300), stamp_row(8, "landed")]
        self.write("run-log.jsonl", old + new)
        text = self.report()[1]
        self.assertIn("Tokens: input 300, output 0", text)
        self.assertIn("Unknown for 2 of 3 sessions.", text)
        shown = [text, cmd_status.build_digest("board", old + new, NOW), *cmd_status.activity(NOW.timestamp(), {}, old + new, False, 0, ""),
                 *cmd_status.size_lines(old + new, NOW.timestamp())]
        self.assertNotIn("secret-session", "\n".join(shown))

    def test_no_kept_row_and_no_transcript_read_unknown(self):
        code, text = self.report()
        self.assertEqual(0, code)
        self.assertIn("Run log: unknown, because no row is kept.", text)
        self.assertIn("Current period, all sessions: unknown, because no transcript history is kept.", text)

    def test_a_log_or_transcript_that_cannot_be_read_reads_unknown_and_exits_one(self):
        self.full()
        (self.home / "run-log.jsonl.1").unlink()
        (self.home / "run-log.jsonl.1").mkdir()
        (self.projects / "p").mkdir()
        (self.projects / "p" / "bad.jsonl").symlink_to(self.projects / "p" / "gone")
        code, text = self.report()
        self.assertEqual(1, code)
        self.assertIn("Run-log figures: unknown, because the run log could not be read", text)
        self.assertIn("all sessions: unknown, because 1 transcript files or folders could not be read.", text)
        self.assertIn("Commit gate blocks by gate: Commit message 1.", text)
        self.assertNotIn("Stories landed", text)

    def test_the_report_changes_no_file_and_starts_no_process_or_connection(self):
        self.full()
        self.transcript("one", ("b", "2026-11-20T00:00:00Z", 100))
        os.chmod(self.home / "run-log.jsonl", 0o644)  # any write path through failure_log.home would tighten this

        def snapshot():
            return {str(p): (p.stat().st_mode, p.stat().st_mtime_ns, p.stat().st_size) for root in (self.home, self.projects) for p in [root, *root.rglob("*")]}

        before = snapshot()
        with only_this_checkout(self.oc) as popen:  # the releases read this checkout's git and nothing else (#1624)
            self.assertEqual(0, self.report()[0])
        self.assertTrue(popen.called)
        self.assertEqual(before, snapshot())

    def test_days_is_a_positive_number_and_defaults_to_seven(self):
        with mock.patch.object(cmd_status, "usage_report", return_value=0) as report, mock.patch("builtins.print"):
            self.assertEqual(0, cmd_status.command_status(["usage"]))
            self.assertEqual(0, cmd_status.command_status(["usage", "--days", "30"]))
            for bad in (["--days", "0"], ["--days", "x"], ["--days"], ["--root", "."]):
                self.assertEqual(1, cmd_status.command_status(["usage", *bad]))
        self.assertEqual([mock.call(7), mock.call(30)], report.call_args_list)


class TestRises(unittest.TestCase):  # #1691
    """Stories of one size, and clean test runs, compared with the ones before them, from a temporary OliverCode home."""

    START = datetime(2026, 11, 20, tzinfo=timezone.utc)

    def setUp(self):
        self.home = temp_dir(self)
        self.enterContext(mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(self.home), "OLIVERCODE_FAILURE_LOG": str(self.home / "failures.log")}))
        self.enterContext(mock.patch.object(cmd_status, "OC_ROOT", scratch_repo(temp_dir(self) / "OliverCode")))

    def story(self, n: int, size: str = "S", build: int = 240, check: int = 120, land: int = 60, tokens: int = 1000, again: bool = False,
              unknown: bool = False, reader: bool = False) -> list[dict]:
        """Story N, landed N hours after START."""
        def row(name: str, minute: int, seconds: int = 0, **extra):
            at = self.START + timedelta(hours=n, minutes=minute - 10)
            return {"story": f"story-{n}", "repo": "r", "slug": "o/r", "stage": name, "at": f"{at:%Y-%m-%dT%H:%M:%SZ}", "seconds": seconds, **extra}

        session = {"story": f"story-{n}", "round": 1, "input": 0 if unknown else tokens, "at": row("building", 1)["at"], **({"usage_unknown": True} if unknown else {})}
        retry = [row("validating", 3, build), row("building", 4, check)] if again else []
        review = [{"story": f"story-{n}-review", "slug": "o/r", "review": "pass", "at": row("building", 6)["at"]}] if reader else []
        return [row("claimed", 0, size=size), row("building", 0), session, *retry, row("validating", 5, build), *review, row("landing", 7, check),
                row("landed", 10, land)]

    def keep(self, stories: list[list[dict]], name: str = "run-log.jsonl"):
        write_log(self.home, [r for rows in stories for r in rows], name)

    def changed(self, first: int = 30, total: int = 45, **new) -> list[list[dict]]:
        """TOTAL stories, those from number FIRST on built with NEW."""
        return [self.story(n, **(new if n >= first else {})) for n in range(total)]

    def rises(self) -> list[str]:
        return cmd_status.confirmed_rises(cmd_status.kept_rows())[0]

    def report(self, **kw) -> str:
        out = []
        cmd_status.usage_report(kw.pop("days", 7), now=(self.START + timedelta(hours=48)).timestamp(), out=out.append, projects=self.home / "none", **kw)
        return "\n".join(out)

    def test_a_confirmed_rise_is_named_near_the_top_with_both_medians_the_count_and_the_times_whatever_the_period(self):
        self.keep(self.changed(build=360))
        line = ("r, S stories, building minutes rose: median 6.0 minutes for the newest 15 against 4.0 minutes for the 30 before them, 15 of the 15 above the "
                "earlier median. The 15 landed from 2026-11-21 01:00 EST to 2026-11-21 15:00 EST.")
        for kw in ({}, {"days": 1}, {"hours": 1}):
            text = self.report(**kw)
            self.assertIn(f"from all kept rows:\n  {line}\n", text)
            self.assertLess(text.index(line), text.index("Current period"))
        self.assertEqual([line], self.rises())

    def test_tokens_per_story_and_landing_minutes_are_compared(self):
        self.keep(self.changed(tokens=2000, land=125))
        found = "\n".join(self.rises())
        self.assertIn("tokens per story rose: median 2,000 tokens for the newest 15 against 1,000 tokens", found)
        self.assertIn("landing minutes rose: median 2.1 minutes for the newest 15 against 1.0 minutes", found)

    def test_a_stage_that_grows_under_a_minute_or_under_a_quarter_is_not_named(self):
        self.keep(self.changed(land=110, build=290))  # landing grows 50 seconds, building 50 seconds on 240
        self.assertEqual([], self.rises())
        self.keep(self.changed(build=299))
        self.assertEqual([], self.rises())
        self.keep(self.changed(build=300))
        self.assertEqual(1, len(self.rises()))

    def test_a_fall_in_first_time_passes_is_named_with_both_shares(self):
        self.keep([self.story(n, again=n >= 39) for n in range(45)])
        self.assertIn("r, S stories, first-time passes fell: 60% of the newest 15 against 100% of the 30 before them, 6 of the 15 did not pass first time. "
                      "The 15 landed from ", "\n".join(self.rises()))
        self.keep([self.story(n, again=n >= 43) for n in range(45)])  # a 13-point fall
        self.assertEqual([], self.rises())

    def test_slower_clean_test_runs_of_any_size_are_named_and_an_overlapped_run_is_left_out(self):
        def mixed(**new):
            return [self.story(n, size=("XS", "S", "M")[n % 3], **(new if n >= 30 else {})) for n in range(45)]

        self.keep(mixed(check=155))
        self.assertEqual(["r, test run rose: median 155 seconds for the newest 15 against 120 seconds for the 30 before them, 15 of the 15 above the earlier "
                          "median. The 15 landed from 2026-11-21 00:57 EST to 2026-11-21 14:57 EST."], self.rises())
        self.keep(mixed(check=149))  # 29 seconds above
        self.assertEqual([], self.rises())
        self.keep(mixed(check=155, reader=True))
        self.assertEqual([], self.rises())

    def test_a_few_far_slower_stories_name_no_rise(self):
        self.keep([self.story(n, **({"build": 3000, "check": 2000, "tokens": 90000} if n >= 41 else {})) for n in range(45)])
        self.assertEqual([], self.rises())

    def test_larger_recent_stories_name_no_rise_since_each_size_holds_its_own_figures(self):
        self.keep([self.story(n, **({"size": "M", "build": 900, "tokens": 9000} if n >= 30 else {})) for n in range(45)])
        self.assertEqual([], self.rises())

    def test_stories_a_log_roll_moved_into_backups_are_counted_by_the_report_and_the_digest(self):
        stories = self.changed(build=360)
        self.keep(stories[:20], "backups/run-log.jsonl.1")
        self.keep(stories[20:30], "run-log.jsonl.1")
        self.keep(stories[30:])
        self.assertIn("building minutes rose", self.report())
        self.assertIn("building minutes rose", digest_text(self.home))

    def test_too_few_stories_read_unknown_with_the_number_held_and_needed(self):
        self.keep(self.changed(total=29, first=14, build=900))
        text = self.report()
        self.assertIn("  None.\n  r, S stories: unknown for building minutes (29 held), validating minutes (29 held), landing minutes (29 held), "
                      "tokens per story (29 held), first-time passes (29 held). Each needs 30.\n  r: unknown for test run (29 held). It needs 30.", text)

    def test_a_story_with_unknown_usage_is_left_out_of_the_token_figures(self):
        self.keep([self.story(n, unknown=n == 3) for n in range(30)])
        self.assertIn("r, S stories: unknown for tokens per story (29 held). Each needs 30.", self.report())
        self.assertIsNone(cmd_status.usage_stories(cmd_status.tag_repos(self.story(1, unknown=True)))[0]["tokens"])

    def test_chat_builds_are_not_compared(self):
        chat = [[{**r, "runner": "thread"} for r in rows] for rows in self.changed(build=360)]
        self.keep(chat)
        self.assertEqual(([], []), cmd_status.confirmed_rises(cmd_status.kept_rows()))

    def test_the_rank_score_corrects_for_ties_and_is_zero_when_every_value_ties(self):
        self.assertAlmostEqual(1.964, cmd_status.rank_score([4, 5, 6], [1, 2, 3]), places=3)
        self.assertAlmostEqual(4 / 3, cmd_status.rank_score([2, 2], [1, 1, 2]))  # ranks 1.5 and 4: U 5, mean 3, variance 2.25
        self.assertEqual(0.0, cmd_status.rank_score([1, 1], [1, 1]))

    def test_each_period_shows_each_sizes_landed_stage_minutes_tokens_and_first_time_share(self):
        self.keep([self.story(n, size="XS" if n % 2 else "M", again=n == 25) for n in range(48)])
        text = self.report(days=1)
        current, previous = text.split("Current period")[1].split("Previous period")
        for part in (current, previous.split("Releases")[0]):
            for size in ("XS", "M"):
                self.assertRegex(part, rf"    {size} stories: 1[12] landed\. Median minutes: building 4\.0, validating 2\.0, landing 1\.0\. "
                                       r"Median tokens per story: 1,000 tokens, over 1[12]\. Passed first time: (100|9\d)% of 1[12]\.")

    def test_hours_compares_the_last_hours_with_the_hours_before_and_shows_each_start_and_end(self):
        self.keep([self.story(n) for n in range(44, 49)])
        text = self.report(hours=2)
        self.assertIn("Usage: the last 2 hours beside the 2 hours before.", text)
        self.assertIn("Current period, 2026-11-21 17:00 EST to 2026-11-21 19:00 EST:", text)
        self.assertIn("Previous period, 2026-11-21 15:00 EST to 2026-11-21 17:00 EST:", text)
        current, previous = text.split("Current period,")[1].split("Previous period,")
        self.assertIn("Stories landed: 3.", current)
        self.assertIn("Stories landed: 2.", previous)

    def test_hours_is_a_whole_number_from_one_and_never_given_with_days(self):
        with mock.patch.object(cmd_status, "usage_report", return_value=0) as report, mock.patch("builtins.print") as said:
            self.assertEqual(0, cmd_status.command_status(["usage", "--hours", "2"]))
            for bad in (["--hours", "0"], ["--hours", "1.5"], ["--hours", "-1"], ["--hours"], ["--hours", "2", "--days", "1"], ["--days", "1", "--hours", "2"]):
                self.assertEqual(1, cmd_status.command_status(["usage", *bad]), bad)
                said.assert_called_with(cmd_status.USAGE)
        self.assertEqual([mock.call(7, hours=2)], report.call_args_list)

    def test_the_digest_holds_the_three_highest_scoring_rises_and_the_command(self):
        self.keep([self.story(n, **({"build": 360, "check": 240, "tokens": 2000} if n >= 30 else {}), again=n >= 39) for n in range(45)])
        found = self.rises()
        self.assertGreater(len(found), 3)
        section = digest_text(self.home).split("## Confirmed rises\n")[1].split("\n\n")[0].splitlines()
        self.assertEqual([f"- {line}" for line in found[:3]] + ["Figures: `olivercode status usage`."], section)
        self.assertNotIn("first-time", "".join(section))  # its score is the lowest

    def test_the_digest_says_nothing_about_rises_when_none_is_confirmed_or_the_rows_cannot_be_read(self):
        self.keep(self.changed())
        self.assertNotIn("rise", digest_text(self.home).lower())
        (self.home / "run-log.jsonl.1").mkdir()
        self.assertNotIn("rise", digest_text(self.home).lower())
        self.assertIn("from all kept rows:\n  unknown, because the run log could not be read (", self.report())


class TestTaskRises(unittest.TestCase):  # #1696
    """A scheduled task's tokens per run, from session files and transcripts built in a temporary home."""

    LINE = ("scheduled task nightly, tokens per run rose: median 2,000 tokens for the newest 10 against 1,000 tokens for the 30 before them, 10 of the 10 above "
            "the earlier median. The 10 ran from 2026-11-21 01:00 EST to 2026-11-21 10:00 EST.")

    def setUp(self):
        self.home = temp_dir(self)
        self.projects = self.home / ".claude" / "projects"
        self.enterContext(mock.patch.dict(os.environ, {"HOME": str(self.home), "OLIVERCODE_HOME": str(self.home / "oc"),
                                                       "OLIVERCODE_SESSIONS_DIR": str(self.home / "sessions"),
                                                       "OLIVERCODE_FAILURE_LOG": str(self.home / "failures.log")}))
        self.enterContext(mock.patch.object(cmd_status, "OC_ROOT", scratch_repo(temp_dir(self) / "OliverCode")))

    def report(self) -> str:
        out = []
        self.assertEqual(0, cmd_status.usage_report(7, now=NOW.timestamp(), out=out.append, projects=self.projects))
        return "\n".join(out).split("Scheduled tasks, the newest 10 runs against up to 30 before them, from the records on this computer:\n")[1].split("\n\n")[0]

    def points(self, task: str = "nightly") -> list[int]:
        return [used for _, used, _ in next(t for t in cmd_status.task_series() if t["task"] == task)["points"]]

    def test_a_rise_is_named_with_both_medians_the_count_and_the_times_in_the_report_and_the_digest(self):
        scheduled_runs(self.home, "nightly", [1000] * 30 + [2000] * 10)
        self.assertEqual(f"  {self.LINE}", self.report())
        self.assertIn(f"## Confirmed rises\n- {self.LINE}\n", digest_text(self.home))
        self.assertIn(f"## Confirmed rises\n- {self.LINE}\n", digest_text(self.home))  # no new run since the last write: the line is reused (#1907)

    def test_a_task_rise_shares_the_digests_three_lines_with_the_run_rises(self):
        scheduled_runs(self.home, "nightly", [1000] * 30 + [2000] * 10)
        for name in ("a", "b", "c"):
            scheduled_runs(self.home, name, [1000] * 30 + [3000] * 10)
        section = digest_text(self.home).split("## Confirmed rises\n")[1].split("\n\n")[0].splitlines()
        self.assertEqual(4, len(section))
        self.assertEqual("Figures: `olivercode status usage`.", section[-1])

    def test_a_rise_under_a_quarter_is_not_named_and_only_the_newest_40_runs_are_compared(self):
        scheduled_runs(self.home, "nightly", [9000] * 10 + [1000] * 30 + [1249] * 10)
        self.assertEqual("  None.", self.report())
        self.assertEqual([1000] * 30 + [1249] * 10, self.points())
        self.assertNotIn("Confirmed rises", digest_text(self.home))

    def test_a_task_with_too_few_recorded_runs_reads_unknown_with_why_and_the_digest_adds_no_line(self):
        scheduled_runs(self.home, "nightly", [1000] * 9 + [2000] * 10)
        self.assertEqual("  None.\n  scheduled task nightly: unknown for tokens per run, because 19 of its newest 40 finished runs have recorded tokens "
                         "and it needs 20.", self.report())
        self.assertNotIn("nightly", digest_text(self.home))

    def test_a_computer_with_no_scheduled_task_records_reads_unknown(self):
        self.assertEqual("  unknown, because this computer has no scheduled task records.", self.report())
        self.assertNotIn("scheduled task", digest_text(self.home))

    def test_a_running_run_and_a_run_with_no_recorded_usage_are_left_out_and_never_counted_as_zero(self):
        scheduled_runs(self.home, "nightly", [1000, None, 0, 1000])
        scheduled_runs(self.home, "nightly", [5000], first=4)
        running = self.home / "sessions" / "a" / "b" / "local_nightly-4.json"
        running.write_text(json.dumps({"scheduledTaskId": "nightly", "cliSessionId": "nightly-4", "createdAt": 1}))
        self.assertEqual([1000, 1000], self.points())

    def test_a_runs_subagent_transcripts_are_added_and_each_message_counts_once(self):
        scheduled_runs(self.home, "nightly", [1000, 1000])
        main = self.projects / "p" / "nightly-0.jsonl"
        child = self.projects / "p" / "nightly-0" / "subagents" / "agent-1.jsonl"
        reply(child, "m-nightly-0", 1000)  # a copy of the main session's message
        reply(child, "m-child", 300, "claude-haiku-5-5")
        reply(main, "m-nightly-0", 1000)
        reply(self.projects / "p" / "nightly-1.jsonl", "m-child", 300)  # a resumed run copies earlier messages
        task, = cmd_status.task_series()
        self.assertEqual([1300, 1000], [used for _, used, _ in task["points"]])
        self.assertEqual(["claude-haiku-5-5", "claude-sonnet-5-5"], task["models"]["nightly-0"])


class TestUsageReleases(unittest.TestCase):
    """`status usage` releases (#1624): the commits on origin/main between its archive/main tags, read from this checkout's git, with each release's daily checks."""

    def setUp(self):
        self.home, self.projects = temp_dir(self), temp_dir(self)
        self.enterContext(mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(self.home), "OLIVERCODE_FAILURE_LOG": str(self.home / "failures.log")}))
        self.oc = scratch_repo(temp_dir(self) / "OliverCode")
        self.enterContext(mock.patch.object(cmd_status, "OC_ROOT", self.oc))
        # origin/main holds c1..c4; the archive tags sit on c1 and c3, so release 0 is c2 and c3 and the head release is c4
        self.c1 = self.commit("2026-11-01T12:00:00Z")
        git(self.oc, "tag", "archive/main-2026-11-05", self.c1)
        self.c2 = self.commit("2026-11-10T12:00:00Z")
        self.c3 = self.commit("2026-11-15T12:00:00Z")
        git(self.oc, "tag", "archive/main-2026-11-15", self.c3)
        self.c4 = self.commit("2026-11-20T12:00:00Z")
        git(self.oc, "update-ref", "refs/remotes/origin/main", self.c4)
        git(self.oc, "checkout", "-q", "-b", "side", self.c3)
        self.local = self.commit("2026-11-16T12:00:00Z")  # in this checkout, not on origin/main

    def commit(self, when: str) -> str:
        subprocess.run(["git", "-C", str(self.oc), "commit", "-q", "--allow-empty", "-m", when],
                       env=git_env(GIT_AUTHOR_DATE=when, GIT_COMMITTER_DATE=when), check=True)
        return git(self.oc, "rev-parse", "HEAD").stdout.strip()

    def rows(self, rows: list[dict]):
        write_log(self.home, rows)

    def runs(self):
        """The rows of story-1 (built at c2, landed at c4), story-2 (c2, landed at c2), a stop at the local commit, two rows no release can tell, and two daily checks at c2."""
        def story(n: str, commit: str, stage: str, at: str, **extra):
            return {"story": n, "repo": "widgets", "stage": stage, "commit": commit, "at": at, **extra}
        session = {"story": "story-1", "repo": "widgets", "round": 1, "input": 10, "output": 20, "cache_read": 0, "cache_write": 0, "cost_usd": 0.5,
                   "commit": self.c2, "at": "2026-11-11T11:00:00Z"}
        return [story("story-1", self.c2, "claimed", "2026-11-11T10:00:00Z"), session, story("story-1", self.c4, "landed", "2026-11-21T10:00:00Z"),
                story("story-2", self.c2, "claimed", "2026-11-12T10:00:00Z"), story("story-2", self.c2, "landed", "2026-11-13T10:00:00Z"),
                story("story-3", self.local, "stopped", "2026-11-16T12:00:00Z", reason="Landing refused: weakened-test"),
                story("story-4", "", "stopped", "2026-11-17T12:00:00Z", reason="Drain blocked: a reason"),
                story("story-5", self.c1, "stopped", "2026-11-18T12:00:00Z", reason="Drain blocked: an old reason"),
                {"check": "daily", "commit": self.c2, "at": "2026-11-12T12:00:00Z", "suite_exit": 0, "tests": 40, "health_failures": [], "health_warnings": ["w"]},
                {"check": "daily", "commit": self.c2, "at": "2026-11-13T12:00:00Z", "suite_exit": 1, "tests": 38, "health_failures": ["x", "y"], "health_warnings": []}]

    def report(self):
        out = []
        code = cmd_status.usage_report(7, now=NOW.timestamp(), out=out.append, projects=self.projects)
        return code, "\n".join(out)

    def blocks(self, text: str) -> dict[str, str]:
        """Each block under Releases, by its heading line, with the lines it holds."""
        found, key = {}, None
        for line in text.split("Releases,")[1].split("All Claude Code")[0].splitlines()[1:]:
            if line.startswith("  ") and not line.startswith("    "):
                key = line.strip()
                found[key] = []
            elif key:
                found[key].append(line)
        return {k: "\n".join(v) for k, v in found.items()}

    def test_each_release_prints_one_block_with_its_closing_commit_and_date(self):
        self.rows(self.runs())
        code, text = self.report()
        self.assertEqual(0, code)
        blocks = self.blocks(text)
        self.assertEqual(["Release closing at %s on 2026-11-15, rows from 2026-11-12:" % self.c3[:8],
                          "Release closing at %s on 2026-11-20 (origin/main head, still open), rows from 2026-11-11:" % self.c4[:8],
                          "Not yet on main, rows from 2026-11-16:", "Release unknown:"], list(blocks))
        self.assertNotIn(self.c2[:8], text)  # the commits themselves print in no block

    def test_a_story_built_across_two_releases_counts_all_in_the_release_of_its_landing(self):
        self.rows(self.runs())
        blocks = self.blocks(self.report()[1])
        head = blocks[f"Release closing at {self.c4[:8]} on 2026-11-20 (origin/main head, still open), rows from 2026-11-11:"]
        earlier = blocks[f"Release closing at {self.c3[:8]} on 2026-11-15, rows from 2026-11-12:"]
        self.assertIn("Stories landed: 1.", head)
        self.assertIn("Tokens: input 10, output 20", head)  # the session built at c2 counts in the head release
        self.assertIn("Stories landed: 1.", earlier)
        self.assertIn("Tokens: unknown, no session usage is recorded.", earlier)

    def test_commits_this_checkout_holds_and_origin_main_does_not_print_together_as_not_yet_on_main(self):
        self.rows(self.runs())
        blocks = self.blocks(self.report()[1])
        self.assertIn("weakened-test 1", blocks["Not yet on main, rows from 2026-11-16:"])
        self.assertNotIn("weakened-test", blocks["Release closing at %s on 2026-11-15, rows from 2026-11-12:" % self.c3[:8]])

    def test_a_row_no_release_can_tell_prints_as_release_unknown(self):
        self.rows(self.runs())
        unknown = self.blocks(self.report()[1])["Release unknown:"]
        self.assertIn("Stops by reason: a reason 1, an old reason 1.", unknown)
        self.assertIn("Daily checks: none recorded.", unknown)

    def test_a_release_with_daily_checks_shows_how_many_ran_and_the_latest_figures(self):
        self.rows(self.runs())
        blocks = self.blocks(self.report()[1])
        earlier = blocks[f"Release closing at {self.c3[:8]} on 2026-11-15, rows from 2026-11-12:"]
        self.assertIn("Daily checks: 2 run, 1 with a failing suite. Latest: 38 tests, 2 health failures, 0 warnings.", earlier)
        head = blocks[f"Release closing at {self.c4[:8]} on 2026-11-20 (origin/main head, still open), rows from 2026-11-11:"]
        self.assertIn("Daily checks: none recorded.", head)

    def test_daily_checks_are_left_out_of_every_other_reader_of_the_run_log(self):
        self.rows(self.runs())
        self.assertTrue(all("check" not in r for r in cmd_status.kept_rows()))
        digest = cmd_status.build_digest("board", cmd_status.kept_rows(), NOW)
        self.assertNotIn("Daily", digest)

    def test_a_checkout_with_no_origin_main_reads_every_release_unknown(self):
        self.rows(self.runs())
        git(self.oc, "update-ref", "-d", "refs/remotes/origin/main")
        code, text = self.report()
        self.assertEqual(0, code)
        blocks = self.blocks(text)
        self.assertEqual(["Release unknown:"], list(blocks))
        self.assertIn("    unknown, because this checkout has no origin/main.", text)
        self.assertNotIn("Release closing at", text)

    def test_the_releases_read_only_this_checkouts_git_and_change_no_file(self):
        self.rows(self.runs())
        before = {str(p): (p.stat().st_mtime_ns, p.stat().st_size) for p in self.home.rglob("*")}
        with only_this_checkout(self.oc) as popen:
            self.assertEqual(0, self.report()[0])
        self.assertTrue(popen.called)
        self.assertEqual(before, {str(p): (p.stat().st_mtime_ns, p.stat().st_size) for p in self.home.rglob("*")})
