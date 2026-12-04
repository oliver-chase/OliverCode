"""`olivercode status`: open count, landing rate and projected zero date from gh REST, with no model call."""

import io
import json
import os
import re
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))  # so `-m unittest tests.test_status` finds _support
from _support import NOW, REPO_ROOT, digest_text, issue, load_script, only_this_checkout, queue, scratch_repo, stage, temp_dir, write_log

sys.path.insert(0, str(REPO_ROOT / "scripts"))
from lib import cmd_drain, cmd_owner, cmd_status, intake, local_config  # noqa: E402


class TestStatus(unittest.TestCase):
    def status(self, open_now, rows, slug="o/r"):
        out = io.StringIO()
        code = cmd_status.run(slug, count=lambda s, state: open_now, fetch=lambda s, since: rows, now=NOW, out=lambda t: out.write(t + "\n"),
                              waiting=lambda: [])
        return code, out.getvalue()

    def test_status_names_a_story_a_policy_stop_left_waiting_on_the_owner(self):
        step = "Story #1012 waits on you: triggers.deleteFiles stopped its builder at the Owner identifiers gate, so drain did not restart it."
        out = io.StringIO()
        cmd_status.run("o/r", count=lambda s, state: 0, fetch=lambda s, since: [], now=NOW, out=lambda t: out.write(t + "\n"),
                       waiting=lambda: [f"- #7 {step}"])
        self.assertIn("Needs you:\n- #7 " + step, out.getvalue())

    def test_the_owner_section_opens_the_page_and_says_nothing_when_no_item_waits(self):
        code, text = self.status(14, [issue("2026-11-20")] * 3)
        self.assertTrue(text.startswith("Needs you:\nNothing.\n"))
        self.assertLess(text.index("Needs you:"), text.index("Pace:"))

    def test_the_sections_follow_the_owner_then_building_then_landed_then_pace(self):
        log = [stage("story-5", "claimed", "09:00"), stage("story-5", "landed", "09:17", 120)]
        out = io.StringIO()
        with mock.patch.object(cmd_status, "run_log", return_value=log), mock.patch.object(cmd_status, "live_claims", return_value={}), \
                mock.patch.object(cmd_status, "runner_alive", return_value=False), mock.patch.object(cmd_status, "digest_path", return_value=Path("/none")):
            cmd_status.run("o/r", count=lambda s, state: 0, fetch=lambda s, since: [], now=NOW, out=lambda t: out.write(t + "\n"), waiting=lambda: [])
        text = out.getvalue()
        order = [text.index(h) for h in ("Needs you:", "Building:", "Landed today:", "Pace:")]
        self.assertEqual(order, sorted(order))
        self.assertIn("Landed: #5 in r", text)

    def test_an_unreadable_run_log_is_named_as_unknown_and_no_figure_is_guessed(self):
        out = io.StringIO()
        with mock.patch.object(cmd_status, "run_log", side_effect=OSError("Permission denied")):
            code = cmd_status.run("o/r", count=lambda s, state: 2, fetch=lambda s, since: [issue("2026-11-20")], now=NOW,
                                  out=lambda t: out.write(t + "\n"), waiting=lambda: [])
        text = out.getvalue()
        self.assertEqual(0, code)
        self.assertIn("Building and landed today: unknown", text)
        self.assertIn("Tokens and sizes: unknown", text)
        self.assertNotIn("Runner idle", text)

    def test_a_falling_count_prints_the_rate_and_a_zero_date(self):
        rows = [issue("2026-11-01", "2026-11-20")] * 14 + [issue("2026-11-20")] * 7
        code, text = self.status(14, rows)
        self.assertEqual(0, code)
        self.assertIn("14 open", text)
        self.assertIn("2.0 stories landed per day", text)
        self.assertIn("reaches zero on 2026-12-06", text)

    def test_a_flat_or_rising_count_says_the_date_is_not_reachable(self):
        rows = [issue("2026-11-20", "2026-11-21")] * 7  # closed == opened
        code, text = self.status(5, rows)
        self.assertEqual(0, code)
        self.assertIn("1.0 stories landed per day", text)
        self.assertIn("not reachable at this rate", text)
        with self.subTest("closed < opened"):
            _, text = self.status(5, [issue("2026-11-20")] * 3)
            self.assertIn("not reachable at this rate", text)

    def test_issues_outside_the_window_are_not_counted(self):
        _, text = self.status(5, [issue("2026-10-01", "2026-10-02")])
        self.assertIn("0 closed as completed and 0 opened", text)

    def test_an_issue_closed_as_not_planned_is_not_counted_as_landed(self):
        rows = [issue("2026-11-01", "2026-11-20"), issue("2026-11-01", "2026-11-21", reason="not_planned")]
        _, text = self.status(5, rows)
        self.assertIn("0.1 stories landed per day", text)

    def test_the_tokens_per_closed_story_average_the_run_log_of_the_stories_that_recorded_tokens(self):
        rows = [dict(issue("2026-11-01", "2026-11-20"), number=4), dict(issue("2026-11-01", "2026-11-21"), number=5), dict(issue("2026-11-01"), number=6)]
        log = [{"story": "story-4", "round": 1, "input": 100, "output": 400, "cache_read": 300, "cache_write": 200}, {"story": "story-4", "round": 2, "input": 1000, "output": 0},
               {"story": "story-5", "round": 1, "input": 1000, "output": 0}, {"story": "story-6", "round": 1, "input": 9000, "output": 0}]
        self.assertIn("1,500 across the 2 stories", cmd_status.tokens_per_story(rows, log))
        self.assertIn("not recorded", cmd_status.tokens_per_story(rows, []))
        two_repos = [{"story": "story-4", "slug": "o/one", "round": 1, "input": 1000, "output": 0}, {"story": "story-4", "slug": "o/two", "round": 1, "input": 9000, "output": 0}]
        pace = "\n".join(cmd_status.pace_lines(NOW, 1, [dict(issue("2026-11-01", "2026-11-20"), number=4)], "o/one", two_repos, ""))
        self.assertIn("1,000 across the 1 stories", pace)  # #2052: the number 4 in o/two is left out

    def test_status_prints_the_open_count_the_rate_the_tokens_and_the_zero_date(self):
        rows = [dict(issue("2026-11-01", "2026-11-20"), number=n) for n in range(1, 15)] + [issue("2026-11-20")] * 7
        out = io.StringIO()
        with mock.patch.object(cmd_status, "run_log", return_value=[{"story": "story-1", "round": 1, "input": 100, "output": 50}]), \
                mock.patch.object(cmd_status, "live_claims", return_value={}), mock.patch.object(cmd_status, "runner_alive", return_value=False):
            cmd_status.run("o/r", count=lambda s, state: 14, fetch=lambda s, since: rows, now=NOW, out=lambda t: out.write(t + "\n"))
        text = out.getvalue()
        for want in ("14 open", "2.0 stories landed per day", "Tokens per closed story: 150", "reaches zero on 2026-12-06"):
            self.assertIn(want, text)

    def test_a_failed_read_prints_the_figures_as_unknown_and_exits_one(self):
        code, text = self.status(None, [])
        self.assertEqual(1, code)
        self.assertIn("were not read from GitHub", text)
        code, text = self.status(1, None)
        self.assertEqual(1, code)
        self.assertIn("Tokens per closed story: unknown", text)

    def test_no_origin_exits_one(self):
        self.assertEqual(1, self.status(1, [], slug=None)[0])

    def test_recent_leaves_out_pull_requests(self):
        class Done:
            returncode = 0
            stdout = '[[{"created_at": "a"}, {"created_at": "b", "pull_request": {}}]]'
        self.assertEqual([{"created_at": "a"}], cmd_status.recent("o/r", NOW, runner=lambda args: Done()))


class TestWaitingLines(unittest.TestCase):
    def test_waiting_lists_every_open_line_and_closes_nothing_but_a_repeat_gate_block(self):
        home = temp_dir(self)
        with mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(home)}):
            cmd_owner.add("maintain", "maintain health: docs failed")
            cmd_owner.add("fleet-sync", "Bring my-repo level with origin: 2 uncommitted file(s)", "git status --porcelain", "dirty")
            cmd_owner.add("s1", "Sign in to the mail host", "gh auth login", "refused")
            listed = ["- #1 maintain health: docs failed", "- #2 Bring my-repo level with origin: 2 uncommitted file(s)", "- #3 Sign in to the mail host"]
            self.assertEqual(listed, cmd_status.waiting_lines())
            self.assertEqual(0, cmd_owner.retire_removed())
            self.assertEqual(listed, cmd_status.waiting_lines())


def round_row(n: int) -> dict:
    return {"story": f"#{n}", "round": 1, "model": "claude-haiku-5-5", "input": 1200, "output": 300, "cache_read": 0, "cache_write": 0, "cost_usd": 0.012}


