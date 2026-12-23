"""Tests for the shared GitHub rate-limit budget: scripts/lib/gh_budget.py, its cost ledger gh_cost.py and the gh_guard and gh_watch hooks."""

import fcntl
import io
import json
import os
import re
import subprocess
import sys
import time
import unittest
from unittest import mock

from _support import REPO_ROOT, recorded_writes, run_hook, temp_dir

sys.path.insert(0, str(REPO_ROOT / "scripts"))
from lib import cmd_ghreplay, cmd_repo, failure_log, gh_budget, gh_cost, policy  # noqa: E402

sys.path.insert(0, str(REPO_ROOT / "scripts" / "hooks"))
import gh_guard  # noqa: E402

GUARD = REPO_ROOT / "scripts" / "hooks" / "pretool_guard.py"
WATCH = REPO_ROOT / "scripts" / "hooks" / "gh_watch.py"


def boom():
    raise OSError("no gh")


class Isolated(unittest.TestCase):
    hook_env: dict = {}
    points_floor = "0"

    def setUp(self):
        self.home = temp_dir(self)
        self.enterContext(mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(self.home), "OLIVERCODE_GH_POINTS_FLOOR": self.points_floor}))

    def hook(self, script, payload):
        env = {**os.environ, "OLIVERCODE_HOME": str(self.home), **self.hook_env}
        done = run_hook(script, payload, env=env)
        return json.loads(done.stdout)["hookSpecificOutput"] if done.stdout.strip() else None

    def seed(self, stamps):
        (self.home / "gh-writes.json").write_text(json.dumps(stamps))


class TestLimitHold(Isolated):
    def test_a_longer_hold_is_never_shortened(self):
        long = gh_budget.note_limit(seconds=1000)
        self.assertEqual(long, gh_budget.note_limit(seconds=10))


class TestWriteCap(Isolated):
    def test_a_share_set_above_the_machine_cap_stops_at_the_cap(self):
        with mock.patch.object(gh_budget, "WRITES_PER_HOUR", 2), mock.patch.object(gh_budget, "DRAIN_WRITES_PER_HOUR", 5):
            self.assertIn("Send fewer writes", gh_budget.reserve_write(lane="drain", count=3))

    def test_a_bad_budget_value_does_not_fail_the_import(self):
        with mock.patch.dict(os.environ, {"OLIVERCODE_GH_WRITES_PER_HOUR": "lots"}):
            self.assertEqual(7, gh_budget._env_int("OLIVERCODE_GH_WRITES_PER_HOUR", 7))


class TestWriteFigures(Isolated):
    """#1685: the machine may make 250 writes an hour, the drain 150 of them, and no more than 30 in any 60 seconds."""

    def test_the_machines_hour_is_250_and_the_second_write_is_refused_with_a_time(self):
        now = time.time()
        # 14 seconds apart over the hour (#1685), so no minute holds more than the cap of 30; the newest is 78 seconds old
        self.assertEqual({""}, {gh_budget.reserve_write(now=now - 3550 + 14 * i) for i in range(249)})
        self.assertEqual("", gh_budget.reserve_write(now=now))
        why = gh_budget.reserve_write(now=now)
        self.assertIn("would pass the cap of 250", why)
        self.assertIn(time.strftime("%H:%M", time.localtime(now - 3550 + 3600)), why)
        self.assertEqual(250, len(recorded_writes(self.home)))

    def test_thirty_writes_in_a_minute_refuse_one_more_in_any_lane_and_record_nothing(self):
        now = time.time()
        self.seed([now - 50 + i for i in range(30)])  # the hour has room
        for lane in ("", "drain"):
            with self.subTest(lane=lane):
                why = gh_budget.reserve_write(now=now, lane=lane)
                self.assertIn("in the last minute", why)
                seconds = int(re.search(r"Try again in (\d+) seconds", why).group(1))
                self.assertIn(seconds, (10, 11))  # the oldest write leaves the minute about 10 seconds from now, rounded up
                self.assertEqual(30, len(recorded_writes(self.home)))

    def test_one_command_holding_more_than_30_writes_is_refused_and_records_none(self):
        for lane in ("", "drain"):
            with self.subTest(lane=lane):
                why = gh_budget.reserve_write(lane=lane, count=31)
                self.assertIn("Send fewer writes per command", why)
                self.assertIn("31 GitHub writes", why)
        self.assertEqual([], recorded_writes(self.home))

