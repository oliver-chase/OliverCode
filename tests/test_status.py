"""`olivercode status`: open count, landing rate and projected zero date from gh REST, with no model call."""

import io
import os
import re
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))  # so `-m unittest tests.test_status` finds _support
from _support import NOW, REPO_ROOT, issue, queue, stage, temp_dir

sys.path.insert(0, str(REPO_ROOT / "scripts"))
from lib import cmd_drain, cmd_owner, cmd_status  # noqa: E402


class TestStatus(unittest.TestCase):
    def status(self, open_now, rows, slug="o/r"):
        out = io.StringIO()
        code = cmd_status.run(slug, count=lambda s, state: open_now, fetch=lambda s, since: rows, now=NOW, out=lambda t: out.write(t + "\n"),
                              waiting=lambda: [])
        return code, out.getvalue()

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

    def test_an_issue_closed_as_not_planned_is_not_counted_as_landed(self):
        rows = [issue("2026-11-01", "2026-11-20"), issue("2026-11-01", "2026-11-21", reason="not_planned")]
        _, text = self.status(5, rows)
        self.assertIn("0.1 stories landed per day", text)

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

    def test_the_board_line_and_the_run_log_appear_and_no_decisions_section(self):
        _, _, target = self.write([round_row(7), {"story": "#8", "stage": "built"}])  # a stage row is not shown, so it is not counted (#2076)
        body = target.read_text(encoding="utf-8")
        self.assertIn("o/r: 14 open.", body)
        self.assertIn("## Run log", body)
        self.assertIn("- #7 round 1 on claude-haiku-5-5", body)

    def test_no_origin_or_a_failed_read_writes_nothing_and_exits_one(self):
        for kwargs, said in (({"slug": None}, "no GitHub origin"), ({"open_now": None}, "were not read")):
            with self.subTest(said):
                code, text, target = self.write([], **kwargs)
                self.assertEqual(1, code)
                self.assertIn(said, text)
                self.assertFalse(target.exists())

    def test_a_run_log_row_carries_the_time_it_was_written(self):
        """#987: each row says when it was written, so the status line can tell a stalled builder from a slow one."""
        from lib import agent_loop
        agent_loop.log_round("story-7", 1, "m", {"stop": "end_turn"})
        row = cmd_status.run_log()[-1]
        self.assertRegex(row["at"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")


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


if __name__ == "__main__":
    unittest.main()