class TestDigest(unittest.TestCase):
    def write(self, runs, rows=None, open_now=14, slug="o/r", opened=None, waiting=None):
        out = io.StringIO()
        target = Path(self.tmp.name) / "status-digest.md"
        code = cmd_status.digest(slug, count=lambda s, state: open_now, fetch=lambda s, since: rows or [issue("2026-11-20")] * 3, now=NOW,
                                 out=lambda t: out.write(t + "\n"), runs=lambda: runs, target=target,
                                 opened=lambda slug: opened if opened is not None else [], waiting=lambda: waiting or [])
        return code, out.getvalue(), target

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.enterContext(mock.patch.dict(os.environ, {"OLIVERCODE_HOME": self.tmp.name}))  # the rises read the kept rows under it (#1691)

    def tearDown(self):
        self.tmp.cleanup()

    def test_the_digest_is_written_within_the_token_limit(self):
        runs = [round_row(n) for n in range(1000)]
        code, text, target = self.write(runs)
        self.assertEqual(0, code)
        body = target.read_text(encoding="utf-8")
        self.assertLessEqual(cmd_status.tokens(body), cmd_status.DIGEST_TOKENS)
        self.assertIn(f"tokens, limit {cmd_status.DIGEST_TOKENS}", text)

    def test_the_board_line_and_the_run_log_appear_and_no_decisions_section(self):
        _, _, target = self.write([round_row(7), {"story": "#8", "stage": "built"}])  # a stage row is not shown, so it is not counted (#2076)
        body = target.read_text(encoding="utf-8")
        self.assertIn("o/r: 14 open.", body)
        self.assertIn("## Run log", body)
        self.assertNotIn("Decisions", body)
        self.assertIn("- #7 round 1 on claude-haiku-5-5", body)

    def test_a_digest_round_line_counts_every_token_and_labels_the_cost(self):
        """#1526."""
        row = {"story": "#7", "round": 2, "model": "m", "input": 1, "output": 2, "cache_read": 3, "cache_write": 4, "cost_usd": 0.5}
        self.assertIn("- #7 round 2 on m", cmd_status._run_line(row))
        self.assertIn("$0.50", cmd_status._run_line(row))

    def test_a_review_row_names_its_findings(self):
        _, _, target = self.write([{"story": "#7", "review": "findings", "findings": "The gate fails on line 3."}])
        self.assertIn("- #7 review findings", target.read_text(encoding="utf-8"))

    def test_the_digest_lists_open_stories_by_priority_the_last_five_landed_and_what_waits(self):
        opened = [{"number": 3, "title": "Low", "body": "Priority: P2.", "labels": []}, {"number": 9, "title": "First", "body": "Priority: P0.", "labels": []}]
        rows = [{"number": n, "title": f"Done {n}", "closed_at": f"2026-11-{10 + n}T00:00:00Z", "state_reason": "completed", "created_at": "2026-11-01T00:00:00Z"} for n in range(1, 8)]
        _, _, target = self.write([], rows=rows, opened=opened, waiting=["- #4 Approve the push"])
        body = target.read_text(encoding="utf-8")
        self.assertLess(body.index("P0 #9 First"), body.index("P2 #3 Low"))
        landed = body.split("## Landed, the last five\n")[1].split("\n\n")[0].splitlines()
        self.assertEqual(["- #7 Done 7 (2026-11-17)", "- #6 Done 6 (2026-11-16)", "- #5 Done 5 (2026-11-15)", "- #4 Done 4 (2026-11-14)", "- #3 Done 3 (2026-11-13)"], landed)
        self.assertIn("## Waits on the owner\n- #4 Approve the push", body)

    def test_long_rise_lines_take_no_open_story_out_of_the_status_answer(self):  # #1691
        hint = load_script("scripts/hooks/status_hint.py")
        opened = [{"number": n, "title": "An open story " * 5, "body": "Priority: P1.", "labels": []} for n in range(cmd_status.OPEN_SHOWN)]
        rises = [f"rise {n} " + "x" * 230 for n in range(3)]
        plain, risen = (cmd_status.build_digest("o/r: 10 open.", [], NOW, opened, rises=r) for r in (None, rises))
        self.assertEqual(hint.open_part(plain), hint.open_part(risen))
        self.assertIn(cmd_status.open_lines(opened)[-1], hint.open_part(risen))
        for line in rises:
            self.assertIn(f"- {line}\n", risen)

    def test_the_session_lines_are_three_and_name_the_open_count_the_last_landing_and_the_digest(self):
        log = [stage("story-4", "claimed", "08:00"), stage("story-4", "landed", "08:10", 600), stage("story-5", "claimed", "09:00"), stage("story-5", "landed", "09:20", 1200)]
        lines = cmd_status.session_lines("o/r", 14, log, Path("/x/status-digest.md"))
        self.assertEqual(3, len(lines))
        self.assertIn("14 open stories", lines[0])
        self.assertIn("#5 in r", lines[1])
        self.assertIn("status-digest.md", lines[2])
        self.assertIn("No story landing is recorded", cmd_status.session_lines("o/r", 0, [], Path("/x"))[1])

    def test_no_origin_writes_nothing_and_exits_one(self):
        code, text, target = self.write([], slug=None)
        self.assertEqual(1, code)
        self.assertIn("no GitHub origin", text)
        self.assertFalse(target.exists())

    def test_a_failed_read_writes_nothing_and_exits_one(self):
        out = io.StringIO()
        target = Path(self.tmp.name) / "status-digest.md"
        code = cmd_status.digest("o/r", count=lambda s, state: None, fetch=lambda s, since: [], now=NOW, out=lambda t: out.write(t + "\n"),
                                 runs=lambda: [], target=target, opened=lambda slug: [], waiting=lambda: [])
        self.assertEqual(1, code)
        self.assertIn("were not read", out.getvalue())
        self.assertFalse(target.exists())

    def test_a_story_building_prints_its_stage_its_stage_time_and_its_total(self):
        """#1291: claimed at 09:35 and validating since 09:37, status at 09:40."""
        at = datetime(2026, 11, 22, 9, 40, tzinfo=timezone.utc)
        claims = {"o/shop#853": {"agent": "drain", "at": at.timestamp() - 300}}
        log = [stage("story-853", "claimed", "09:35", repo="shop"), stage("story-853", "building", "09:35", repo="shop"), stage("story-853", "validating", "09:37", 120, "shop"),
               {"story": "story-853", "round": 1, "cost_usd": 1.5, "at": "2026-11-22T09:36:00Z"}]
        lines = cmd_status.activity(at.timestamp(), claims, log, True, 5, "P0 #9 First")
        self.assertEqual(3, len(lines))
        self.assertIn("#853 in shop: validating", lines[0])
        self.assertIn("Last landed: none recorded yet", lines[1])
        self.assertIn("P0 #9 First", lines[2])

    def rounds(self, n: int, count: int) -> list[dict]:
        return [{"story": f"story-{n}", "round": i + 1, "cost_usd": 0.5, "input": 100_000, "output": 20_000, "cache_read": 150_000, "cache_write": 40_000,
                 "at": "2026-11-22T09:36:00Z"} for i in range(count)]

    def test_a_story_still_building_shows_its_tokens_so_far(self):
        """#1526: two finished rounds of 310,000 tokens each."""
        at = datetime(2026, 11, 22, 9, 40, tzinfo=timezone.utc)
        claims = {"o/shop#9": {"agent": "drain", "at": at.timestamp() - 300}}
        log = [stage("story-9", "claimed", "09:35", repo="shop")] + self.rounds(9, 2)
        line = cmd_status.activity(at.timestamp(), claims, log, True, 5, "")[0]
        self.assertIn("620,000 tokens", line)

    def test_a_story_with_a_claim_and_no_rounds_shows_no_figure(self):
        at = datetime(2026, 11, 22, 9, 40, tzinfo=timezone.utc)
        claims = {"o/shop#9": {"agent": "drain", "at": at.timestamp() - 300}}
        line = cmd_status.activity(at.timestamp(), claims, [stage("story-9", "claimed", "09:35", repo="shop")], True, 5, "")[0]
        self.assertNotIn("token", line)
        self.assertNotIn("$", line)
        self.assertTrue(line.endswith("5 minutes in all."), line)

    def test_a_landed_story_shows_the_sum_of_all_four_token_counts_and_the_label(self):
        log = [stage("story-5", "claimed", "09:00"), stage("story-5", "building", "09:00", 0)] + self.rounds(5, 4) + [stage("story-5", "validating", "09:12", 720),
               stage("story-5", "landing", "09:15", 180), stage("story-5", "landed", "09:17", 120)]
        detail = cmd_status.landing_detail(cmd_status.landings(log)[0])
        self.assertIn("Building took 12 minutes", detail)
        two = [stage("story-5", "claimed", "09:00", repo="a"), stage("story-5", "landed", "09:05", repo="a"), stage("story-5", "claimed", "10:00", repo="b"),
               stage("story-5", "landed", "10:05", repo="b")]
        self.assertEqual(["b", "a"], [f["repo"] for f in cmd_status.landings(two)])  # #1863: a number two repos reuse keeps two rows

    def test_token_words_reads_in_plain_numbers(self):
        self.assertEqual("310,000 tokens", cmd_status.token_words(310_000))
        self.assertEqual("1.2 million tokens", cmd_status.token_words(1_240_000))
        self.assertEqual("1 token", cmd_status.token_words(1))

    def test_a_story_with_no_stage_rows_counts_from_its_claim_and_never_prints_a_negative_time(self):
        claims = {"o/r#7": {"agent": "drain", "at": NOW.timestamp() + 90}}
        lines = cmd_status.activity(NOW.timestamp(), claims, [], True, 1, "")
        self.assertIn("#7 in r: claimed", lines[0])

    def test_a_landed_story_shows_build_minutes_and_cost_validation_landing_and_total(self):
        log = [stage("story-5", "claimed", "09:00"), stage("story-5", "building", "09:00", 0), {"story": "story-5", "round": 1, "cost_usd": 2.0, "at": "2026-11-22T09:05:00Z"},
               stage("story-5", "validating", "09:12", 720), {"story": "story-5-review", "round": 1, "cost_usd": 0.5, "at": "2026-11-22T09:14:00Z"},
               stage("story-5", "landing", "09:15", 180), stage("story-5", "landed", "09:17", 120)]
        lines = cmd_status.activity(NOW.timestamp(), {}, log, False, 0, "")
        self.assertIn("Last landed: #5 in r", lines[1])
        self.assertIn("Building took 12 minutes", lines[1])

    def test_the_last_landing_is_the_runners_landed_row_and_never_a_closed_issue(self):
        """#1291: an issue closed as not planned leaves no landed row, so the line names the story the runner landed."""
        log = [stage("story-3", "claimed", "08:00"), stage("story-3", "landed", "08:20", 1200), stage("story-9", "claimed", "09:00"), stage("story-9", "stopped", "09:10", 600)]
        with mock.patch.object(cmd_status, "runner_alive", return_value=False), mock.patch.object(cmd_status, "run_log", return_value=log), \
                mock.patch.object(cmd_status, "digest_path", return_value=Path(self.tmp.name) / "none.md"), mock.patch.object(cmd_status, "live_claims", return_value={}):
            lines = cmd_status.live_lines(NOW, 1, "", log, "")
        landed = [l for l in lines if l.startswith("Landed: ")]
        self.assertEqual(1, len(landed))
        self.assertIn("#3 in r", landed[0])
        self.assertNotIn("#9", landed[0])

    def sized(self, n: int, size: str | None, retry: bool = False) -> list[dict]:
        row = stage(f"story-{n}", "claimed", "09:00")
        if size:
            row["size"] = size
        rows = [row, stage(f"story-{n}", "validating", "09:05"), {"story": f"story-{n}", "round": 1, "cost_usd": 0.10, "at": "2026-11-22T09:04:00Z"}]
        return rows + ([stage(f"story-{n}", "validating", "09:08")] if retry else []) + [stage(f"story-{n}", "landed", "09:10")]

    def test_a_size_with_five_landings_shows_its_medians_beside_the_benchmark(self):
        """#1301."""
        log = [r for n in range(5) for r in self.sized(n, "XS", retry=n == 0)]
        [line] = cmd_status.size_lines(log, NOW.timestamp())
        self.assertIn("XS stories: 5 reached staging", line)
        self.assertIn("Benchmark: 21 minutes", line)

    def test_size_lines_show_median_tokens_beside_median_dollars(self):
        """#1526."""
        log = [r for n in range(5) for r in self.sized(n, "XS")]
        for r in log:
            if "round" in r:
                r.update(input=100_000, output=20_000, cache_read=150_000, cache_write=40_000)
        line = cmd_status.size_lines(log, NOW.timestamp())[0]
        self.assertIn("310,000 tokens", line)
        self.assertIn("Benchmark: 21 minutes", line)
        self.assertIn("Ceiling: $1.00", line)

    def test_a_landing_with_no_recorded_cost_leaves_the_size_median_cost_as_it_was(self):
        """#1533: a chat build's rows hold no price."""
        log = [r for n in range(5) for r in self.sized(n, "XS")]
        for n in range(5, 11):
            rows = self.sized(n, "XS")
            del rows[2]["cost_usd"]
            log += rows
        self.assertIn("$0.10 (API-price equivalent, not billed)", cmd_status.size_lines(log, NOW.timestamp())[0])

    def test_a_size_without_a_ceiling_shows_none(self):
        line = cmd_status.size_lines([r for n in range(5) for r in self.sized(n, "L")], NOW.timestamp())[0]
        self.assertNotIn("Ceiling", line)

    def test_a_size_with_fewer_than_five_landings_says_it_is_too_few(self):
        log = [r for n in range(3) for r in self.sized(n, "S")]
        self.assertIn("too few to compare", cmd_status.size_lines(log, NOW.timestamp())[0])

    def test_rows_from_before_sizes_were_logged_count_as_no_size(self):
        self.assertEqual([], cmd_status.size_lines([r for n in range(6) for r in self.sized(n, None)], NOW.timestamp()))

    def test_a_landing_older_than_the_window_is_left_out(self):
        self.assertEqual([], cmd_status.size_lines([r for n in range(6) for r in self.sized(n, "XS")], NOW.timestamp() + 8 * 86400))

    def test_a_stage_row_is_not_listed_as_a_round_in_the_digest(self):
        text = cmd_status.build_digest("b", [stage("story-1", "claimed", "09:00")], NOW)
        self.assertNotIn("story-1", text)

    def test_an_idle_runner_says_so_and_names_the_command_that_starts_it(self):
        lines = cmd_status.activity(NOW.timestamp(), {}, [], False, 3, "")
        self.assertEqual(3, len(lines))
        self.assertIn("Runner idle", lines[0])
        self.assertIn("Last landed: none recorded yet", lines[1])
        self.assertIn("nothing is left to build", lines[2])

    def test_a_stalled_builder_is_warned_with_the_command_that_resumes_it(self):
        claims = {"o/r#7": {"agent": "drain", "at": NOW.timestamp() - 3600}}
        log = [{"story": "story-7", "round": 1, "at": "2026-11-21T22:00:00Z"}]
        lines = cmd_status.activity(NOW.timestamp(), claims, log, True, 1, "")
        self.assertIn("the runner has stalled on #7", lines[-1])
        self.assertIn("olivercode dispatch 7", lines[-1])

    def test_a_stalled_claim_while_a_run_holds_the_repo_names_the_kill_that_releases_it_and_never_dispatch(self):
        """#1076: dispatch would only join the holding run's queue, so the warning names that run's kill instead."""
        claims = {"o/r#7": {"agent": "drain", "at": NOW.timestamp() - 3600}}
        log = [{"story": "story-7", "round": 1, "at": "2026-11-21T22:00:00Z"}]
        lines = cmd_status.activity(NOW.timestamp(), claims, log, True, 1, "", {"o/r": {"pid": 4242, "who": "drain r"}})
        self.assertIn("#7 holds a claim", lines[-1])
        self.assertIn("`kill 4242`", lines[-1])
        self.assertNotIn("dispatch", lines[-1])

    def test_a_last_run_that_stopped_badly_names_no_dispatch_while_a_run_holds_the_repo(self):
        log = [{"story": "story-5", "round": 3, "stop": "max_turns", "at": "2026-11-23T11:00:00Z"}]
        lines = cmd_status.activity(NOW.timestamp(), {}, log, True, 2, "", {"o/r": {"pid": 4242, "who": "drain r"}}, "o/r")
        self.assertIn("max_turns", lines[-1])

    def test_a_claim_without_a_live_runner_says_it_once_in_a_plain_sentence_with_its_clear_time(self):
        claims = {"o/r#7": {"agent": "drain", "at": NOW.timestamp() - 60}}
        lines = cmd_status.activity(NOW.timestamp(), claims, [], False, 1, "")
        self.assertIn("#7 is claimed but nothing is building", lines[0])
        self.assertFalse(any(line.startswith("Warning") or "dispatch-claims" in line or "Runner idle" in line for line in lines))

    def test_a_last_run_that_did_not_stop_cleanly_is_warned_with_its_stop_reason(self):
        log = [{"story": "story-5", "round": 3, "stop": "max_turns", "at": "2026-11-23T11:00:00Z"}]
        lines = cmd_status.activity(NOW.timestamp(), {}, log, False, 2, "")
        self.assertIn("max_turns", lines[-1])

    def test_the_run_log_skips_lines_that_are_not_objects(self):
        log = Path(self.tmp.name) / "run-log.jsonl"
        log.write_text('{"story": "#1", "round": 1}\n\nnot json\n[1, 2]\n', encoding="utf-8")
        self.assertEqual([{"story": "#1", "round": 1}], cmd_status.run_log())

    def test_a_run_log_row_carries_the_time_it_was_written(self):
        """#987: each row says when it was written, so the status line can tell a stalled builder from a slow one."""
        from lib import agent_loop
        agent_loop.log_round("story-7", 1, "m", {"stop": "end_turn"})
        row = cmd_status.run_log()[-1]
        self.assertRegex(row["at"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")

    def test_a_missing_run_log_reads_as_empty(self):
        self.assertEqual([], cmd_status.run_log())


class TestFinishedStoriesRaiseNoStallWarning(unittest.TestCase):  # #1664
    CLAIM = {"agent": "drain", "at": NOW.timestamp() - 3600}
    HOLDERS = {"o/r": {"pid": 4242, "who": "drain r"}}

    def warnings(self, claims: dict, log: list[dict]) -> list[str]:
        return cmd_status.building_block(NOW.timestamp(), claims, log, True, 1, self.HOLDERS, "o/r")[1]

    def test_a_landed_or_closed_story_that_keeps_its_claim_raises_no_warning_and_names_no_kill(self):
        for last in ("landed", "closed"):
            log = [stage("story-7", "claimed", "09:00"), stage("story-7", last, "09:10")]
            lines, warnings = cmd_status.building_block(NOW.timestamp(), {"o/r#7": self.CLAIM}, log, True, 1, self.HOLDERS, "o/r")
            self.assertEqual([], warnings, last)
            self.assertIn("no story is building", lines[0], last)

    def test_a_claim_waiting_on_its_release_comment_raises_no_warning(self):
        log = [stage("story-7", "claimed", "09:00"), stage("story-7", "stopped", "09:10")]
        self.assertEqual([], self.warnings({"o/r#7": {**self.CLAIM, "release": True}}, log))

    def test_each_repos_claim_is_judged_by_its_own_repos_rows(self):
        claims = {"o/one#7": self.CLAIM, "o/two#7": self.CLAIM}
        by_slug = [{**stage("story-7", "building", "09:00", repo="app"), "slug": "o/two"}, {**stage("story-7", "landed", "09:10", repo="app"), "slug": "o/one"}]
        by_link = [queue([], slug="o/two"), {**queue([], slug="o/one"), "repo": "staging"}, stage("story-7", "building", "09:00", repo="r"),
                   stage("story-7", "claimed", "09:00", repo="two"), stage("story-7", "landed", "09:10", repo="staging")]
        by_folder = [stage("story-7", "building", "09:00", repo="two"), stage("story-7", "landed", "09:10", repo="one")]
        for log in (by_slug, by_link, by_folder):
            warnings = self.warnings(claims, log)
            self.assertEqual(1, len(warnings), warnings)
            self.assertIn("the runner has stalled on #7", warnings[0])
            self.assertEqual([], self.warnings({"o/one#7": self.CLAIM}, log))

    def test_another_repos_landing_never_hides_a_stall(self):
        log = [stage("story-7", "building", "09:00"), {**stage("story-7", "landed", "09:10", repo="r"), "slug": "o/other"}]
        self.assertEqual(1, len(self.warnings({"o/r#7": self.CLAIM}, log)))

    def test_a_stall_in_another_repo_names_that_repos_run_and_never_this_ones(self):
        runs = {"o/r": {"pid": 4242}, "o/other": {"pid": 5151}}
        for other, want in (({}, "Resume it with"), (runs["o/other"], "`kill 5151`")):
            with mock.patch.object(cmd_status, "run_log", return_value=[]), mock.patch.object(cmd_status, "live_claims", return_value={"o/other#7": self.CLAIM}), \
                    mock.patch.object(cmd_status, "runner_alive", return_value=True), mock.patch.object(cmd_status, "running_slugs", return_value=[]), \
                    mock.patch.object(cmd_status.run_lock, "active", side_effect=lambda slug, now, other=other: {"o/r": runs["o/r"], "o/other": other}[slug]):
                warnings = [line for line in cmd_status.live_lines(NOW, 1, "o/r", [], "") if line.startswith("Warning")]
            self.assertEqual(1, len(warnings), warnings)
            self.assertIn(want, warnings[0])
            self.assertNotIn("4242", warnings[0])

    def test_the_building_line_counts_this_repos_review_rounds_and_no_other_repos(self):
        claim = {"agent": "drain", "at": NOW.timestamp() - 60}
        review = {"story": "story-7-review", "round": 1, "cost_usd": 0.5, "at": "2026-11-22T09:05:00Z", "slug": "o/r"}
        log = [stage("story-7", "claimed", "09:00"), {"story": "story-7", "round": 1, "cost_usd": 2.0, "at": "2026-11-22T09:01:00Z"}, review,
               {**review, "cost_usd": 4.0, "slug": "o/other"}]
        lines = cmd_status.building_block(NOW.timestamp(), {"o/r#7": claim}, log, True, 1, self.HOLDERS, "o/r")[0]
        self.assertIn("$2.50", lines[0])

    def test_a_story_claimed_again_after_it_landed_still_warns_when_it_stalls(self):
        log = [stage("story-7", "landed", "08:00"), stage("story-7", "claimed", "09:00")]
        warnings = self.warnings({"o/r#7": self.CLAIM}, log)
        self.assertEqual(1, len(warnings), warnings)
        self.assertIn("`kill 4242`", warnings[0])


class TestRunnerAlive(unittest.TestCase):
    def test_the_process_table_is_read_with_pgrep_full_command_so_the_caller_can_see_itself(self):
        with mock.patch.object(cmd_status.subprocess, "run", return_value=mock.Mock(returncode=0)) as run:
            self.assertTrue(cmd_status.runner_alive())
        pattern = "(^|/)olivercode (drain|dispatch)( |$)"
        self.assertEqual(["pgrep", "-fa", pattern], run.call_args.args[0])
        for line, drain in (("python3 -u /x/scripts/olivercode drain r --foreground", True), ("python3 -c sleep olivercode drain", False)):  # #1907
            with self.subTest(line=line):
                self.assertEqual(drain, bool(re.search(pattern, line)))

    def test_no_drain_or_dispatch_process_reads_as_not_alive(self):
        with mock.patch.object(cmd_status.subprocess, "run", return_value=mock.Mock(returncode=1)):
            self.assertFalse(cmd_status.runner_alive())

    def test_a_missing_pgrep_reads_as_not_alive(self):
        with mock.patch.object(cmd_status.subprocess, "run", side_effect=OSError):
            self.assertFalse(cmd_status.runner_alive())


class TestOwnerZone(unittest.TestCase):
    """#1486: every time status and watch print is in the owner's zone, watch opens with the current state, and Next Ready skips a claimed story."""

    def test_a_stage_line_is_stamped_with_its_row_time_in_the_owners_zone(self):
        row = stage("story-1395", "validating", "19:40", repo="oc-staging")
        self.assertEqual("14:40 EST #1395 in oc-staging: validating", cmd_status.watch_line(row, []))

    def test_timezone_local_prints_this_computers_zone(self):
        row = stage("story-1395", "validating", "19:40", repo="oc-staging")
        with mock.patch.object(local_config, "setting", return_value="local"), mock.patch.dict(os.environ, {"TZ": "Asia/Tokyo"}):
            time.tzset()
            try:
                line = cmd_status.watch_line(row, [])
            finally:
                os.environ["TZ"] = "America/New_York"  # the suite's pinned zone (tests/_support.py), so later tests keep Eastern times
                time.tzset()
        self.assertEqual("04:40 JST #1395 in oc-staging: validating", line)

    def test_landed_today_is_the_owners_local_date(self):
        log = [stage("story-1", "claimed", "02:00"), stage("story-1", "landed", "03:00", 60),
               stage("story-2", "claimed", "09:00"), stage("story-2", "landed", "10:00", 60)]
        self.assertEqual(["story-2"], [f["story"] for f in cmd_status.landed_today(cmd_status.landings(log), NOW.timestamp())])

    def test_next_ready_names_the_first_story_the_drain_can_start_with_no_live_claim(self):
        log = [queue([[1479, "P0 #1479 Staging CI passes again"], [1289, "P1 #1289 Next story"]])]
        self.assertEqual("P0 #1479 Staging CI passes again", cmd_status.next_ready(log, "o/r"))
        self.assertEqual("P1 #1289 Next story", cmd_status.next_ready(log, "o/r", {"o/r#1479": {"agent": "drain", "at": 0}}))
        self.assertEqual("P1 #1289 Next story", cmd_status.next_ready(log + [stage("story-1479", "landed", "09:00")], "o/r"))
        self.assertIsNone(cmd_status.next_ready(log, "o/other"))
        self.assertIsNone(cmd_status.next_ready([], "o/r"))

    def test_a_run_that_stopped_before_it_recorded_a_queue_leaves_the_next_ready_story_unknown(self):  # #1578
        old = [queue([[1479, "P0 #1479 Staging CI passes again"]], hhmm="08:00"), {**stage("run-r", "run-end", "08:30"), "landed": 0, "stopped": 0}]
        self.assertEqual("P0 #1479 Staging CI passes again", cmd_status.next_ready(old, "o/r"))
        self.assertIsNone(cmd_status.next_ready(old + [stage("run-r", "stopped", "09:00")], "o/r"))
        self.assertEqual("Next Ready: unknown until a drain runs.", cmd_status.next_line(cmd_status.next_ready(old + [stage("run-r", "stopped", "09:00")], "o/r")))
        self.assertEqual("P1 #1289 Next story", cmd_status.next_ready(old + [queue([[1289, "P1 #1289 Next story"]], hhmm="09:10")], "o/r"))

    def test_next_line_says_unknown_before_any_drain_and_nothing_left_when_the_drain_said_none(self):  # #1574
        self.assertEqual("Next Ready: unknown until a drain runs.", cmd_status.next_line(cmd_status.next_ready([], "o/r")))
        self.assertEqual("Next Ready: unknown until a drain runs.", cmd_status.next_line(cmd_status.next_ready([queue([], slug="o/other")], "o/r")))
        self.assertEqual("Next Ready: nothing is left to build.", cmd_status.next_line(cmd_status.next_ready([queue([])], "o/r")))
        self.assertEqual("Next Ready: P1 #1289 Next story.", cmd_status.next_line("P1 #1289 Next story"))

    def test_watch_opens_with_the_building_block_the_landings_and_next_ready_then_streams(self):
        log = [stage("story-7", "claimed", "09:00"), stage("story-5", "claimed", "08:00"), stage("story-5", "landed", "09:17", 120),
               queue([[7, "P0 #7 Building story"], [9, "P1 #9 First"]])]
        claims = {"o/r#7": {"agent": "drain", "at": NOW.timestamp() - 120}}
        lines = []
        with mock.patch.object(cmd_status, "run_log", return_value=log), mock.patch.object(cmd_status, "live_claims", return_value=claims):
            code = cmd_status.command_watch([], sleep=lambda s: None, out=lines.append, alive=lambda: False)
        self.assertEqual(0, code)
        self.assertTrue(lines[0].startswith("#7 is claimed but nothing is building. The claim clears by itself at "))
        self.assertTrue(lines[1].startswith("Last landed: #5 in r at 2026-11-22 04:17 EST. Building took"))
        self.assertEqual("Next Ready: P1 #9 First.", lines[2])
        self.assertEqual("No drain is running.", lines[-1])


class TestRunCount(unittest.TestCase):
    """#1570: status and both forms of watch count a run that restarted itself, and only the repo's own."""

    def test_status_and_both_watches_count_the_stories_landed_before_a_restart(self):
        def end(repo, hhmm, landed):
            return {**stage(f"run-{repo}", "run-end", hhmm, repo=repo), "slug": f"o/{repo}", "landed": landed, "stopped": 0}

        before = [end("r", "07:00", 9), stage("run-r", "restarting", "09:00"), end("r", "09:00", 4), end("other", "09:10", 7)]
        after = [queue([], hhmm="09:11"), end("r", "09:30", 0)]
        streamed, exited, log = [], [], list(before)
        with mock.patch.object(cmd_status, "run_log", side_effect=lambda: list(log)), mock.patch.object(cmd_status, "live_claims", return_value={}), \
                mock.patch.object(cmd_status, "runner_alive", return_value=False), mock.patch.object(cmd_status.run_lock, "active", return_value={}), \
                mock.patch("lib.cmd_drain.resolve_repo", return_value=Path("/x/r")), mock.patch("lib.cmd_drain.slug_of", return_value="o/r"):
            cmd_status.command_watch(["r"], sleep=lambda s: log.extend(after) if len(log) == len(before) else None, out=streamed.append, alive=lambda: True)
            status = cmd_status.live_lines(NOW, 1, "o/r", cmd_status.run_log(), "")
            cmd_status.command_watch(["r", "--until-exit"], out=exited.append, sleep=lambda s: None, alive=lambda: False)
        want = "Last run of o/r ended 2026-11-22 04:30 EST: 4 stories landed, 0 stopped."
        self.assertIn(want, status)
        self.assertEqual(want, streamed[-1])
        self.assertTrue(any("Last run of o/r ended" in s and "4 stories landed" in s for s in streamed))  # watch's opening block, before the new run ends
        self.assertEqual(1, len(exited))
        self.assertIn("nothing is left to build", exited[0])
        self.assertTrue(any("Next Ready for o/r: nothing is left" in s for s in status))  # the drain's queue of [] was recorded after the watch began
        self.assertTrue(any("Next Ready for o/r: unknown" in s for s in streamed))  # the opening block was read before any queue row
        self.assertFalse(any("queue" in line for line in status + streamed))

    def test_a_run_end_row_with_no_slug_is_matched_by_the_repos_name(self):
        log = [{**stage("run-r", "run-end", "09:00"), "landed": 2}, {**stage("run-other", "run-end", "09:10", repo="other"), "landed": 7}]
        self.assertIn("2 stories landed", cmd_status.last_run(log, "o/r")[0])
        self.assertEqual([], cmd_status.last_run(log, "o/none"))


class TestEachLineNamesItsRepo(unittest.TestCase):  # #1579
    def test_status_from_another_repos_checkout_names_the_next_and_last_run_of_each_running_repo(self):
        log = [queue([[9, "P1 #9 Mine"]], slug="o/cur", hhmm="09:00"), queue([], slug="o/other", hhmm="08:00"),
               {**stage("run-other", "run-end", "09:05", repo="other"), "slug": "o/other", "landed": 3, "stopped": 0}]
        count, fetch, lines = mock.Mock(return_value=1), mock.Mock(return_value=[]), []
        with mock.patch.object(cmd_status, "run_log", return_value=log), mock.patch.object(cmd_status, "live_claims", return_value={}), \
                mock.patch.object(cmd_status, "runner_alive", return_value=True), mock.patch.object(cmd_status, "running_slugs", return_value=["o/other"]), \
                mock.patch.object(cmd_status.run_lock, "active", return_value={}), mock.patch.object(cmd_status.gh_budget, "refusal", return_value=""):
            cmd_status.run("o/cur", count=count, fetch=fetch, now=NOW, out=lines.append, waiting=lambda: [])
        self.assertTrue(any("Next Ready for o/cur: P1 #9" in s for s in lines))
        self.assertTrue(any("Next Ready for o/other: nothing is left" in s for s in lines))
        self.assertTrue(any("Last run of o/other ended" in s and "3 stories landed" in s for s in lines))
        self.assertTrue(any("Last run of o/cur: none recorded" in s for s in lines))
        self.assertEqual((1, 1), (count.call_count, fetch.call_count))  # the GitHub reads are the page's own, none added for the other repo

    def test_running_slugs_reads_the_live_lock_files_and_skips_a_dead_one(self):
        now = NOW.timestamp()
        runs = temp_dir(self) / "runs"
        runs.mkdir()
        (runs / "o__live.json").write_text(json.dumps({"pid": os.getpid(), "since": now, "beat": now}))
        (runs / "o__dead.json").write_text(json.dumps({"pid": os.getpid(), "since": now - 7200, "beat": now - 7200}))
        with mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(runs.parent)}):
            self.assertEqual(["o/live"], cmd_status.running_slugs(now))

    def test_watch_names_its_repo_in_its_next_and_last_run_lines(self):
        log = [queue([[9, "P1 #9 Mine"]], slug="o/cur", hhmm="09:00"),
               {**stage("run-cur", "run-end", "09:30", repo="cur"), "slug": "o/cur", "landed": 1, "stopped": 0}]
        lines = []
        with mock.patch.object(cmd_status, "run_log", return_value=log), mock.patch.object(cmd_status, "live_claims", return_value={}), \
                mock.patch.object(cmd_status.run_lock, "active", return_value={}), mock.patch("lib.cmd_drain.resolve_repo", return_value=Path("/x/cur")), \
                mock.patch("lib.cmd_drain.slug_of", return_value="o/cur"):
            cmd_status.command_watch(["cur"], sleep=lambda s: None, out=lines.append, alive=lambda: False)
        self.assertTrue(any("Last run of o/cur ended" in s and "1 story landed" in s for s in lines))
        self.assertTrue(any("Next Ready for o/cur: P1 #9" in s for s in lines))