class TestRecordedWrites(Isolated):
    """#1692: a write that must be sent is recorded and never refused, and the next write that can be refused counts it."""

    def replay(self, *commands, lane=""):
        for argv in commands:
            gh_budget.enqueue(["gh", *argv], cwd=str(self.home), lane=lane)
        sent = []
        gh_budget.replay(run=lambda a, c: sent.append(a) or subprocess.CompletedProcess(a, 0, "", ""))
        return sent

    def test_nothing_is_recorded_while_the_queue_waits(self):
        gh_budget.note_limit(resources=("graphql",), fetch=lambda: {})
        self.assertEqual([], self.replay(["issue", "close", "1"]))
        self.assertEqual([], recorded_writes(self.home))

    def test_a_rest_hold_sends_no_rest_write_and_keeps_it_queued(self):
        gh_budget.note_limit(resources=("rest",), fetch=lambda: {})
        rest = ["api", "-X", "POST", "repos/o/r/issues/1/comments", "-f", "body=a"]
        self.assertEqual([["gh", "issue", "close", "1"]], self.replay(rest, ["issue", "close", "1"]))
        self.assertEqual([["gh", *rest]], [r["argv"] for r in gh_budget._read()])

    def test_a_recorded_write_is_sent_at_the_cap_and_a_replay_holds_there(self):
        for name, seeded, lane in (("cap", [time.time() - 10] * 250, ""), ("share", [int(time.time()) - 10] * 150, "drain")):
            with self.subTest(name):
                self.seed(seeded)
                gh_budget.record_write(lane)
                self.assertEqual(len(seeded) + 1, len(recorded_writes(self.home)))
                self.assertEqual([], self.replay(["issue", "close", "1"], lane=lane))
                self.assertEqual(len(seeded) + 1, len(recorded_writes(self.home)))

    def test_a_replay_sends_at_most_the_minute_cap_and_the_next_run_continues(self):
        self.assertEqual(gh_budget.WRITES_PER_MINUTE, len(self.replay(*(["issue", "close", str(n)] for n in range(100)))))
        self.assertEqual(100 - gh_budget.WRITES_PER_MINUTE, len(gh_budget._read()))

    def check_first_fit(self, now, free_at, lane=""):
        """A write is refused until `free_at`, which the refusal names, and passes then."""
        before = recorded_writes(self.home)
        why = gh_budget.reserve_write(now=now, lane=lane)
        self.assertIn(f"after about {time.strftime('%H:%M', time.localtime(free_at))}", why)
        self.assertTrue(gh_budget.reserve_write(now=free_at - 1, lane=lane))
        self.assertEqual(before, recorded_writes(self.home))
        self.assertEqual("", gh_budget.reserve_write(now=free_at, lane=lane))
        return why

    def test_over_the_cap_the_time_named_is_the_first_at_which_the_write_fits(self):
        now = float(int(time.time()))
        stamps = [now - 3500 + 13 * i for i in range(260)]  # 11 must leave before one more is under 250
        self.seed(stamps[::-1])  # the order they were recorded in does not matter
        self.assertIn("made 260 GitHub writes", self.check_first_fit(now, stamps[10] + 3600))

    def test_over_both_the_cap_and_the_share_the_later_time_is_named(self):
        now = float(int(time.time()))
        others = [now - 3590 + i for i in range(100)]  # the oldest writes, so the cap has room long before the share
        drain = [int(now) - 3000 + 10 * i for i in range(160)]
        self.seed(others + drain)
        self.assertIn("The drain has made 160", self.check_first_fit(now, drain[10] + 3600, lane="drain"))


class TestCallCap(Isolated):
    def test_calls_up_to_the_cap_pass_and_the_next_names_the_seconds_to_wait(self):
        with mock.patch.object(gh_budget, "CALLS_PER_MINUTE", 2):
            now = time.time()
            self.assertEqual(["", ""], [gh_budget.reserve_call(now=now) for _ in range(2)])
            self.assertIn("Try again in 60 seconds", gh_budget.reserve_call(now=now))

    def test_a_refusing_run_past_the_cap_starts_no_gh(self):
        with mock.patch.object(gh_budget, "CALLS_PER_MINUTE", 1), mock.patch.object(gh_budget.subprocess, "run") as ran:
            gh_budget.reserve_call()
            done = gh_budget.run(["api", "x"], refuse=True)
        self.assertEqual(1, done.returncode)
        self.assertIn("Try again in", done.stderr)
        ran.assert_not_called()

    def test_the_guard_refuses_a_gh_call_past_the_cap(self):
        with mock.patch.dict(os.environ, {"OLIVERCODE_GH_CALLS_PER_MINUTE": "1"}):
            first = self.hook(GUARD, {"tool_input": {"command": "gh api repos/o/r/issues/1"}})
            second = self.hook(GUARD, {"tool_input": {"command": "gh api repos/o/r/issues/1"}})
        self.assertIsNone(first)
        self.assertIn("gh calls in the last minute", second["permissionDecisionReason"])

class TestPointsReserve(Isolated):
    points_floor = "500"

    def test_another_agents_spend_is_seen_on_the_next_call(self):
        readings = iter([{"remaining": 4000, "reset": time.time() + 600}, {"remaining": 120, "reset": time.time() + 600}])
        self.assertEqual("", gh_budget.points_refusal(fetch=lambda: next(readings)))
        later = time.time() + gh_budget.REREAD_SECONDS + 1
        self.assertIn("120", gh_budget.points_refusal(fetch=lambda: next(readings), now=later))
        self.assertEqual([], list(readings))  # both calls read GitHub, so no reading is left over

    def test_a_reading_saved_seconds_ago_needs_no_new_read(self):
        now = time.time()
        gh_budget.points_reading(lambda: {"remaining": 4000, "reset": now + 600}, now, fresh=True)
        low = mock.Mock(return_value={"remaining": 100, "reset": now + 600})
        self.assertEqual("", gh_budget.points_refusal(fetch=low, now=now + 1))
        low.assert_not_called()

    def low_reading(self):
        (self.home / "gh-points.json").write_text(json.dumps({"at": time.time(), "remaining": 50, "reset": time.time() + 600}))
        self.hook_env = {"OLIVERCODE_GH_POINTS_FLOOR": "500", "OLIVERCODE_GH_PROBE": "0"}  # PROBE 0 reads the saved reading, not a live gh call

class TestHooks(Isolated):
    def test_a_mixed_git_and_gh_command_refuses_only_the_gh_step_while_held(self):
        gh_budget.note_limit()
        out = self.hook(GUARD, {"tool_input": {"command": "git add a.txt && gh issue close 5 && git status; git log\ncd x; gh pr list"}})
        self.assertEqual("ask", out["permissionDecision"])
        run = subprocess.run(["bash", "-c", out["updatedInput"]["command"].replace("git add a.txt", "echo ADD").replace("git status", "echo STATUS")
                              .replace("git log", "echo LOG").replace("cd x", "true")], capture_output=True, text=True)
        self.assertIn("ADD", run.stdout)
        self.assertNotIn("STATUS", run.stdout)  # a step joined to the refused gh step by && is skipped
        self.assertIn("LOG", run.stdout)  # a step after a semicolon still runs
        self.assertEqual(2, run.stderr.count("until about"))

    def test_the_free_rate_limit_query_and_other_commands_always_pass(self):
        gh_budget.note_limit()
        self.assertIsNone(self.hook(GUARD, {"tool_input": {"command": "gh api rate_limit"}}))
        self.assertIsNone(self.hook(GUARD, {"tool_input": {"command": "ls -la"}}))

    def test_writes_count_against_the_cap_and_reads_do_not(self):
        with mock.patch.dict(os.environ, {"OLIVERCODE_GH_WRITES_PER_HOUR": "1"}):
            self.assertIsNone(self.hook(GUARD, {"tool_input": {"command": "gh issue list"}}))
            self.assertIsNone(self.hook(GUARD, {"tool_input": {"command": "gh issue close 5"}}))
            out = self.hook(GUARD, {"tool_input": {"command": "gh issue comment 6 -b hi"}})
        self.assertEqual("deny", out["permissionDecision"])
        self.assertIn("writes in the last hour", out["permissionDecisionReason"])