class TestWatchFollowsRestart(unittest.TestCase):
    """#1535: `watch REPO` keeps following a drain through its restart gap and says no drain runs only once no drain comes back."""

    def watch(self, batches, drain_alive):
        """Run the watch over a log that grows by one batch at each sleep. Returns the lines it printed, its exit code and the sleeps it took."""
        log, lines, steps = list(batches[0]), [], []

        def sleep(_seconds):
            steps.append(1)
            self.assertLess(len(steps), 60)
            log.extend(batches[len(steps)] if len(steps) < len(batches) else [])

        with mock.patch.object(cmd_status, "run_log", side_effect=lambda: list(log)), mock.patch.object(cmd_status, "activity", return_value=[]), \
                mock.patch.object(cmd_status, "live_claims", return_value={}), mock.patch.object(cmd_status.run_lock, "active", return_value={}), \
                mock.patch.object(cmd_status, "runner_alive", return_value=drain_alive), mock.patch("lib.cmd_drain.resolve_repo", return_value=Path("/x/r")), \
                mock.patch("lib.cmd_drain.slug_of", return_value="o/r"):
            code = cmd_status.command_watch(["r"], sleep=sleep, out=lines.append)
        return lines, code, len(steps)

    def test_the_gap_in_a_restart_is_followed_and_the_claimed_row_is_printed(self):
        restart = [stage("run-r", "restarting", "09:00"), stage("run-r", "run-end", "09:00")]
        quiet = [[] for _ in range(15)]
        lines, code, _ = self.watch([[], restart, *quiet, [stage("story-3", "claimed", "09:01")], [stage("story-3", "landed", "09:20", 60)],
                                     [stage("run-r", "run-end", "09:30")]], drain_alive=True)
        self.assertEqual(0, code)
        self.assertNotIn("No drain is running for r.", lines)
        self.assertTrue(any("#3" in line and "claimed" in line for line in lines))
        self.assertTrue(any("landed" in line for line in lines))

    def test_a_restart_that_never_comes_back_ends_with_no_drain_running_after_three_checks(self):
        lines, code, sleeps = self.watch([[], [stage("run-r", "restarting", "09:00"), stage("run-r", "run-end", "09:00")]], drain_alive=False)
        self.assertEqual(0, code)
        self.assertEqual("No drain is running for r.", lines[-1])
        self.assertEqual(3, sleeps)

    def test_a_run_end_that_does_not_follow_a_restart_prints_its_line_and_exits(self):
        end = stage("run-r", "run-end", "09:00")
        log_at_end = [end]
        lines, code, _ = self.watch([[], [end]], drain_alive=False)
        self.assertEqual(0, code)
        self.assertEqual([cmd_status.watch_line(end, log_at_end)], lines)