class TestOnlyARealRefusalHolds(Isolated):
    """#1683: a hold starts from an error gh or its API reports, never from printed or quoted text."""

    OWN = "gh: API rate limit exceeded for user ID 1. (HTTP 403)"
    GRAPHQL = "GraphQL: API rate limit already exceeded for user ID 1."
    SECONDARY = "gh: You have exceeded a secondary rate limit. (HTTP 403)"
    BODY = ('{"message":"API rate limit exceeded for user ID 1.",'
            '"documentation_url":"https://docs.github.com/rest/rate-limit","status":"403"}')
    SAMPLES = (OWN, GRAPHQL, "HTTP 429: secondary rate limit", BODY,
               f'   146\t    "tool_response": {{"stderr": "{OWN}"}}', "    {'code': 1, 'err': 'HTTP 403: API rate limit exceeded'},")

    def watch(self, command, output, failed=False, cwd=""):
        """(whether REST is held, whether GraphQL is held) after the hook reads one finished call."""
        gh_budget.clear()
        payload = {"tool_input": {"command": command}, "cwd": cwd or str(self.home)}
        if failed:
            payload.update(hook_event_name="PostToolUseFailure", error=f"Exit code 1\n{output}")
        else:
            payload["tool_response"] = {"stdout": output, "stderr": ""}
        self.hook(WATCH, payload)
        return bool(gh_budget.blocked_until("rest")), bool(gh_budget.blocked_until("graphql"))

    def test_each_refusal_line_holds_the_resource_it_names(self):
        for line, command, held in ((self.OWN, "gh api repos/o/r/issues", (True, False)), (self.OWN, "gh issue list", (False, True)),
                                    (self.GRAPHQL, "gh issue list", (False, True)),
                                    ("HTTP 403: API rate limit exceeded (https://api.github.com/graphql)", "gh issue list", (False, True)),
                                    ("HTTP 429: You have exceeded a secondary rate limit.", "gh issue list", (True, True)),
                                    ("HTTP 429: abuse detection mechanism triggered", "gh issue list", (True, True)),
                                    (self.BODY, "gh api repos/o/r/issues", (True, False)),
                                    (self.BODY + self.OWN, "gh api repos/o/r/issues", (True, False)),
                                    ("}" + self.OWN, "gh api repos/o/r/issues", (True, False)),
                                    ('{"errors":[{"type":"RATE_LIMIT","code":"graphql_rate_limit"}]}', "gh api graphql -f query=x", (False, True))):
            for failed in (False, True):
                with self.subTest(line=line, command=command, failed=failed):
                    self.assertEqual(held, self.watch(command, f"some output\n{line}", failed))

    def test_a_script_refusal_holds_alone_or_after_the_words_of_the_action(self):
        for line in (self.GRAPHQL, f"gh project field-list failed: {self.GRAPHQL}", f"batch_project: {self.GRAPHQL}; work stays queued",
                     f"complete_story: #5: status write failed ({self.GRAPHQL}); already done: nothing",
                     f"log_action: the comment on o/r#5 was not posted: {self.GRAPHQL}",
                     'gh api graphql -f query={ node(id: "PVTSSF_x") { ... on ProjectV2SingleSelectField { options { id name } } } }'
                     f" failed: {self.GRAPHQL}"):
            for failed in (False, True):
                with self.subTest(line=line, failed=failed):
                    self.assertEqual((False, True), self.watch("python3 sync.py", line, failed))
        self.assertEqual((False, True), self.watch("gh pr create --fill 2>&1 | tail -1", f"pull request create failed: {self.GRAPHQL}"))

    def test_a_file_a_step_names_without_printing_the_line_never_hides_the_refusal(self):
        (self.home / "saved.log").write_text("\n".join(("first", self.OWN, *map(str, range(20)))) + "\n")
        for read in ("wc -l saved.log", "ls saved.log", "test -f saved.log", "git log saved.log", "head -1 saved.log",
                     "head -n 1 saved.log", "tail -3 saved.log", "tail -n +3 saved.log", "sed -n 1p saved.log",
                     "sed -n '3,$p' saved.log", "grep -c limit saved.log", "grep -q limit saved.log",
                     "cat saved.log > copy.log"):
            with self.subTest(read=read):
                self.assertEqual((True, False), self.watch(f"{read} && gh api repos/o/r/issues", self.OWN, failed=True))
        for read in ("head -2 saved.log", "head -n -3 saved.log", "tail -n +2 saved.log", "sed -n 1,5p saved.log",
                     "grep limit saved.log", "cat saved.log 2>/dev/null"):
            with self.subTest(read=read):
                self.assertEqual((False, False), self.watch(f"{read} && gh api repos/o/r/issues", self.OWN))

    def test_a_failed_call_is_costed_too(self):
        (self.home / "gh-points.json").write_text(json.dumps({"at": time.time(), "remaining": 4000, "reset": 0, "rest": 4900}))
        gh_cost.note_before("f1", fetch=lambda: {"remaining": 4000, "reset": 0, "rest": 4900})
        self.hook_env = {"OLIVERCODE_GH_PROBE": "0"}
        self.hook(WATCH, {"tool_input": {"command": "gh issue view 9"}, "tool_use_id": "f1", "error": "Exit code 1\nnot found"})
        self.assertIn("gh issue view 9", (self.home / gh_cost.COST_LOG).read_text())