class TestWatchUntilExit(unittest.TestCase):
    """#1490: `watch REPO --until-exit` prints nothing while the drain runs and one line when it ends."""

    def watch(self, batches, alive=True):
        """Run the watch over a log that grows by one batch at each sleep. Returns the lines it printed and the sleeps it took."""
        log, lines, steps = list(batches[0]), [], []

        def sleep(_seconds):
            steps.append(1)
            self.assertEqual([], lines)
            self.assertLess(len(steps), 20)
            log.extend(batches[len(steps)] if len(steps) < len(batches) else [])

        with mock.patch.object(cmd_status, "run_log", side_effect=lambda: list(log)), mock.patch.object(cmd_status.run_lock, "active", return_value={}), \
                mock.patch.object(cmd_status, "runner_alive", return_value=False), mock.patch("lib.cmd_drain.resolve_repo", return_value=Path("/x/r")), \
                mock.patch("lib.cmd_drain.slug_of", return_value="o/r"):
            code = cmd_status.command_watch(["r", "--until-exit"], sleep=sleep, out=lines.append, alive=(lambda: True) if alive else None)
        self.assertEqual(0, code)
        return lines, len(steps)

    def end(self, hhmm, landed, stopped, **extra):
        return {**stage("run-r", "run-end", hhmm), "landed": landed, "stopped": stopped, **extra}

    def test_it_is_quiet_while_stories_land_and_stop_then_prints_the_counts_and_why(self):
        old = [self.end("08:00", 9, 9)]
        lines, _ = self.watch([old, [stage("story-1", "landed", "09:00")], [stage("story-2", "stopped", "09:05")], [self.end("09:10", 1, 1)]])
        self.assertEqual(["Last run of r ended 2026-11-22 04:10 EST: 1 story landed, 1 stopped. No story it could start was left.",
                          "Next: start the drain again without asking the owner: `olivercode drain r`."], "\n".join(lines).split("\n"))

    def test_a_run_that_restarts_is_followed_into_the_new_run_and_both_are_counted(self):
        lines, _ = self.watch([[], [stage("run-r", "restarting", "09:00"), self.end("09:00", 2, 0)], [stage("story-3", "claimed", "09:01")],
                               [self.end("09:30", 1, 1, reason="The run stopped for the usage limit: x.")]])
        self.assertEqual(["Last run of r ended 2026-11-22 04:30 EST: 3 stories landed, 1 stopped. The run stopped for the usage limit: x.",
                          "Next: wait for the usage limit or GitHub hold to clear, or diagnose the failure and file it; no owner step is needed."], "\n".join(lines).split("\n"))

    def test_a_drain_that_dies_with_no_run_end_row_is_counted_from_its_story_rows(self):
        log = [self.end("08:00", 9, 9), stage("story-1", "stopped", "09:00"), stage("story-1", "landed", "09:05"), stage("story-2", "stopped", "09:06"),
               stage("run-r", "stopped", "09:07")]
        lines, sleeps = self.watch([log], alive=False)
        self.assertEqual(3, sleeps)
        self.assertEqual(["Last run of r ended 2026-11-22 04:07 EST: 1 story landed, 1 stopped. It logged no run-end row, so no drain finished it.",
                          "Next: start the drain again without asking the owner: `olivercode drain r`."], "\n".join(lines).split("\n"))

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

    def test_a_run_a_github_hold_stopped_says_to_wait_for_the_hold_and_never_that_nothing_is_left(self):  # #1578
        hold = "The run stopped: GitHub has 100 GraphQL points left, under the shared reserve of 500, so gh calls hold until about 10:00. Queue the pending work."
        lines, _ = self.watch([[queue([[5, "P1 #5 Open story"]], hhmm="07:50"), self.end("08:00", 9, 0)],
                               [stage("run-r", "stopped", "09:00"), self.end("09:00", 0, 0, reason=hold)]])
        text = "\n".join(lines)
        self.assertEqual("Next: wait for GitHub's hold to lift, then start the drain again: `olivercode drain r`.", text.split("\n")[-1])
        self.assertNotIn("nothing is left to build", text)

    def test_when_only_owner_work_is_left_the_next_line_names_the_split_and_the_gated_stories_once(self):
        lines, _ = self.watch([[self.end("09:00", 2, 0, skipped={"5": "size", "9": "owner"})]], alive=False)
        self.assertEqual("Next: split #5, which needs splitting, and name #9 to the owner once, as owner-gated.", "\n".join(lines).split("\n")[-1])
        self.assertEqual(1, "\n".join(lines).count("#9 to the owner once"))

    def test_a_run_that_ended_before_the_watch_and_a_repo_with_no_run_each_print_one_line(self):
        self.assertEqual(1, len(self.watch([[self.end("08:00", 2, 0)]], alive=False)[0]))
        self.assertEqual(["No drain is running for r."], self.watch([[]], alive=False)[0])

    def test_until_exit_without_a_repo_is_a_usage_error(self):
        lines = []
        self.assertEqual(1, cmd_status.command_watch(["--until-exit"], out=lines.append))
        self.assertTrue(lines[0].startswith("Usage:"))


class TestBetweenRepos(unittest.TestCase):  # #1732
    """The repos beside each other in `status usage`, from the kept run log in a temporary OliverCode home."""

    START = datetime(2026, 11, 20, tzinfo=timezone.utc)

    def setUp(self):
        self.home = temp_dir(self)
        self.projects = temp_dir(self)
        self.enterContext(mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(self.home), "OLIVERCODE_FAILURE_LOG": str(self.home / "failures.log")}))
        self.oc = scratch_repo(temp_dir(self) / "OliverCode")
        self.enterContext(mock.patch.object(cmd_status, "OC_ROOT", self.oc))

    def repo(self, name: str, count: int = 10, build: int = 240, check: int = 100, cost: float | None = 0.2, first: int = 0, size: str = "S") -> list[dict]:
        """COUNT stories of repo NAME from number FIRST, story N landed N hours after START, each with one session that reports COST."""
        rows = []
        for n in range(first, first + count):
            def row(stage: str, seconds: int = 0, **extra):
                return {"story": f"story-{n}", "repo": name, "slug": f"o/{name}", "stage": stage, "at": f"{self.START + timedelta(hours=n):%Y-%m-%dT%H:%M:%SZ}",
                        "seconds": seconds, **extra}

            session = {"story": f"story-{n}", "slug": f"o/{name}", "round": 1, "input": 5, "cost_usd": cost, "at": row("building")["at"]}
            rows += [row("claimed", size=size), row("building"), session, row("validating", build), row("landing", check), row("landed", 60)]
        return rows

    def keep(self, *rows: list[dict]):
        write_log(self.home, [r for part in rows for r in part])

    def report(self, **kw) -> str:
        out = []
        self.assertEqual(0, cmd_status.usage_report(kw.pop("days", 7), now=(self.START + timedelta(days=3)).timestamp(), out=out.append,
                                                    projects=self.projects, **kw))
        return "\n".join(out)

    def between(self, *rows: list[dict]) -> list[str]:
        self.keep(*rows)
        return [line.strip() for line in self.report().split("Between your repos,")[1].split("\n\n")[0].splitlines()[1:]]

    def named(self, *rows: list[dict]) -> list[str]:
        return [line for line in self.between(*rows) if " far " in line]

    def test_each_repo_prints_its_median_time_to_land_cost_and_validation_time_with_counts_and_nothing_is_written_or_reached(self):
        self.keep(self.repo("a"), self.repo("b", count=12, build=300, cost=0.3), self.repo("b", count=2, size="M", first=20))

        def snapshot():
            return {str(p): (p.stat().st_mtime_ns, p.stat().st_size) for p in [self.home, *self.home.rglob("*")]}

        before = snapshot()
        with only_this_checkout(self.oc):
            text = self.report()
        for want in ("a, time to land for S stories: median 6.7 minutes over 10 stories.",
                     "a, cost per story for S stories: median $0.20 (API-price equivalent, not billed) over 10 stories.",
                     "a, validation time: median 100 seconds over 10 test runs.", "b, time to land for S stories: median 7.7 minutes over 12 stories.",
                     "b, cost per story for S stories: median $0.30 (API-price equivalent, not billed) over 12 stories.",
                     "b, time to land for M stories: median 6.7 minutes over 2 stories.", "b, validation time: median 100 seconds over 14 test runs."):
            self.assertIn(f"  {want}\n", text)
        self.assertLess(text.index("Confirmed rises"), text.index("Between your repos"))
        self.assertLess(text.index("Between your repos"), text.index("Scheduled tasks"))
        self.assertEqual(before, snapshot())

    def test_a_far_slower_repo_is_named_with_both_medians_counts_and_dates_whatever_the_period(self):
        rows = [self.repo("fast"), self.repo("slow", count=15, build=900)]
        line = ("slow is far slower than fast in time to land for S stories: median 17.7 minutes over 15 stories against 6.7 minutes over 10 stories, "
                "from 2026-11-19 to 2026-11-20.")
        self.assertEqual([line], self.named(*rows))
        for kw in ({"days": 1}, {"hours": 1}):
            self.assertIn(f"  {line}\n", self.report(**kw))

    def test_only_a_repos_newest_15_figures_are_compared(self):
        self.assertEqual([], self.named(self.repo("fast"), self.repo("slow", count=20, build=900), self.repo("slow", count=15, first=20)))
        self.assertIn("slow, time to land for S stories: median 6.7 minutes over 15 stories.", self.report())

    def test_validation_time_and_cost_per_story_are_each_named_on_their_own_line(self):
        found = self.named(self.repo("fast", check=60, cost=0.1), self.repo("slow", check=120, cost=0.35))  # each exactly at or just on its floor
        self.assertEqual(["slow costs far more than fast in cost per story for S stories: median $0.35 (API-price equivalent, not billed) over 10 stories "
                          "against $0.10 (API-price equivalent, not billed) over 10 stories, from 2026-11-19 to 2026-11-20.",
                          "slow is far slower than fast in validation time: median 120 seconds over 10 test runs against 60 seconds over 10 test runs, "
                          "from 2026-11-19 to 2026-11-20."], found)

    def test_each_of_two_slow_repos_is_compared_with_the_repo_whose_median_is_lowest(self):
        found = self.named(self.repo("a", check=400), self.repo("b", check=900), self.repo("c", check=100))
        validation = [line for line in found if "validation time" in line]
        self.assertEqual(["a is far slower than c", "b is far slower than c"], [line.split(" in ")[0] for line in validation])

    def test_a_repo_with_9_figures_is_left_out_and_one_repo_alone_is_called_nothing(self):
        found = self.between(self.repo("a"), self.repo("b", count=9, build=9000, check=900, cost=9.0))
        for name in ("time to land for S stories", "cost per story for S stories", "validation time"):
            self.assertIn(f"b, {name}: left out, since it holds 9 and needs 10.", found)
            self.assertIn(f"a, {name}: there is no other repo to compare it with.", found)
        self.assertEqual("None.", found[0])
        self.assertEqual([], [line for line in found if " far " in line])

    def test_a_gap_under_twice_under_the_floor_or_under_the_rank_score_names_no_repo(self):
        self.assertEqual([], self.named(self.repo("a", build=1000, check=100, cost=1.0), self.repo("b", build=2100, check=159, cost=1.9)))  # under 2 times
        self.assertEqual([], self.named(self.repo("a", build=60, check=20, cost=0.05), self.repo("b", build=300, check=79, cost=0.29)))  # under each floor
        mixed = [self.repo("a", 6, check=100), self.repo("a", 4, check=2000, first=6), self.repo("b", 4, check=100), self.repo("b", 6, check=700, first=4)]
        self.assertEqual([], self.named(*mixed))
        self.assertIn("b, validation time: median 700 seconds over 10 test runs.", self.report())

    def test_a_story_with_a_session_that_reports_no_cost_is_left_out_of_cost_per_story(self):
        unknown = {"story": "story-3-review", "slug": "o/a", "round": 1, "input": 5, "cost_usd": None, "at": "2026-11-20T03:00:00Z"}
        rows = self.repo("a", count=11)
        at = next(i for i, r in enumerate(rows) if r["story"] == "story-3" and r.get("stage") == "landed")
        found = self.between(rows[:at], [unknown], rows[at:])
        self.assertIn("a, cost per story for S stories: median $0.20 (API-price equivalent, not billed) over 10 stories.", found)
        self.assertIn("a, time to land for S stories: median 6.7 minutes over 11 stories.", found)

    def test_chat_builds_are_not_compared(self):
        chat = [{**r, "runner": "thread"} for r in self.repo("a")]
        self.assertEqual(["unknown, because no repo holds a figure."], self.between(chat))

    def test_neither_bug_intake_nor_the_digest_holds_the_comparison(self):
        rows = [self.repo("fast", count=45), self.repo("slow", count=45, build=900, check=900, cost=2.0)]
        self.assertEqual(3, len(self.named(*rows)))
        self.assertEqual([[], []], [intake.slowdowns(f"o/{name}")[1] for name in ("fast", "slow")])
        self.assertEqual([], cmd_status.digest_rises())
        self.assertEqual(([], []), cmd_status.confirmed_rises(cmd_status.kept_rows()))
        self.assertNotRegex(digest_text(self.home), "far slower|far more")

    def test_the_latest_daily_check_install_and_update_print_with_their_dates(self):
        def row(kind: str, day: int, **extra):
            return {"check": kind, "at": f"2026-11-{day}T12:00:00Z", **extra}

        self.keep([row("install", 18, code=0), row("install", 19, code=1, step="python"), row("update", 20, code=0), row("update", 17, code=1, step="pull"),
                   row("daily", 18, suite_exit=1, tests=40, health_failures=[], health_warnings=[]),
                   row("daily", 20, health_failures=["x"], health_warnings=["y", "z"])])
        latest = self.report().split("This computer, the latest of each from all kept rows:\n")[1]
        self.assertEqual("  Daily check on 2026-11-20: the suite was not run, 1 health failures, 2 warnings.\n"
                         "  Install on 2026-11-19: failed with exit 1 at step python.\n  Update on 2026-11-20: passed.", latest)
        self.keep([row("daily", 18, suite_exit=1, tests=40, health_failures=[], health_warnings=[])])
        latest = self.report().split("This computer, the latest of each from all kept rows:\n")[1]
        self.assertEqual("  Daily check on 2026-11-18: the suite failed, 40 tests, 0 health failures, 0 warnings.\n  Install: none recorded.\n"
                         "  Update: none recorded.", latest)
        self.assertEqual("Daily checks: 1 run, none ran the suite. Latest: the suite was not run, 0 health failures, 0 warnings.",
                         cmd_status.check_line([row("daily", 20, health_failures=[], health_warnings=[])]))