class TestCostLog(Isolated):
    points_floor = "500"

    def setUp(self):
        super().setUp()
        # The readings are cached for POINTS_TTL, so a zero TTL makes each call read the figures its test gives it.
        self.enterContext(mock.patch.object(gh_budget, "POINTS_TTL", 0))
        # The report asks GitHub for its own count, so a test that reads the report gives GitHub a figure too.
        self.enterContext(mock.patch.object(gh_budget, "_fetch_points", return_value={"remaining": 3950, "reset": time.time() + 600, "rest": 4900, "limit": 9000}))

    def points(self, left, rest=None, reset=0):
        return lambda: {"remaining": left, "reset": reset, **({} if rest is None else {"rest": rest})}

    def test_readings_from_two_counters_are_neither_charged_nor_held(self):
        """A drop between readings that name different resets came from two counters, so it is not spend and holds no session."""
        gh_cost.note_before("c", fetch=self.points(4000, reset=1000), now=100)
        gh_cost.note_after("c", "busy", "gh x", fetch=self.points(1000, reset=2000), now=101)  # 3000 down, another counter
        gh_cost.note_before("q", fetch=self.points(2000, reset=2000), now=102)
        gh_cost.note_after("q", "quiet", "gh x", fetch=self.points(1990, reset=2000), now=103)  # 10 down, the same counter
        rows = {r["session"]: r["points"] for r in gh_cost._read_rows(104, 3600)}
        self.assertEqual({"busy": 0, "quiet": 10}, rows)
        self.assertEqual("", gh_cost.share_refusal("busy", now=110, fetch=self.points(1000, reset=2000)))

    def test_spend_before_the_last_reset_does_not_count(self):
        # GitHub's hour last reset at 2000 and resets next at 5600, so the rows at 1500 are from the hour before.
        for key, session, t, left in (("old", "busy", 1500, 2000), ("q", "quiet", 2100, 4990), ("new", "busy", 2200, 4990)):
            gh_cost.note_before(key, fetch=self.points(5000), now=t - 1)
            gh_cost.note_after(key, session, "gh x", fetch=self.points(left), now=t)
        self.assertEqual("", gh_cost.share_refusal("busy", now=5000, fetch=self.points(2000, reset=5600)))

    def test_one_active_session_may_use_the_whole_budget(self):
        gh_cost.note_before("a", fetch=self.points(5000), now=100)
        gh_cost.note_after("a", "solo", "gh x", fetch=self.points(400), now=101)  # 4600 spent, over the 4500 share a lone session would have
        self.assertEqual("", gh_cost.share_refusal("solo", now=102, fetch=self.points(400)))

class TestPointsReading(Isolated):
    def test_a_call_costs_one_read_before_and_one_after_and_the_refusal_check_shares_the_before(self):
        with mock.patch.object(gh_budget, "_fetch_points", return_value={"remaining": 4000, "reset": 0, "rest": 4900}) as fetch:
            gh_budget.points_refusal(now=200)
            gh_cost.note_before("a", now=202)
            self.assertEqual(1, fetch.call_count)
            gh_cost.note_after("a", "s1", "gh x", now=202)
            self.assertEqual(2, fetch.call_count)
            gh_cost.note_before("late", now=202 + gh_budget.POINTS_TTL + 1)
            self.assertEqual(3, fetch.call_count)


class TestGuardCheck(Isolated):
    def test_a_gh_call_that_may_run_is_costed_under_its_tool_call_id_and_other_commands_are_not(self):
        for command, tool_id, costed in (("gh issue list", "t1", True), ("gh api repos/o/r/issues/5", "t4", True),
                                         ("grep -n LIMIT_TEXT scripts/lib/gh_budget.py", "t2", False)):
            with self.subTest(command=command), mock.patch.object(gh_cost, "note_before") as noted:
                self.assertEqual("", gh_guard.check({"tool_input": {"command": command}, "session_id": "s", "tool_use_id": tool_id}))
                if costed:
                    noted.assert_called_once_with(tool_id)
                else:
                    noted.assert_not_called()

    def test_a_held_call_is_refused_and_not_costed(self):
        gh_budget.note_limit()
        with mock.patch.object(gh_cost, "note_before") as noted:
            self.assertTrue(gh_guard.check({"tool_input": {"command": "gh issue list"}, "tool_use_id": "t3"}))
        noted.assert_not_called()


class TestUsesGh(unittest.TestCase):
    def test_text_that_only_names_gh_is_no_gh_call(self):
        for command in ("python3 - <<'EOF'\ngh issue list\ncheck_board_hygiene.py --config x\nEOF", "sed -n 1,20p skills/backlog/scripts/complete_story.py",
                        "grep -n def skills/backlog/scripts/check_board_hygiene.py && ls", "python3 skills/backlog/scripts/batch_project.py --input w.json"):
            self.assertFalse(policy.uses_gh(command), command)