class TestRunReport(unittest.TestCase):  # #1662
    START = datetime(2026, 11, 22, 10, tzinfo=timezone.utc).timestamp()

    def record(self, **extra) -> dict:
        repos = [{"slug": f"o/{n}", "name": n, "path": f"/x/{n}", "why": "", "landed": 0} for n in ("a", "b")]
        return {"start": self.START, "ended": self.START + 3600, "why": "Every repo is done.", "goal": "", "release": "", "cap": 100.0, "spent": 2.5,
                "partial": False, "cap_reached": False, "repos": repos, **extra}

    def log(self) -> list[dict]:
        a = {"repo": "a"}
        return [
            {**stage("story-1", "claimed", "09:10", **a)}, {**stage("story-1", "landed", "09:20", **a)},  # before the run
            {**stage("story-5", "claimed", "10:01", **a)}, {**stage("story-5", "building", "10:01", **a)},
            {"story": "story-5", "round": 1, "slug": "o/a", "cost_usd": 2.5, "input": 10, "output": 20, "cache_read": 70, "cache_write": 0, "at": "2026-11-22T10:05:00Z"},
            stage("story-5", "validating", "10:06", 300, **a), stage("story-5", "landed", "10:09", 60, **a),
            stage("story-7", "claimed", "10:10", **a), {**stage("story-7", "stopped", "10:20", **a), "reason": "failed validation"},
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

    def part(self, text: str, heading: str) -> str:
        return text.split(f"## {heading}\n", 1)[1].split("\n## ", 1)[0]

    def test_the_five_parts_come_in_order_with_a_section_for_each_repo_and_a_total(self):
        text = self.report()
        order = [text.index(f"\n## {h}\n") for h in ("What we did", "Where we need you", "What is still open", "Speed and cost", "What changed on the computer")]
        self.assertEqual(order, sorted(order))
        for heading in ("What we did", "What is still open", "Speed and cost"):
            part = self.part(text, heading)
            self.assertIn("### o/a", part)
            self.assertIn("### o/b", part)
        self.assertIn("In all: 2 landed or closed and 1 stopped.", text)
        self.assertIn("In all: 5 open.", text)
        self.assertIn("### Total\nThis run:\n- Stories landed: 2.", text)

    def test_what_we_did_lists_the_runs_landings_and_what_the_record_holds_with_old_and_new_values(self):
        record = self.record()
        record["repos"][0].update(rewrites=[{"story": 3, "what": "new scenarios", "checked": True}], epics_closed=[{"story": 4}],
                                  changes=[{"story": 6, "field": "Priority", "old": "P2", "new": "P1", "checked": True}, {"story": 6, "field": "Size", "new": "S"},
                                           {"story": 6, "field": "Blocker", "old": "#935.", "new": "#936", "checked": True}])
        did = self.part(self.report(record), "What we did")
        a = did.split("### o/b")[0]
        for line in ("- Landed #5.", "- Stopped #7: failed validation.", "- Rewrote #3: new scenarios.", "- Closed epic #4 (unverified).",
                     "- Changed Priority on #6 from P2 to P1.", "- Changed Size on #6 from unknown to S (unverified).",
                     "- Changed Blocker on #6 from #935 to #936."):
            self.assertIn(line, a)
        self.assertNotIn("#1.", a)
        self.assertNotIn("#8", a)
        self.assertNotIn("Rewrote", did.split("### o/b")[1])

    def test_a_count_the_run_log_does_not_bear_out_is_unverified_and_so_is_the_goal(self):
        record = self.record(goal="clear the P1s")
        record["repos"][1]["landed"] = 4
        text = self.report(record)
        self.assertIn("The run record counts 4 landed and the run log names 1, so the count is unverified.", text)
        self.assertIn("Goal: clear the P1s. Verdict: unknown. The goal was not checked.", text)

    def test_the_goal_line_gives_the_reviewers_verdict_and_evidence_or_says_no_goal_was_stated(self):
        met = self.record(goal="clear the P1s", goal_check={"verdict": "met", "evidence": "#5 landed the P1 fix."})
        self.assertIn("Goal: clear the P1s. Verdict: met. #5 landed the P1 fix.", self.report(met))
        missed = self.record(goal="clear the P1s", goal_check={"verdict": "not met", "evidence": "No commit names a P1."})
        self.assertIn("Goal: clear the P1s. Verdict: not met. No commit names a P1.", self.report(missed))
        long = "#5 landed the P1 fix, then " + "the reviewer read each commit in turn, " * 5 + "and found none left."
        self.assertIn(f"Verdict: met. {long}", self.report(self.record(goal="clear the P1s", goal_check={"verdict": "met", "evidence": long})))
        capped = self.record(goal="clear the P1s", goal_check={"verdict": "unknown", "evidence": "The spending cap was reached, so no reviewer started."})
        self.assertIn("Verdict: unknown. The spending cap was reached, so no reviewer started.", self.report(capped))
        self.assertIn("No goal was stated.", self.report(self.record()))
        self.assertNotIn("unverified", self.report(met))

    def test_where_we_need_you_gives_what_waits_and_a_recommendation_or_says_unknown(self):
        long = "Which plan, given that " + "the team has asked for each option to be weighed again " * 3 + "and mail kiana@example.test waits?"
        queued = [{"id": 3, "step": "Pick a plan", "story": 7, "key": "policy-stop:o/a#7"},
                  {"id": 4, "step": "Sign in", "after": "publishes the page", "tab": "https://example.test/in", "recommend": "Use the team account"},
                  {"id": 5, "step": long, "story": 7, "key": "policy-stop:o/a#7"}, {"id": 6, "step": "Just ask."}]
        need = self.part(self.report(self.record(release="a patch release"), queued=queued), "Where we need you")
        self.assertIn(f"- Question 5: {long.replace('kiana@example.test', '(email left out)')} Waits on it: story #7 in o/a.", need)
        self.assertNotIn("kiana@", need)
        self.assertIn("- Question 6: Just ask.", need.splitlines())
        self.assertIn("- Question 3: Pick a plan. Waits on it: story #7 in o/a. Recommendation: unknown.", need)
        self.assertIn("Waits on it: publishes the page. Recommendation: Use the team account (unverified).", need)
        self.assertIn("- o/a#9 Nine: the run skipped it as owner-gated. Waits on it: #10. Recommendation: unknown.", need)
        self.assertIn("A release was allowed at the start: a patch release.", need)
        self.assertIn("Recommendation: unknown.", need.split("A release")[1])
        self.assertNotIn("#12", need)
        self.assertIn("Queued questions: unknown", self.part(cmd_status.build_report(self.record(), [], self.boards(), None, []), "Where we need you"))

    def test_still_open_lists_each_board_story_with_why_and_says_when_a_board_is_unread(self):
        boards = {**self.boards(), "o/b": (None, "the board could not be read over REST")}
        still = self.part(self.report(boards=boards, queued=[{"id": 1, "step": "x", "story": 11, "key": "policy-stop:o/a#11"}]), "What is still open")
        for line in ("- #7 Seven: the run stopped it: failed validation.", "- #9 Nine: it is owner-gated.", "- #10 Ten: it is blocked by open #9.",
                     "- #11 Eleven: it waits on your answer.", "- #12 Twelve: the run skipped it: it needs Status Ready (it is Backlog).",
                     "unknown, because they were not read from the board: the board could not be read over REST.", "so the total is unknown"):
            self.assertIn(line, still)
        self.assertIn("- #7 Seven: unknown, no record says why.", self.part(self.report(log=[]), "What is still open"))

    def test_speed_and_cost_shows_what_is_measured_and_reads_unknown_for_the_rest(self):
        cost = self.part(self.report(), "Speed and cost")
        self.assertIn("The run took 60 minutes.", cost)
        self.assertIn("Recorded spend: $2.50 (API-price equivalent, not billed), with a cap of $100.00.", cost)
        a, b = cost.split("### o/a")[1].split("### o/b")
        now, before = a.split("The same length of time before it")
        self.assertIn("Tokens: input 10, output 20, cache read 70", now)
        self.assertIn("building 5.0", now)
        self.assertIn("Stories landed: 1 since 2026-11-22.", before)
        self.assertIn("Tokens: unknown, no session usage is recorded.", before)
        self.assertIn("Tokens: unknown", b.split("### Total")[0])
        none = self.part(self.report(self.record(spent=0.0, partial=True), log=[stage("story-5", "landed", "10:09", repo="a")]), "Speed and cost")
        self.assertIn("Recorded spend: unknown", none)
        self.assertIn("Figures: unknown. The run log starts on 2026-11-22.", none)
        self.assertIn("the run log could not be read", cmd_status.build_report(self.record(), None, self.boards(), [], []))

    def test_a_reached_cap_is_said_with_the_cap_and_the_spend_marked_partial(self):
        cost = self.part(self.report(self.record(spent=105.0, partial=True, cap_reached=True)), "Speed and cost")
        self.assertIn("The run reached its spending cap of $100.00. Recorded spend: $105.00, partial since a cost is unknown", cost)

    def test_computer_changes_are_only_what_a_record_states(self):
        self.assertIn("- No record states a change.\nOnly a change that a record states is listed.", self.report())
        changed = self.part(self.report(self.record(computer=["The computer was kept awake"]), changes=["tidy: removed 2 merged and clean worktree(s)"]),
                            "What changed on the computer")
        self.assertIn("- The computer was kept awake.", changed)
        self.assertIn("unverified:\n- tidy: removed 2 merged and clean worktree(s).", changed)
        self.assertIn("A change no record states is not here.", changed)

    def test_the_maintenance_log_gives_only_the_fixes_made_during_the_run(self):
        home = temp_dir(self)
        with mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(home)}):
            self.assertEqual([], cmd_status.maintenance_changes(self.START, self.START + 3600))
            (home / "maintenance.log").write_text(
                "OliverCode maintain 2026-11-22T06:30:00Z (fixing)\n  [FIXED] links: old\n"
                "OliverCode maintain 2026-11-22T10:30:00Z (fixing)\n  [FIXED] tidy: removed a worktree\n  [REPORTED] tidy: a worktree kept\n  [NOT FIXED] state: a lock\n")
            self.assertEqual(["tidy: removed a worktree"], cmd_status.maintenance_changes(self.START, self.START + 3600))

    def test_it_is_narrow_and_holds_no_secret_or_email_address(self):
        address = "someone" + chr(64) + "example.com"
        secret = "gh" + "p_" + "a1" * 18
        boards = self.boards()
        boards["o/a"][0][0]["title"] = f"Mail {address} today"
        boards["o/a"][0][1]["title"] = "x" * 50 + " " + secret
        record = self.record(goal="password: hunter2", release=f"ask {address}")
        text = self.report(record, boards=boards, queued=[{"id": 1, "step": f"Use {secret}", "after": "token=abc123"}], changes=[f"links: {address}"])
        for leaked in (address, secret, secret[:12], "hunter2", "abc123"):
            self.assertNotIn(leaked, text)
        self.assertIn("(email left out)", text)
        self.assertNotIn("|", text)
        self.enterContext(mock.patch.object(cmd_status, "OC_ROOT", temp_dir(self)))  # #1863: no pattern file withholds the values and the report still finishes
        self.assertNotIn(address, self.report(record, boards=boards, changes=[f"links: {address}"]))

    def test_speed_and_cost_splits_each_repo_and_the_total_beside_the_earlier_period(self):  # #1661
        cost = self.part(self.report(self.record(held_seconds=3600, awake=True)), "Speed and cost")
        a, rest = cost.split("### o/a")[1].split("### o/b")
        total = rest.split("### Total")[1]
        for part in (a, rest.split("### Total")[0], total):
            now, before = part.split("The same length of time before it")
            for name in cmd_status.PARTS.values():
                self.assertIn(f"- {name}: time ", now)
                self.assertIn(f"- {name}: time unknown, tokens unknown, dollars unknown.", before)
        self.assertIn("- Keep-awake: time unknown, tokens unknown, dollars unknown.", a)
        self.assertIn("- Keep-awake: time 60 minutes, tokens unknown, dollars unknown.", total.split("The same length")[0])

    def test_the_board_read_marks_why_each_story_is_held_and_leaves_epics_out(self):
        issues = [{"number": 1, "body": "Work type: Epic", "labels": [{"name": "epic"}]},
                  {"number": 2, "body": "", "labels": [{"name": "owner-action"}], "author_association": "OWNER"},
                  {"number": 3, "body": "Blocked by: #2", "labels": [], "author_association": "OWNER", "status": "Ready", "size": "S"}]
        repo = {"slug": "o/a", "path": "/x/a"}
        with mock.patch.object(cmd_drain.Io, "list_open", return_value=issues), mock.patch.object(cmd_drain, "skip_reason", side_effect=[("other", "it is owner-gated"), ("", "")]):
            found, why = cmd_status.board_open(repo)
        self.assertEqual([(2, [], "it is owner-gated"), (3, [2], "it is blocked by open #2")], [(i["number"], i["blocked_by"], i["held"]) for i in found])
        with mock.patch.object(cmd_drain.Io, "list_open", return_value=None):
            self.assertEqual((None, "the board or the issues did not answer"), cmd_status.board_open(repo))