class TestIsWrite(unittest.TestCase):
    def test_each_command_is_sorted_into_a_write_or_a_read(self):
        """#899: release, repo, review, workflow and label calls change GitHub, so each counts against the write budget."""
        writes = ("cd x && python3 skills/backlog/scripts/log_action.py --story 1", "gh -R o/r issue close 3", 'bash -c "gh pr merge 1"',
                  "olivercode backlog-setup --apply", "gh release create v1", "gh repo delete o/r --yes", "gh pr review 3 --approve",
                  "gh workflow run ci.yml", "gh label create bug", "gh -R o/r release delete v1", "gh run rerun 9", "x=$(gh pr merge 12)",
                  "echo `gh pr merge 12`", "gh api repos/o/r/issues/1 --method=PATCH", "gh api repos/o/r/issues --input body.json",
                  'gh api graphql -f query="mutation{ x }"', "gh api repos/o/r/issues/$(cat n) -X PATCH",
                  "gh api repos/o/r/issues/`cat n` -X PATCH", "gh api `cat path` -X PATCH", "bash -o pipefail -ec 'gh issue close 1'",
                  "bash <<EOF\ngh pr merge 1\nEOF", "gh api x -XDELETE", "gh api x -XPOST", "gh api x --field=k=v", "gh api x -fk=v",
                  "gh project item-archive 1", "gh project link 1", "gh project field-create 1",
                  "gh project delete 1", "gh project close 4", "gh project field-delete 1", "gh project copy 1", "gh issue pin 3",
                  "gh issue unpin 3", "gh issue unlock 3", "gh issue develop 3", "gh pr lock 3", "gh pr update-branch 3",
                  "gh repo fork a/b", "gh repo sync", "gh run delete 9", 'eval "gh pr merge 1"',
                  "bash -c 'bash -c \"bash -c \\\"gh pr merge 1\\\"\"'")
        reads = ("cat skills/backlog/scripts/log_action.py", "shasum scripts/complete_story.py", "gh -R o/r issue list", "gh release list", "gh repo view o/r", "gh pr view 3",
                 "gh workflow list", "gh label list", "gh api repos/o/r --method=GET", "bash script.sh -c 'gh pr merge 1'", 'gh api graphql -f query="{ repository(owner: \\"o\\") { id } }"')
        self.assertEqual([], [c for c in writes if gh_guard.count_writes(c) != 1], "these should be writes")
        self.assertEqual([], [c for c in reads if gh_guard.count_writes(c) != 0], "these should be reads")


class TestEveryWriteIsCounted(Isolated):
    """#1679: each write a command holds is counted, and a command whose number of writes cannot be read is refused."""

    THREE = ("gh issue close 1 && gh issue close 2 && gh issue close 3", "gh issue close 1; gh issue close 2; gh issue close 3",
             "gh issue close 1\ngh issue close 2\ngh issue close 3",
             'gh issue comment 1 -b "two\nlines; here"  # don\'t stop\ngh issue close 2 2>&1 | cat\nn="$(gh issue create -t x)"')

    def recorded(self):
        return len(recorded_writes(self.home))

    def ran(self, command, cwd=""):
        """(the refusal, the writes it recorded) for one command on an empty hour."""
        for name in ("gh-writes.json", "gh-calls.json"):
            (self.home / name).unlink(missing_ok=True)
        return gh_guard.refusal(command, cwd=str(cwd)), self.recorded()

    def test_a_command_without_room_is_refused_and_records_nothing(self):
        now = time.time()
        with mock.patch.object(gh_budget, "WRITES_PER_HOUR", 4):
            gh_budget.reserve_write(now=now - 600)
            gh_budget.reserve_write(now=now - 300)
            why = gh_guard.refusal(self.THREE[0])
            self.assertIn(f"Write again after about {time.strftime('%H:%M', time.localtime(now + 3000))}", why)
            self.assertEqual(2, self.recorded())
            self.assertIn("Send fewer writes", gh_budget.reserve_write(count=5))

    def test_a_write_in_a_loop_or_through_xargs_is_refused(self):
        for command in ("for n in 1 2; do gh issue close $n; done", "while read n; do gh issue close $n; done < list",
                        "for n in 1 2\ndo\n  gh issue close $n\ndone", "until gh pr merge 1; do :; done", "cat list | xargs gh issue close",
                        "cat list | xargs -I {} -P 4 gh issue close {}", "xargs -n1 sh -c 'gh issue close $0' < list",
                        'bash -c "for n in 1 2; do gh issue close $n; done"', 'for n in 1 2; do x="$(gh issue create -t $n)"; done',
                        "git status && for n in 1 2; do gh issue close $n; done", "function f { while true; do gh issue close 1; done; }"):
            with self.subTest(command=command):
                why, count = self.ran(command)
                self.assertIn("Send one write per command", why)
                self.assertEqual(0, count)
        out = self.hook(GUARD, {"tool_input": {"command": "git status && cat list | xargs gh issue close"}})
        self.assertEqual("deny", out["permissionDecision"])
        why, count = self.ran("gh project item-edit --id x --field-id y --text z")  # a per-field card edit is refused too
        self.assertIn("per-field `gh project item-edit`", why)
        self.assertEqual(0, count)

    def test_an_untracked_shell_script_that_writes_is_refused_and_a_tracked_one_runs(self):
        repo = temp_dir(self)
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        loose = temp_dir(self)
        for folder in (repo, loose):
            (folder / "w.sh").write_text("#!/bin/bash\nfor n in 1 2; do\n  gh issue close $n\ndone\n")
            (folder / "r.sh").write_text("gh issue list\n")
            (folder / "p.py").write_text("#!/usr/bin/env python3\n# gh issue close 1\ngh issue close 1\n")
        refused = ("bash w.sh", "sh -eu ./w.sh", "bash -o pipefail w.sh", "source w.sh", "./w.sh", f"cd {loose} && zsh w.sh",
                   f"git status && bash {loose}/w.sh", "bash w.sh -c prod", "sh -e w.sh -c 'echo ok'", "./w.sh -c prod",
                   "cat > new.sh <<'EOF'\ngh issue close 1\nEOF\nbash new.sh")
        for folder in (repo, loose):
            for command in refused:
                with self.subTest(command=command, folder=folder):
                    self.assertIn("Send one write per command", self.ran(command, folder)[0])
            for command in ("bash r.sh", "bash -n w.sh", "cat w.sh", "./p.py", "bash missing.sh"):
                with self.subTest(passes=command, folder=folder):
                    self.assertEqual(("", 0), self.ran(command, folder))
        subprocess.run(["git", "-C", str(repo), "add", "w.sh"], check=True)
        self.assertEqual(("", 0), self.ran("bash w.sh", repo))
        out = self.hook(GUARD, {"tool_input": {"command": "bash w.sh"}, "cwd": str(loose)})
        self.assertEqual("deny", out["permissionDecision"])

    def test_one_write_counts_once_and_reads_count_nothing_even_in_a_loop(self):
        self.assertEqual(("", 1), self.ran("gh issue list && gh issue close 1 && gh issue view 1"))
        self.assertEqual(("", 1), self.ran("for n in 1 2; do gh issue view $n; done; gh issue close 1"))
        for command in ("for n in 1 2; do gh issue view $n; done", "cat list | xargs -n1 gh issue view",
                        "while true; do gh pr view 1; done", "gh issue list # gh issue close 1",
                        "git commit -m 'Count `gh issue close` and $(gh pr merge)'"):
            with self.subTest(command=command):
                self.assertEqual(("", 0), self.ran(command))


class TestReplay(Isolated):
    """#1045: the replay sends each queued write once, keeps a failed one and counts its failures, and moves a write that keeps
    failing to the owner queue. A write queued during a replay is never lost."""

    def queue(self, *numbers):
        for n in numbers:
            gh_budget.enqueue(["gh", "issue", "close", str(n)], cwd=str(self.home))

    def rows(self):
        path = self.home / gh_budget.QUEUE
        return [json.loads(line) for line in path.read_text().splitlines() if line.startswith("{")] if path.exists() else []

    def test_a_sent_write_is_never_sent_again_and_a_failed_one_is_retried(self):
        with self.assertRaises(ValueError):  # only a gh command is queued
            gh_budget.enqueue(["rm", "-rf", str(self.home)], cwd=str(self.home))
        self.assertEqual([], self.rows())
        self.queue(1, 2, 3)
        with (self.home / gh_budget.QUEUE).open("a", encoding="utf-8") as fh:
            fh.write("not json\n")  # a line no reader takes stays through every rewrite
        calls = []

        def run(argv, cwd):
            calls.append(argv[-1])
            return subprocess.CompletedProcess([], 1 if argv[-1] == "3" else 0, "", "boom")

        gh_budget.replay(run=run)
        gh_budget.replay(run=run)
        self.assertEqual(["1", "2", "3", "3"], calls)
        (row,) = self.rows()
        self.assertEqual("3", row["argv"][-1])
        self.assertEqual(2, row["attempts"])
        self.assertIn("not json", (self.home / gh_budget.QUEUE).read_text())
        self.assertEqual(1, row["v"])

    def test_a_replay_that_starts_while_another_runs_sends_nothing(self):
        self.queue(1)
        calls = []
        with open(self.home / gh_budget.REPLAY_LOCK, "a+") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            report = gh_budget.replay(run=lambda a, c: calls.append(a) or subprocess.CompletedProcess([], 0, "", ""))
        self.assertIn("Another replay", report)
        self.assertEqual([], calls)
        self.assertEqual(1, len(self.rows()))

    def test_a_rate_limit_stops_the_run_and_counts_no_failure(self):
        self.queue(1, 2)
        calls = []
        limited = subprocess.CompletedProcess([], 1, "", "API rate limit exceeded")
        with mock.patch.dict(os.environ, {"OLIVERCODE_GH_PROBE": "0"}):
            gh_budget.replay(run=lambda a, c: calls.append(a[-1]) or limited)
        self.assertEqual(["1"], calls)
        self.assertEqual([("1", None), ("2", None)], [(row["argv"][-1], row.get("attempts")) for row in self.rows()])