class TestWindowSplit(unittest.TestCase):  # #1661
    START = datetime(2026, 11, 22, 10, tzinfo=timezone.utc).timestamp()
    REPOS = [{"slug": "o/a", "name": "a"}, {"slug": "o/b", "name": "b"}]

    def setUp(self):
        self.projects = temp_dir(self)
        (self.projects / "p").mkdir()
        self.transcript("history", -600)  # the transcripts reach back past the window

    def at(self, minute: int) -> str:
        return f"{datetime.fromtimestamp(self.START + minute * 60, timezone.utc):%Y-%m-%dT%H:%M:%SZ}"

    def transcript(self, session: str, *minutes, cwd="/x/a", model="claude-sonnet-5-5"):
        path = self.projects / "p" / f"{session}.jsonl"
        path.write_text("\n".join(
            json.dumps({"type": "assistant", "cwd": cwd, "timestamp": self.at(m),
                        "message": {"id": f"{session}-{m}", "model": model, "usage": {"input_tokens": 1_000_000}}}) for m in minutes), encoding="utf-8")
        os.utime(path, (self.START + 3600, self.START + 3600))

    def call(self, kind: str | None, session: str | None, minute: int = 10, slug: str = "o/a", **extra) -> dict:
        row = {"story": "story-5", "round": 1, "slug": slug, "input": 500, "output": 0, "cost_usd": 2.0, "at": self.at(minute), **extra}
        return {**row, **({"kind": kind} if kind else {}), **({"session": session} if session else {})}

    def log(self, *rows) -> list[dict]:
        """A log whose first row and first session id are older than the window."""
        return [self.call("build", "older", -300), *rows]

    def split(self, rows, record=None) -> dict:
        return cmd_status.window_split([(self.START, self.START + 3600)], self.REPOS, rows, record, self.projects)[0]

    def lines(self, split: dict, slug: str = "") -> str:
        return "\n".join(cmd_status.split_lines(split["repos"][slug] if slug else split["total"], split["chats"]))

    def test_each_repo_and_the_total_show_each_part_and_a_logged_session_is_no_chat(self):
        for session, cwd in (("build", "/x/a"), ("read", "/x/a"), ("over", "/x/a")):
            self.transcript(session, 1, 4, cwd=cwd)
        self.transcript("chat", 20, 25, cwd="/x/_worktrees/a-7")
        self.transcript("chat-b", 30, cwd="/x/b/scripts")
        split = self.split(self.log(self.call("build", "build"), self.call("read", "read"), self.call("overhead", "over"),
                                    self.call("build", "other", slug="o/b")))
        a = self.lines(split, "o/a")
        self.assertIn("- Chats with subagents: time 5 minutes, tokens 2.0 million tokens, dollars $4.00 estimated at the rates of 2026-11-29.", a)
        for name in ("Builders", "Readers", "Drain overhead"):
            self.assertIn(f"- {name}: time 3 minutes, tokens 500 tokens, dollars $2.00.", a)
        self.assertIn("- All parts: time 14 minutes, tokens 2.0 million tokens (partial), dollars $10.00 (partial).", a)
        b = self.lines(split, "o/b")
        self.assertIn("- Builders: time unknown, tokens 500 tokens, dollars $2.00.", b)  # its transcript is gone
        self.assertIn("- Readers: time unknown, tokens unknown, dollars unknown.", b)
        total = self.lines(split)
        self.assertIn("- Chats with subagents: time 5 minutes, tokens 3.0 million tokens, dollars $6.00 estimated", total)
        self.assertIn("- Builders: time 3 minutes (partial), tokens 1,000 tokens, dollars $4.00.", total)
        self.assertIn("- Readers: time 3 minutes (partial), tokens 500 tokens (partial), dollars $2.00 (partial).", total)
        self.assertNotRegex(total + a + b, r"\$0\.00|tokens 0 ")

    def test_a_model_with_no_rate_and_a_missing_chat_transcript_read_unknown_and_partial(self):
        self.transcript("chat", 20, model="mystery")
        split = self.split(self.log())
        self.assertIn("tokens 1.0 million tokens, dollars unknown.", self.lines(split, "o/a").split("\n")[0])
        gone = {"story": "story-9", "repo": "a", "runner": "thread", "session": "gone", "round": 1, "at": self.at(30)}
        self.transcript("priced", 40)
        chats = self.lines(self.split(self.log(gone)), "o/a")
        self.assertIn("tokens 2.0 million tokens (partial), dollars $2.00 (partial) estimated", chats.split("\n")[0])
        self.assertIn("All parts: time under a minute (partial)", chats)

    def test_chats_are_unknown_before_session_ids_were_logged_or_beside_a_call_with_none(self):
        self.transcript("chat", 20)
        for rows, why in (([self.call("build", "late", 30)], "records session ids only from"), ([], "records no session id"),
                          (self.log(self.call("build", None)), "recorded tokens with no session id")):
            split = self.split(rows)
            self.assertIn(why, self.lines(split))
            self.assertIn("- Chats with subagents: time unknown, tokens unknown, dollars unknown.", self.lines(split))

    def test_a_row_with_no_kind_or_no_cost_and_a_log_that_starts_late_are_never_zero(self):
        old = self.lines(self.split(self.log(self.call(None, "x"))), "o/a")
        self.assertIn("- Builders: time unknown, tokens unknown, dollars unknown.", old)
        timed_out = self.call("build", "x", usage_unknown=True, input=0, cost_usd=None)
        mixed = self.lines(self.split(self.log(timed_out, self.call("build", "y"))), "o/a")
        self.assertIn("- Builders: time unknown, tokens 500 tokens (partial), dollars $2.00 (partial).", mixed)
        late = self.lines(self.split([self.call("build", "y", 30)]), "o/a")
        self.assertIn("- Builders: time unknown, tokens 500 tokens (partial), dollars $2.00 (partial).", late)

    def test_the_time_of_all_parts_leaves_out_the_held_time_that_overlaps_the_work(self):
        self.transcript("build", 1, 4)
        run = {"start": self.START, "ended": self.START + 3600, "held_seconds": 3600}
        lines = self.lines(self.split(self.log(self.call("build", "build")), run))
        self.assertIn("- Keep-awake: time 60 minutes,", lines)
        self.assertIn("- All parts: time 3 minutes (partial),", lines)

    def test_keep_awake_is_what_the_run_record_states_and_unknown_with_none(self):
        run = {"start": self.START, "ended": self.START + 3600}
        for record, want in ((None, "time unknown, tokens unknown, dollars unknown"), ({**run, "held_seconds": None}, "time unknown, tokens unknown"),
                             ({**run, "held_seconds": 0}, "time none held, tokens unknown, dollars unknown"),
                             ({**run, "held_seconds": 600, "held_tokens": 40, "held_cost_usd": 0.001}, "time 10 minutes, tokens 40 tokens, dollars under $0.01"),
                             ({**run, "ended": self.START + 1800, "held_seconds": 1800}, "time 30 minutes (partial)")):
            self.assertIn(f"- Keep-awake: {want}", self.lines(self.split(self.log(), record)))


if __name__ == "__main__":
    unittest.main()