class TestRun(Isolated):
    """gh_budget.run is the one door: it refuses while a hold is on, records a write, and turns a hang or a missing gh into a failed result."""

    def test_a_hold_refuses_a_call_before_it_is_sent_and_a_failure_to_run_is_a_failed_result(self):
        with mock.patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "ok", "")) as sent:
            gh_budget.note_limit(resources=("graphql",), fetch=lambda: {})
            self.assertIn("GraphQL rate limit", gh_budget.run(["issue", "close", "1"], refuse=True).stderr)
            self.assertEqual("ok", gh_budget.run(["api", "repos/o/r"], refuse=True).stdout)  # REST is not held
            self.assertEqual(1, sent.call_count)
        for failure, text in ((subprocess.TimeoutExpired("gh", 5), "timed out after 5s"), (FileNotFoundError("gh"), "could not run")):
            with self.subTest(text=text), mock.patch.object(subprocess, "run", side_effect=failure):
                done = gh_budget.run(["api", "user"], timeout=5)
                self.assertEqual(1, done.returncode)
                self.assertIn(text, done.stderr)

    def test_a_write_is_recorded_in_its_lane_and_a_lane_of_none_records_nothing(self):
        with mock.patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "", "")):
            gh_budget.run(["issue", "close", "1"], lane=None)
            self.assertFalse((self.home / "gh-writes.json").exists())
            gh_budget.run(["issue", "close", "1"], lane="drain")
        stamps = recorded_writes(self.home)
        self.assertEqual(1, len(stamps))
        self.assertIsInstance(stamps[0], int)  # the drain's lane is what makes the stamp count in its share

    def test_the_gh_limit_run_command_prints_the_result_and_returns_its_code(self):
        with mock.patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 3, "out\n", "err\n")) as sent, \
                mock.patch("sys.stdout", new_callable=io.StringIO) as out, mock.patch("sys.stderr", new_callable=io.StringIO) as err:
            self.assertEqual(3, cmd_repo.command_gh_limit(["run", "--", "gh", "api", "user"]))
        self.assertEqual((["gh", "api", "user"], "out\n", "err\n"), (sent.call_args.args[0], out.getvalue(), err.getvalue()))


class TestResourceHold(Isolated):
    """The #669 fault: GraphQL at 0 while REST had 4892 calls left blocked every gh call until the reset."""

    def _graphql_out(self):
        self.hook(WATCH, {"tool_input": {"command": "gh issue close 783"},
                          "tool_response": {"stderr": "GraphQL: API rate limit already exceeded for user ID 1."}})

    def test_a_graphql_limit_holds_graphql_calls_and_rest_calls_still_run(self):
        self._graphql_out()
        denied = self.hook(GUARD, {"tool_input": {"command": "gh issue close 783"}})
        self.assertIn("GraphQL rate limit", denied["permissionDecisionReason"])
        self.assertIn("REST calls still run", denied["permissionDecisionReason"])
        self.assertIn("gh-limit queue", denied["permissionDecisionReason"])
        self.assertIsNone(self.hook(GUARD, {"tool_input": {"command": "gh api -X PATCH repos/o/r/issues/783 -f state=closed"}}))
        self.assertIsNone(self.hook(GUARD, {"tool_input": {"command": "gh api repos/o/r/issues/783"}}))

    def test_a_rest_limit_leaves_graphql_free(self):
        self.hook(WATCH, {"tool_input": {"command": "gh api repos/o/r/issues"}, "tool_response": {"stderr": "gh: API rate limit exceeded for user ID 1. HTTP 403"}})
        self.assertTrue(self.hook(GUARD, {"tool_input": {"command": "gh api repos/o/r/issues/1"}}))
        self.assertIsNone(self.hook(GUARD, {"tool_input": {"command": "gh issue list"}}))

