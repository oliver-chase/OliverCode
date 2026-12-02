"""Tests for the shared GitHub rate-limit budget: scripts/lib/gh_budget.py and the gh_guard and gh_watch hooks."""

import fcntl
import json
import os
import re
import subprocess
import sys
import time
import unittest
from unittest import mock

from _support import REPO_ROOT, recorded_writes, run_hook, temp_dir

sys.path.insert(0, str(REPO_ROOT / "scripts" / "lib"))
import gh_budget  # noqa: E402

sys.path.insert(0, str(REPO_ROOT / "scripts" / "hooks"))
import gh_guard  # noqa: E402

GUARD = REPO_ROOT / "scripts" / "hooks" / "pretool_guard.py"
WATCH = REPO_ROOT / "scripts" / "hooks" / "gh_watch.py"


def boom():
    raise OSError("no gh")


class Isolated(unittest.TestCase):
    hook_env: dict = {}

    def setUp(self):
        self.home = temp_dir(self)
        patcher = mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(self.home), "OLIVERCODE_GH_POINTS_FLOOR": "0"})
        patcher.start()
        self.addCleanup(patcher.stop)

    def hook(self, script, payload):
        env = {**os.environ, "OLIVERCODE_HOME": str(self.home), **self.hook_env}
        done = run_hook(script, payload, env=env)
        return json.loads(done.stdout)["hookSpecificOutput"] if done.stdout.strip() else None


class TestLimitHold(Isolated):
    def test_nothing_is_held_at_first(self):
        self.assertEqual("", gh_budget.refusal())

    def test_a_noted_limit_holds_every_caller_until_the_time_named(self):
        until = gh_budget.note_limit(seconds=600)
        self.assertIn(time.strftime("%H:%M", time.localtime(until)), gh_budget.refusal())

    def test_a_longer_hold_is_never_shortened(self):
        long = gh_budget.note_limit(seconds=1000)
        self.assertEqual(long, gh_budget.note_limit(seconds=10))

    def test_clear_lifts_the_hold(self):
        gh_budget.note_limit()
        gh_budget.clear()
        self.assertEqual("", gh_budget.refusal())


class TestWriteCap(Isolated):
    def test_writes_up_to_the_cap_pass_and_the_next_is_refused_with_a_time(self):
        with mock.patch.object(gh_budget, "WRITES_PER_HOUR", 3):
            self.assertEqual(["", "", ""], [gh_budget.reserve_write() for _ in range(3)])
            self.assertIn("3 GitHub writes in the last hour", gh_budget.reserve_write())

    def test_a_write_older_than_an_hour_no_longer_counts(self):
        with mock.patch.object(gh_budget, "WRITES_PER_HOUR", 1):
            gh_budget.reserve_write(now=time.time() - 3700)
            self.assertEqual("", gh_budget.reserve_write())

    def test_the_drain_is_stopped_at_its_share_while_other_writes_still_pass(self):
        now = time.time()
        # three seconds apart, so no 60 seconds holds more than the minute cap of 30 (#1685)
        self.assertEqual({""}, {gh_budget.reserve_write(now=now - 600 + 3 * i, lane="drain") for i in range(150)})
        why = gh_budget.reserve_write(now=now, lane="drain")
        self.assertIn("The drain has made 150 GitHub writes", why)
        self.assertIn(time.strftime("%H:%M", time.localtime(now - 600 + 3600)), why)
        self.assertEqual("", gh_budget.reserve_write(now=now))  # the board queue and the owner's sessions name no lane

    def test_a_full_machine_stops_every_lane(self):
        now = time.time()
        # 14 seconds apart over the hour, so no minute holds more than the minute cap of 30 (#1685)
        self.assertEqual({""}, {gh_budget.reserve_write(now=now - 3500 + 14 * i) for i in range(250)})
        for lane in ("", "drain"):
            self.assertIn("This machine has made 250 GitHub writes", gh_budget.reserve_write(lane=lane))

    def test_a_share_set_above_the_machine_cap_stops_at_the_cap(self):
        with mock.patch.object(gh_budget, "WRITES_PER_HOUR", 2), mock.patch.object(gh_budget, "DRAIN_WRITES_PER_HOUR", 5):
            self.assertEqual(["", ""], [gh_budget.reserve_write(lane="drain") for _ in range(2)])
            self.assertIn("This machine has made 2 GitHub writes", gh_budget.reserve_write(lane="drain"))


class TestWriteFigures(Isolated):
    """#1685: the machine may make 250 writes an hour, the drain 150 of them, and no more than 30 in any 60 seconds."""

    def seed(self, stamps):
        (self.home / "gh-writes.json").write_text(json.dumps(stamps))

    def test_the_machines_hour_is_250_and_the_second_write_is_refused_with_a_time(self):
        now = time.time()
        self.seed([now - 3550 + 14 * i for i in range(249)])  # the newest is 78 seconds old, so none is in the minute
        self.assertEqual("", gh_budget.reserve_write(now=now))
        why = gh_budget.reserve_write(now=now)
        self.assertIn("would pass the cap of 250", why)
        self.assertIn(time.strftime("%H:%M", time.localtime(now - 3550 + 3600)), why)
        self.assertEqual(250, len(recorded_writes(self.home)))

    def test_the_drains_share_is_150_and_a_write_naming_no_lane_still_passes(self):
        now = time.time()
        self.seed([int(now - 3550 + 14 * i) for i in range(149)])  # drain writes, as integers, none in the minute
        self.assertEqual("", gh_budget.reserve_write(now=now, lane="drain"))
        self.assertIn("share of 150", gh_budget.reserve_write(now=now, lane="drain"))
        self.assertEqual("", gh_budget.reserve_write(now=now))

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

    def test_the_minute_passes_once_the_oldest_of_thirty_is_over_a_minute_old(self):
        now = time.time()
        self.seed([now - 61] + [now - 50 + i for i in range(29)])  # 29 in the minute, so one more makes 30
        self.assertEqual("", gh_budget.reserve_write(now=now))

    def test_one_command_holding_more_than_30_writes_is_refused_and_records_none(self):
        for lane in ("", "drain"):
            with self.subTest(lane=lane):
                why = gh_budget.reserve_write(lane=lane, count=31)
                self.assertIn("Send fewer writes per command", why)
                self.assertIn("31 GitHub writes", why)
        self.assertEqual([], recorded_writes(self.home))

    def test_a_setting_names_the_hour_the_drains_share_and_the_minute(self):
        code = ("import sys; sys.path.insert(0, sys.argv[1]); import gh_budget as g; "
                "print(g.WRITES_PER_HOUR, g.DRAIN_WRITES_PER_HOUR, g.WRITES_PER_MINUTE)")
        base = {k: v for k, v in os.environ.items() if not k.startswith("OLIVERCODE_GH_")}

        def figures(env):
            done = subprocess.run([sys.executable, "-c", code, str(REPO_ROOT / "scripts" / "lib")],
                                  capture_output=True, text=True, env=env, check=True)
            return done.stdout.split()

        self.assertEqual(["250", "150", "30"], figures(base))
        named = {**base, "OLIVERCODE_GH_WRITES_PER_HOUR": "200", "OLIVERCODE_GH_DRAIN_WRITES_PER_HOUR": "100",
                 "OLIVERCODE_GH_WRITES_PER_MINUTE": "20"}
        self.assertEqual(["200", "100", "20"], figures(named))

    def test_a_limit_github_names_still_holds_gh_calls_as_before(self):
        gh_budget.note_limit(fetch=lambda: {})
        self.assertIn("GitHub's rate limit was hit", gh_budget.refusal("rest"))


class TestRecordedWrites(Isolated):
    """#1692: a write that must be sent is recorded and never refused, and the next write that can be refused counts it."""

    def seed(self, stamps):
        (self.home / "gh-writes.json").write_text(json.dumps(stamps))

    def replay(self, *commands, lane=""):
        for argv in commands:
            gh_budget.enqueue(["gh", *argv], cwd=str(self.home), lane=lane)
        sent = []
        gh_budget.replay(run=lambda a, c: sent.append(a) or subprocess.CompletedProcess(a, 0, "", ""))
        return sent

    def test_a_replayed_write_records_one_write_and_a_queued_read_records_none(self):
        reads = (["issue", "list"], ["api", "repos/o/r/issues/1"], ["api", "graphql", "-f", "query={viewer{login}}"])
        self.assertEqual(3, len(self.replay(*reads)))
        self.assertEqual([], recorded_writes(self.home))
        for argv in (["issue", "close", "1"], ["api", "-X", "POST", "repos/o/r/issues/1/comments", "-f", "body=a GET <<EOF\n$(x)"],
                     ["api", "graphql", "-f", "query=mutation{x}"]):
            with self.subTest(argv=argv):
                self.seed([])
                self.replay(argv)
                (stamp,) = recorded_writes(self.home)
                self.assertIsInstance(stamp, float)  # no lane, so it is outside the drain's share

    def test_a_replayed_write_that_was_queued_by_the_drain_counts_in_its_share(self):
        self.replay(["issue", "close", "1"], lane="drain")
        (stamp,) = recorded_writes(self.home)
        self.assertIsInstance(stamp, int)

    def test_nothing_is_recorded_while_the_queue_waits(self):
        gh_budget.note_limit(resources=("graphql",), fetch=lambda: {})
        self.assertEqual([], self.replay(["issue", "close", "1"]))
        self.assertEqual([], recorded_writes(self.home))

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

    def test_over_the_share_the_time_named_is_the_first_at_which_the_write_fits(self):
        now = float(int(time.time()))
        stamps = [int(now) - 3500 + 20 * i for i in range(160)]
        self.seed(stamps)
        self.assertIn("The drain has made 160", self.check_first_fit(now, stamps[10] + 3600, lane="drain"))
        self.seed(stamps)
        self.assertEqual("", gh_budget.reserve_write(now=now))  # the share holds the drain only

    def test_over_both_the_cap_and_the_share_the_later_time_is_named(self):
        now = float(int(time.time()))
        others = [now - 3590 + i for i in range(100)]  # the oldest writes, so the cap has room long before the share
        drain = [int(now) - 3000 + 10 * i for i in range(160)]
        self.seed(others + drain)
        self.assertIn("The drain has made 160", self.check_first_fit(now, drain[10] + 3600, lane="drain"))

    def test_a_full_minute_that_clears_after_the_hour_is_the_time_named(self):
        now = float(int(time.time()))
        self.seed([now - 3599] + [now - 1000] * 219 + [now - 30] * 30)  # the hour has room in a second, the minute in 30
        why = gh_budget.reserve_write(now=now)
        self.assertIn("in the last minute", why)
        self.assertIn("Try again in 30 seconds", why)


class TestCallCap(Isolated):
    def test_calls_up_to_the_cap_pass_and_the_next_names_the_seconds_to_wait(self):
        with mock.patch.object(gh_budget, "CALLS_PER_MINUTE", 2):
            now = time.time()
            self.assertEqual(["", ""], [gh_budget.reserve_call(now=now) for _ in range(2)])
            self.assertIn("Try again in 60 seconds", gh_budget.reserve_call(now=now))

    def test_a_call_older_than_a_minute_no_longer_counts(self):
        with mock.patch.object(gh_budget, "CALLS_PER_MINUTE", 1):
            gh_budget.reserve_call(now=time.time() - 61)
            self.assertEqual("", gh_budget.reserve_call())


class TestPointsReserve(Isolated):
    def test_points_under_the_floor_hold_every_caller_until_the_reset(self):
        with mock.patch.dict(os.environ, {"OLIVERCODE_GH_POINTS_FLOOR": "500"}):
            why = gh_budget.points_refusal(fetch=lambda: {"remaining": 120, "reset": time.time() + 600})
        self.assertIn("120", why)

    def test_points_above_the_floor_pass_and_every_call_reads_github(self):
        calls = []
        fetch = lambda: calls.append(1) or {"remaining": 4000, "reset": time.time() + 600}
        with mock.patch.dict(os.environ, {"OLIVERCODE_GH_POINTS_FLOOR": "500"}):
            self.assertEqual("", gh_budget.points_refusal(fetch=fetch))
            self.assertEqual("", gh_budget.points_refusal(fetch=fetch))
        self.assertEqual(2, len(calls))

    def test_another_agents_spend_is_seen_on_the_next_call(self):
        readings = iter([{"remaining": 4000, "reset": time.time() + 600}, {"remaining": 120, "reset": time.time() + 600}])
        with mock.patch.dict(os.environ, {"OLIVERCODE_GH_POINTS_FLOOR": "500"}):
            self.assertEqual("", gh_budget.points_refusal(fetch=lambda: next(readings)))
            self.assertIn("120", gh_budget.points_refusal(fetch=lambda: next(readings)))

    def test_a_failed_read_uses_the_last_reading_under_a_minute_old(self):
        now = time.time()
        with mock.patch.dict(os.environ, {"OLIVERCODE_GH_POINTS_FLOOR": "500"}):
            gh_budget.points_refusal(fetch=lambda: {"remaining": 120, "reset": now + 600}, now=now)
            self.assertIn("120", gh_budget.points_refusal(fetch=boom, now=now + gh_budget.POINTS_TTL - 1))
            self.assertEqual("", gh_budget.points_refusal(fetch=boom, now=now + gh_budget.POINTS_TTL + 1))

    def test_a_failed_read_with_no_reading_allows_the_call(self):
        with mock.patch.dict(os.environ, {"OLIVERCODE_GH_POINTS_FLOOR": "500"}):
            self.assertEqual("", gh_budget.points_refusal(fetch=boom))

    def test_the_guard_denies_a_gh_call_when_the_cached_reading_is_low(self):
        (self.home / "gh-points.json").write_text(json.dumps({"at": time.time(), "remaining": 50, "reset": time.time() + 600}))
        self.hook_env = {"OLIVERCODE_GH_POINTS_FLOOR": "500", "OLIVERCODE_GH_PROBE": "0"}  # PROBE 0 reads the saved reading, not a live gh call
        out = self.hook(GUARD, {"tool_input": {"command": "gh issue list"}})
        self.assertIn("50 GraphQL points", out["permissionDecisionReason"])

    def test_a_rest_call_passes_the_points_hold_that_stops_a_graphql_call(self):
        (self.home / "gh-points.json").write_text(json.dumps({"at": time.time(), "remaining": 50, "reset": time.time() + 600}))
        self.hook_env = {"OLIVERCODE_GH_POINTS_FLOOR": "500", "OLIVERCODE_GH_PROBE": "0"}  # PROBE 0 reads the saved reading, not a live gh call
        self.assertIsNone(self.hook(GUARD, {"tool_input": {"command": "gh api repos/o/r/issues/1"}, "tool_use_id": "t"}))
        self.assertIsNone(self.hook(GUARD, {"tool_input": {"command": "gh api -X PATCH repos/o/r/issues/1 -f state=closed"}}))
        self.assertTrue(self.hook(GUARD, {"tool_input": {"command": "gh api graphql -f query=x"}}))
        pending = json.loads((self.home / "gh-pending.json").read_text())
        self.assertEqual(["t"], list(pending), "only the REST call under its tool id is costed, and the refused GraphQL call is not")


class TestHooks(Isolated):
    def test_a_per_field_item_edit_is_denied_and_points_at_the_batch_script(self):
        out = self.hook(GUARD, {"tool_input": {"command": "gh project item-edit --id X --field-id F"}})
        self.assertIn("batch_project.py", out["permissionDecisionReason"])

    def test_a_gh_command_passes_when_nothing_is_held(self):
        self.assertIsNone(self.hook(GUARD, {"tool_input": {"command": "gh issue list"}}))

    def test_a_gh_command_is_denied_while_held_and_says_until_when(self):
        gh_budget.note_limit()
        out = self.hook(GUARD, {"tool_input": {"command": "cd x && gh project item-list 15"}})
        self.assertEqual("deny", out["permissionDecision"])
        self.assertIn("until about", out["permissionDecisionReason"])

    def test_a_mixed_git_and_gh_command_refuses_only_the_gh_step_while_held(self):
        gh_budget.note_limit()
        out = self.hook(GUARD, {"tool_input": {"command": "git add a.txt && gh issue close 5 && git status\ncd x; gh pr list"}})
        self.assertEqual("ask", out["permissionDecision"])
        run = subprocess.run(["bash", "-c", out["updatedInput"]["command"].replace("git add a.txt", "echo ADD").replace("git status", "echo STATUS")
                              .replace("cd x", "true")], capture_output=True, text=True)
        self.assertIn("ADD", run.stdout)
        self.assertIn("STATUS", run.stdout)  # a git step after the refused gh step still runs
        self.assertEqual(2, run.stderr.count("until about"))
        for command in ("git status | gh issue list", "git log $(gh issue list)", "gh issue list"):  # not safely splittable, or no git step
            self.assertEqual("deny", self.hook(GUARD, {"tool_input": {"command": command}})["permissionDecision"], command)

    def test_a_script_that_calls_gh_is_denied_while_held(self):
        gh_budget.note_limit()
        out = self.hook(GUARD, {"tool_input": {"command": "python3 skills/backlog/scripts/complete_story.py --story 5"}})
        self.assertEqual("deny", out["permissionDecision"])

    def test_the_batching_script_passes_a_hold_so_it_can_queue_without_a_gh_call(self):
        gh_budget.note_limit()
        self.assertIsNone(self.hook(GUARD, {"tool_input": {"command": "python3 skills/backlog/scripts/batch_project.py --input work.json"}}))

    def test_the_free_rate_limit_query_and_other_commands_always_pass(self):
        gh_budget.note_limit()
        self.assertIsNone(self.hook(GUARD, {"tool_input": {"command": "gh api rate_limit"}}))
        self.assertIsNone(self.hook(GUARD, {"tool_input": {"command": "ls -la"}}))

    def test_a_watched_limit_in_any_output_holds_the_other_agents(self):
        self.hook(WATCH, {"tool_input": {"command": "gh issue close 5"},
                          "tool_response": {"stderr": "GraphQL: API rate limit already exceeded for user ID 1."}})
        self.assertTrue(gh_budget.refusal())

    def test_each_limit_wording_holds_the_other_agents(self):
        for text in ("gh: You have exceeded a secondary rate limit. (HTTP 403)", "HTTP 429: abuse detection mechanism triggered",
                     "GraphQL: graphql_rate_limit"):
            with self.subTest(text=text):
                self.hook(WATCH, {"tool_input": {"command": "gh issue close 5"}, "tool_response": {"stderr": text}})
                self.assertTrue(gh_budget.refusal())
                gh_budget.clear()

    def test_printing_the_guards_own_source_records_nothing(self):
        source = 'LIMIT_TEXT = re.compile(r"rate limit (already )?exceeded|secondary rate limit|abuse detection")'
        self.hook(WATCH, {"tool_input": {"command": "grep -n LIMIT_TEXT scripts/lib/gh_budget.py"},
                          "tool_response": {"stdout": source}})
        self.assertEqual("", gh_budget.refusal())

    def test_printing_a_file_that_quotes_a_gh_error_records_nothing(self):
        quoted = '   146\t                          "tool_response": {"stderr": "gh: API rate limit already exceeded for user ID 1."}})'
        self.hook(WATCH, {"tool_input": {"command": "cat -n tests/test_gh_budget.py"}, "tool_response": {"stdout": quoted}})
        self.assertEqual("", gh_budget.refusal())

    def test_a_script_that_hits_the_limit_still_holds_the_other_agents(self):
        self.hook(WATCH, {"tool_input": {"command": "python3 scripts/batch_project.py --input -"},
                          "tool_response": {"stderr": "gh: API rate limit already exceeded for user ID 1."}})
        self.assertTrue(gh_budget.refusal())

    def test_ordinary_output_records_nothing(self):
        self.hook(WATCH, {"tool_input": {"command": "gh issue list"}, "tool_response": {"stdout": "#1 a story"}})
        self.assertEqual("", gh_budget.refusal())

    def test_writes_count_against_the_cap_and_reads_do_not(self):
        with mock.patch.dict(os.environ, {"OLIVERCODE_GH_WRITES_PER_HOUR": "1"}):
            self.assertIsNone(self.hook(GUARD, {"tool_input": {"command": "gh issue list"}}))
            self.assertIsNone(self.hook(GUARD, {"tool_input": {"command": "gh issue close 5"}}))
            out = self.hook(GUARD, {"tool_input": {"command": "gh issue comment 6 -b hi"}})
        self.assertEqual("deny", out["permissionDecision"])
        self.assertIn("writes in the last hour", out["permissionDecisionReason"])

    def test_the_share_setting_holds_a_headless_session_and_not_the_owners(self):
        close = {"tool_input": {"command": "gh issue close 5"}}
        self.hook_env = {"OLIVERCODE_GH_DRAIN_WRITES_PER_HOUR": "1", "OLIVERCODE_HEADLESS": "1"}
        self.assertIsNone(self.hook(GUARD, close))
        self.assertIn("The drain has made 1 GitHub writes", self.hook(GUARD, close)["permissionDecisionReason"])
        self.hook_env["OLIVERCODE_HEADLESS"] = ""
        self.assertIsNone(self.hook(GUARD, close))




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

    def test_a_command_that_only_reads_and_prints_starts_no_hold(self):
        commands = ("cat saved.log", "cd x && sed -n 1,20p saved.log | grep -n limit | head -5; wc -l saved.log",
                    "git -C x diff HEAD~1", "git --no-pager log -p", "for f in a b; do cat $f; done",
                    "cat tests/test_gh_budget.py", "cat -n tests/test_archived.py")
        for command in commands:
            for failed in (False, True):
                with self.subTest(command=command, failed=failed):
                    self.assertEqual((False, False), self.watch(command, "\n".join(self.SAMPLES), failed))

    def test_printing_either_test_file_starts_no_hold(self):
        for name in ("tests/test_gh_budget.py", "tests/test_archived.py"):
            text = (REPO_ROOT / name).read_text(encoding="utf-8")
            for command in (f"cat {name}", f"python3 show.py {name}", f"cat {name} && gh issue list"):
                with self.subTest(command=command):
                    self.assertEqual((False, False), self.watch(command, text, cwd=str(REPO_ROOT)))

    def test_a_successful_gh_read_that_quotes_the_words_inside_a_line_starts_no_hold(self):
        output = (f"title:\t[Bug] {self.OWN}\nSeen today: {self.GRAPHQL}\nThe log said HTTP 403: API rate limit exceeded\n"
                  '{"title":"secondary rate limit","body":"gh: rate limit exceeded"}')
        for command in ("gh issue view 5", "gh api repos/o/r/issues/5", "gh issue view 5 --comments | head -40"):
            with self.subTest(command=command):
                self.assertEqual((False, False), self.watch(command, output))

    def test_words_a_script_quotes_inside_a_line_start_no_hold(self):
        output = "\n".join((f'raise RuntimeError("failed: {self.GRAPHQL}")', f"    note: {self.OWN}", f"# seen: {self.GRAPHQL}",
                            f"+Seen: {self.GRAPHQL}", f"expected 'x: {self.OWN}'", "the secondary rate limit is documented",
                            "scripts/a.py:3: HTTP status 403 means rate limit exceeded"))
        self.assertEqual((False, False), self.watch("python3 show.py", output))

    def test_each_refusal_line_holds_the_resource_it_names(self):
        for line, command, held in ((self.OWN, "gh api repos/o/r/issues", (True, False)), (self.OWN, "gh issue list", (False, True)),
                                    (self.GRAPHQL, "gh issue list", (False, True)),
                                    ("HTTP 403: API rate limit exceeded (https://api.github.com/graphql)", "gh issue list", (False, True)),
                                    ("HTTP 429: You have exceeded a secondary rate limit.", "gh issue list", (True, True)),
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

    def test_one_command_that_prints_a_file_and_calls_gh(self):
        (self.home / "x").mkdir()
        (self.home / "x" / "saved.log").write_text("\n".join((self.SECONDARY, self.GRAPHQL, self.OWN)) + "\n")
        printed = (self.home / "x" / "saved.log").read_text()
        for command, cwd in (("cat x/saved.log && gh api repos/o/r/issues", self.home),
                             ("cd x && cat saved.log; gh api repos/o/r/issues", self.home),
                             ("cd x && cat saved.log; gh api repos/o/r/issues", self.home / "x")):
            with self.subTest(command=command, cwd=cwd):
                self.assertEqual((False, False), self.watch(command, printed + "[]", cwd=str(cwd)))
                # gh's line repeats one the file holds, and the file's other lines name other resources
                for failed in (False, True):
                    self.assertEqual((True, False), self.watch(command, printed + self.OWN, failed, str(cwd)))

    def test_a_file_named_through_home_a_variable_or_a_loop_is_still_found(self):
        (self.home / "saved.log").write_text(self.OWN + "\n")
        self.hook_env = {"HOME": str(self.home), "SAVED_DIR": str(self.home)}
        for command in ("cat ~/saved.log && gh issue list", 'cat "$SAVED_DIR/saved.log" && gh issue list',
                        "cd $SAVED_DIR && cat saved.log && gh issue list", "for f in ~/saved.log; do cat $f; done; gh issue list"):
            with self.subTest(command=command):
                self.assertEqual((False, False), self.watch(command, self.OWN, cwd=str(REPO_ROOT)))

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
        gh_budget.note_before("f1", fetch=lambda: {"remaining": 4000, "reset": 0, "rest": 4900})
        self.hook_env = {"OLIVERCODE_GH_PROBE": "0"}
        self.hook(WATCH, {"tool_input": {"command": "gh issue view 9"}, "tool_use_id": "f1", "error": "Exit code 1\nnot found"})
        self.assertIn("gh issue view 9", (self.home / gh_budget.COST_LOG).read_text())

    def test_a_gh_read_in_a_one_line_loop_is_refused_during_a_hold(self):
        gh_budget.note_limit()
        out = self.hook(GUARD, {"tool_input": {"command": "for n in 1 2; do gh issue view $n; done"}})
        self.assertEqual("deny", out["permissionDecision"])


class TestCostLog(Isolated):
    def setUp(self):
        super().setUp()
        # The readings are cached for POINTS_TTL, so a zero TTL makes each call read the figures its test gives it.
        patcher = mock.patch.object(gh_budget, "POINTS_TTL", 0)
        patcher.start()
        self.addCleanup(patcher.stop)
        # The report asks GitHub for its own count, so a test that reads the report gives GitHub a figure too.
        patcher = mock.patch.object(gh_budget, "_fetch_points", return_value={"remaining": 3950, "reset": time.time() + 600, "rest": 4900, "limit": 9000})
        patcher.start()
        self.addCleanup(patcher.stop)

    def points(self, left, rest=None, reset=0):
        return lambda: {"remaining": left, "reset": reset, **({} if rest is None else {"rest": rest})}

    def test_the_report_opens_with_github_remaining_points_and_reset(self):
        gh_budget.note_before("a", fetch=self.points(4000), now=100)
        gh_budget.note_after("a", "s1", "gh project item-list 15", fetch=self.points(3950), now=101)
        lines = gh_budget.report(now=110).splitlines()
        self.assertIn("GitHub has 3,950 of its 9,000 GraphQL points left", lines[0])
        self.assertIn("resets at about", lines[0])
        self.assertTrue(any("cover only the gh calls this machine's hooks saw" in l for l in lines[1:]), lines)

    def test_the_report_says_when_github_cannot_be_read(self):
        with mock.patch.object(gh_budget, "_fetch_points", side_effect=OSError("no gh")):
            self.assertTrue(gh_budget.report(now=110).startswith("GitHub's GraphQL points could not be read just now."))

    def test_a_finished_call_logs_the_points_it_spent(self):
        gh_budget.note_before("k1", fetch=self.points(4000), now=100)
        gh_budget.note_after("k1", "s1", "gh project item-list 15", fetch=self.points(3950), now=101)
        rows = gh_budget._read_rows(102, 3600)
        self.assertEqual([(r["session"], r["points"]) for r in rows], [("s1", 50)])
        self.assertIn("item-list", rows[0]["cmd"])

    def test_the_report_names_the_session_and_command_that_spent_most(self):
        for n, (key, session, cmd, spent) in enumerate((("a", "s1", "gh project item-list 15", 60), ("b", "s2", "gh issue list", 5))):
            gh_budget.note_before(key, fetch=self.points(4000), now=100 + 2 * n)
            gh_budget.note_after(key, session, cmd, fetch=self.points(4000 - spent), now=101 + 2 * n)
        text = gh_budget.report(now=110)
        self.assertLess(text.index("s1"), text.index("s2"))
        self.assertIn("GraphQL: 65 of the 9,000 hourly points", text)

    def test_the_report_shows_rest_and_graphql_use_on_separate_lines(self):
        gh_budget.note_before("a", fetch=self.points(4000, rest=4900), now=100)
        gh_budget.note_after("a", "s1", "gh project item-list 15", fetch=self.points(3950, rest=4900), now=101)
        gh_budget.note_before("b", fetch=self.points(3950, rest=4900), now=102)
        gh_budget.note_after("b", "s2", "gh api repos/o/r/issues/5", fetch=self.points(3950, rest=4897), now=103)
        lines = gh_budget.report(now=110).splitlines()
        self.assertIn("GraphQL: 50 of the 9,000 hourly points", next(l for l in lines if l.startswith("GraphQL:")))
        self.assertIn("REST: 3 of the 5,000 hourly requests", next(l for l in lines if l.startswith("REST:")))
        self.assertTrue(any(l.split()[:3] == ["0", "3", "s2"] for l in lines), lines)

    def test_a_session_over_its_share_is_held_while_others_are_active(self):
        with mock.patch.dict(os.environ, {"OLIVERCODE_GH_POINTS_FLOOR": "500"}):
            for n, (key, session, spent) in enumerate((("a", "busy", 3000), ("b", "quiet", 10))):
                gh_budget.note_before(key, fetch=self.points(5000), now=100 + 2 * n)
                gh_budget.note_after(key, session, "gh x", fetch=self.points(5000 - spent), now=101 + 2 * n)
            self.assertIn("over its share", gh_budget.share_refusal("busy", now=110, fetch=self.points(2000)))
            self.assertEqual("", gh_budget.share_refusal("quiet", now=110, fetch=self.points(2000)))

    def test_a_rest_command_records_no_graphql_points_even_when_a_drain_spent_them(self):
        gh_budget.note_before("d", fetch=self.points(5000), now=100)
        gh_budget.note_after("d", "drain", "gh project item-list 15", fetch=self.points(4000), now=101)
        gh_budget.note_before("l", fetch=self.points(4000, rest=4900), now=102)
        gh_budget.note_after("l", "lead", "gh api repos/o/r/issues/5", fetch=self.points(1500, rest=4899), now=103)
        rows = {r["session"]: r for r in gh_budget._read_rows(104, 3600)}
        self.assertEqual(0, rows["lead"]["points"])
        self.assertEqual(1000, rows["drain"]["points"])

    def test_a_session_is_not_held_for_points_a_drain_spent(self):
        with mock.patch.dict(os.environ, {"OLIVERCODE_GH_POINTS_FLOOR": "500"}):
            gh_budget.note_before("d", fetch=self.points(5000), now=100)
            gh_budget.note_after("d", "drain", "gh project item-list 15", fetch=self.points(4000), now=101)
            gh_budget.note_before("l", fetch=self.points(4000, rest=4900), now=102)
            gh_budget.note_after("l", "lead", "gh api repos/o/r/issues/5", fetch=self.points(1500, rest=4899), now=103)
            self.assertEqual("", gh_budget.share_refusal("lead", now=110, fetch=self.points(1500)))

    def test_readings_from_two_counters_are_neither_charged_nor_held(self):
        """A drop between readings that name different resets came from two counters, so it is not spend and holds no session."""
        with mock.patch.dict(os.environ, {"OLIVERCODE_GH_POINTS_FLOOR": "500"}):
            gh_budget.note_before("c", fetch=self.points(4000, reset=1000), now=100)
            gh_budget.note_after("c", "busy", "gh x", fetch=self.points(1000, reset=2000), now=101)  # 3000 down, another counter
            gh_budget.note_before("q", fetch=self.points(2000, reset=2000), now=102)
            gh_budget.note_after("q", "quiet", "gh x", fetch=self.points(1990, reset=2000), now=103)  # 10 down, the same counter
            rows = {r["session"]: r["points"] for r in gh_budget._read_rows(104, 3600)}
            self.assertEqual({"busy": 0, "quiet": 10}, rows)
            self.assertEqual("", gh_budget.share_refusal("busy", now=110, fetch=self.points(1000, reset=2000)))

    def test_spend_before_the_last_reset_does_not_count(self):
        with mock.patch.dict(os.environ, {"OLIVERCODE_GH_POINTS_FLOOR": "500"}):
            # GitHub's hour last reset at 2000 and resets next at 5600, so the rows at 1500 are from the hour before.
            for key, session, t, left in (("old", "busy", 1500, 2000), ("q", "quiet", 2100, 4990), ("new", "busy", 2200, 4990)):
                gh_budget.note_before(key, fetch=self.points(5000), now=t - 1)
                gh_budget.note_after(key, session, "gh x", fetch=self.points(left), now=t)
            self.assertEqual("", gh_budget.share_refusal("busy", now=5000, fetch=self.points(2000, reset=5600)))

    def test_one_active_session_may_use_the_whole_budget(self):
        with mock.patch.dict(os.environ, {"OLIVERCODE_GH_POINTS_FLOOR": "500"}):
            gh_budget.note_before("a", fetch=self.points(5000), now=100)
            gh_budget.note_after("a", "solo", "gh x", fetch=self.points(2000), now=101)
            self.assertEqual("", gh_budget.share_refusal("solo", now=102, fetch=self.points(2000)))

    def test_a_line_older_than_a_day_is_dropped_when_a_new_one_is_written(self):
        gh_budget.note_before("a", fetch=self.points(5000), now=100)
        gh_budget.note_after("a", "s1", "gh old", fetch=self.points(4990), now=101)
        gh_budget.note_before("b", fetch=self.points(5000), now=100 + 100000)
        gh_budget.note_after("b", "s1", "gh new", fetch=self.points(4990), now=100 + 100001)
        lines = (gh_budget.home() / gh_budget.COST_LOG).read_text().splitlines()
        self.assertEqual(1, len(lines))
        self.assertIn("gh new", lines[0])

    def test_old_calls_do_not_count(self):
        gh_budget.note_before("a", fetch=self.points(5000), now=100)
        gh_budget.note_after("a", "s1", "gh x", fetch=self.points(4000), now=101)
        self.assertTrue(gh_budget.report(now=101 + 4000).endswith("\nNo gh calls were costed in the last hour."))


class TestPointsReading(Isolated):
    def test_a_call_costs_one_read_before_and_one_after_and_the_refusal_check_shares_the_before(self):
        with mock.patch.object(gh_budget, "_fetch_points", return_value={"remaining": 4000, "reset": 0, "rest": 4900}) as fetch:
            gh_budget.points_refusal(now=200)
            gh_budget.note_before("a", now=202)
            self.assertEqual(1, fetch.call_count)
            gh_budget.note_after("a", "s1", "gh x", now=202)
            self.assertEqual(2, fetch.call_count)
            gh_budget.note_before("late", now=202 + gh_budget.POINTS_TTL + 1)
            self.assertEqual(3, fetch.call_count)


class TestGuardCheck(Isolated):
    def test_a_gh_call_that_may_run_is_costed_under_its_tool_call_id_and_other_commands_are_not(self):
        for command, tool_id, costed in (("gh issue list", "t1", True), ("gh api repos/o/r/issues/5", "t4", True),
                                         ("grep -n LIMIT_TEXT scripts/lib/gh_budget.py", "t2", False)):
            with self.subTest(command=command), mock.patch.object(gh_budget, "note_before") as noted:
                self.assertEqual("", gh_guard.check({"tool_input": {"command": command}, "session_id": "s", "tool_use_id": tool_id}))
                if costed:
                    noted.assert_called_once_with(tool_id)
                else:
                    noted.assert_not_called()

    def test_a_held_call_is_refused_and_not_costed(self):
        gh_budget.note_limit()
        with mock.patch.object(gh_budget, "note_before") as noted:
            self.assertTrue(gh_guard.check({"tool_input": {"command": "gh issue list"}, "tool_use_id": "t3"}))
        noted.assert_not_called()


class TestUsesGh(unittest.TestCase):
    def test_a_command_is_a_gh_call_when_it_runs_gh_or_a_script_that_does(self):
        self.assertTrue(gh_guard.uses_gh("bash <<EOF\ngh pr merge 1\nEOF"))
        self.assertTrue(gh_guard.uses_gh("gh issue create --body-file - <<'EOF'\nbody\nEOF"))  # a gh call before a heredoc is still seen
        for command in ("cat <<EOF\nplain text\nEOF\ngh issue list",
                        "cd x && python3 skills/backlog/scripts/complete_story.py --story 1", "timeout 30 gh issue list", "echo $(gh issue list)",
                        "python3 skills/backlog/scripts/batch_project.py --input w.json && gh issue close 1"):
            self.assertTrue(gh_guard.uses_gh(command), command)

    def test_text_that_only_names_gh_is_no_gh_call(self):
        for command in ("python3 - <<'EOF'\ngh issue list\ncheck_board_hygiene.py --config x\nEOF", "sed -n 1,20p skills/backlog/scripts/complete_story.py",
                        "grep -n def skills/backlog/scripts/check_board_hygiene.py && ls", "python3 skills/backlog/scripts/batch_project.py --input w.json"):
            self.assertFalse(gh_guard.uses_gh(command), command)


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
                  "gh project item-archive 1", "gh project link 1", "gh project field-create 1")
        reads = ("cat skills/backlog/scripts/log_action.py", "shasum scripts/complete_story.py", "gh -R o/r issue list", "gh release list", "gh repo view o/r", "gh pr view 3",
                 "gh workflow list", "gh label list", "gh api repos/o/r --method=GET", 'gh api graphql -f query="{ repository(owner: \\"o\\") { id } }"')
        self.assertEqual([], [c for c in writes if gh_guard.count_writes(c) != 1], "these should be writes")
        self.assertEqual([], [c for c in reads if gh_guard.count_writes(c) != 0], "these should be reads")

    def test_a_write_by_gh_is_also_a_gh_call(self):
        for command in ("gh -R o/r issue close 3", 'bash -c "gh pr merge 1"', "olivercode backlog-setup --apply"):
            self.assertTrue(gh_guard.uses_gh(command), command)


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

    def test_several_writes_in_one_command_are_each_recorded(self):
        for command in self.THREE:
            with self.subTest(command=command):
                self.assertEqual(("", 3), self.ran(command))

    def test_a_quoted_substitution_counts_once_for_its_own_word(self):
        for command in ('a="$(gh issue close 1)"; b="$(gh issue close 12)"', 'a="$(gh issue close 12)"; b="`gh issue close 1`"',
                        'echo "$(gh issue close 1) $(gh issue close 1)"'):
            with self.subTest(command=command):
                self.assertEqual(("", 2), self.ran(command))
        self.assertEqual(("", 1), self.ran('x="$(gh issue close 1)"; for n in 1 2; do echo "gh issue close 1 $n"; done'))

    def test_a_command_without_room_is_refused_and_records_nothing(self):
        now = time.time()
        with mock.patch.object(gh_budget, "WRITES_PER_HOUR", 4):
            gh_budget.reserve_write(now=now - 600)
            gh_budget.reserve_write(now=now - 300)
            why = gh_guard.refusal(self.THREE[0])
            self.assertIn(f"Write again after about {time.strftime('%H:%M', time.localtime(now + 3000))}", why)
            self.assertEqual(2, self.recorded())
            self.assertIn("Send fewer writes", gh_budget.reserve_write(count=5))

    def test_the_drain_share_counts_every_write(self):
        with mock.patch.object(gh_budget, "DRAIN_WRITES_PER_HOUR", 3):
            self.assertEqual("", gh_budget.reserve_write(lane="drain", count=2))
            self.assertIn("The drain has made 2 GitHub writes", gh_budget.reserve_write(lane="drain", count=2))
            self.assertEqual(2, self.recorded())

    def test_a_write_after_a_shell_word_is_held_or_counted(self):
        commands = ("if true; then gh issue close 1; fi", "if false; then :; else gh issue close 1; fi", "true && { gh issue close 1; }",
                    "(gh issue close 1)", "if ! gh issue close 1; then :; fi")
        for command in commands:
            with self.subTest(command=command):
                self.assertEqual(("", 1), self.ran(command))
        gh_budget.note_limit()
        for command in commands:
            with self.subTest(held=command):
                why, count = self.ran(command)
                self.assertIn("until about", why)
                self.assertEqual(0, count)

    def test_a_held_compound_command_with_git_is_denied_whole(self):
        gh_budget.note_limit()
        out = self.hook(GUARD, {"tool_input": {"command": "git status; if true; then gh issue close 1; fi"}})
        self.assertEqual("deny", out["permissionDecision"])

    def test_a_write_in_a_loop_or_through_xargs_is_refused(self):
        for command in ("for n in 1 2; do gh issue close $n; done", "while read n; do gh issue close $n; done < list",
                        "for n in 1 2\ndo\n  gh issue close $n\ndone", "until gh pr merge 1; do :; done", "cat list | xargs gh issue close",
                        "cat list | xargs -I {} -P 4 gh issue close {}", "xargs -n1 sh -c 'gh issue close $0' < list",
                        'bash -c "for n in 1 2; do gh issue close $n; done"', 'for n in 1 2; do x="$(gh issue create -t $n)"; done',
                        "git status && for n in 1 2; do gh issue close $n; done"):
            with self.subTest(command=command):
                why, count = self.ran(command)
                self.assertIn("Send one write per command", why)
                self.assertEqual(0, count)
        out = self.hook(GUARD, {"tool_input": {"command": "git status && cat list | xargs gh issue close"}})
        self.assertEqual("deny", out["permissionDecision"])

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
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def test_a_sent_write_is_never_sent_again_and_a_failed_one_is_retried(self):
        self.queue(1, 2, 3)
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

    def test_a_write_that_fails_three_times_moves_to_the_owner_queue(self):
        sys.path.insert(0, str(REPO_ROOT / "scripts"))
        self.queue(5)
        bad = subprocess.CompletedProcess([], 1, "", "could not close")
        for _ in range(3):
            gh_budget.replay(run=lambda a, c: bad)
        self.assertEqual([], self.rows())
        self.assertIn("gh issue close 5", (self.home / "owner-queue.jsonl").read_text())
        (self.home / "owner-queue.jsonl").unlink()
        self.queue(6)
        archived = subprocess.CompletedProcess([], 1, "", "gh: The item is archived and cannot be updated")
        self.assertIn("dropped: gh issue close 6", gh_budget.replay(run=lambda a, c: archived))
        self.assertEqual(([], False), (self.rows(), (self.home / "owner-queue.jsonl").exists()))

    def test_a_write_queued_during_a_replay_stays_queued(self):
        self.queue(1)

        def run(argv, cwd):
            if argv[-1] == "1":
                self.queue(2)
            return subprocess.CompletedProcess([], 0, "", "")

        gh_budget.replay(run=run)
        self.assertEqual(["2"], [row["argv"][-1] for row in self.rows()])

    def test_a_replay_that_starts_while_another_runs_sends_nothing(self):
        self.queue(1)
        calls = []
        with open(self.home / gh_budget.REPLAY_LOCK, "a+") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            report = gh_budget.replay(run=lambda a, c: calls.append(a) or subprocess.CompletedProcess([], 0, "", ""))
        self.assertIn("Another replay", report)
        self.assertEqual([], calls)
        self.assertEqual(1, len(self.rows()))

    def test_a_command_that_raises_stays_queued_and_counts_a_failure(self):
        self.queue(4)

        def run(argv, cwd):
            raise subprocess.TimeoutExpired(argv, 120)

        self.assertIn("kept: gh issue close 4", gh_budget.replay(run=run))
        self.assertEqual(1, self.rows()[0]["attempts"])

    def test_a_rate_limit_stops_the_run_and_counts_no_failure(self):
        self.queue(1, 2)
        calls = []
        limited = subprocess.CompletedProcess([], 1, "", "API rate limit exceeded")
        with mock.patch.dict(os.environ, {"OLIVERCODE_GH_PROBE": "0"}):
            gh_budget.replay(run=lambda a, c: calls.append(a[-1]) or limited)
        self.assertEqual(["1"], calls)
        self.assertEqual([("1", None), ("2", None)], [(row["argv"][-1], row.get("attempts")) for row in self.rows()])


class TestResourceHold(Isolated):
    """The 2026-11-21 case: GraphQL at 0 while REST had 4892 calls left blocked every gh call until the reset (#669)."""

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

    def test_a_secondary_limit_holds_both(self):
        self.hook(WATCH, {"tool_input": {"command": "gh api repos/o/r/issues"}, "tool_response": {"stderr": "gh: You have exceeded a secondary rate limit. (HTTP 403)"}})
        self.assertTrue(self.hook(GUARD, {"tool_input": {"command": "gh api repos/o/r/issues/1"}}))
        self.assertTrue(self.hook(GUARD, {"tool_input": {"command": "gh issue list"}}))

    def test_a_rest_limit_leaves_graphql_free(self):
        self.hook(WATCH, {"tool_input": {"command": "gh api repos/o/r/issues"}, "tool_response": {"stderr": "gh: API rate limit exceeded for user ID 1. HTTP 403"}})
        self.assertTrue(self.hook(GUARD, {"tool_input": {"command": "gh api repos/o/r/issues/1"}}))
        self.assertIsNone(self.hook(GUARD, {"tool_input": {"command": "gh issue list"}}))

    def test_the_hold_runs_to_the_reset_the_account_reports_and_clears_itself(self):
        now = time.time()
        rates = {"rest": {"remaining": 4892, "reset": now + 3000}, "graphql": {"remaining": 0, "reset": now + 900}}
        with mock.patch.dict(os.environ, {"OLIVERCODE_GH_PROBE": "1"}):
            until = gh_budget.note_limit(resources=("graphql",), fetch=lambda: rates)
        self.assertAlmostEqual(now + 900, until, delta=5)
        self.assertEqual(0.0, gh_budget.blocked_until("rest"))
        state = json.loads((self.home / "gh-limit.json").read_text())
        state["graphql"] = time.time() - 1
        (self.home / "gh-limit.json").write_text(json.dumps(state))
        self.assertEqual("", gh_budget.refusal("graphql"))

    def test_a_queued_write_waits_for_the_reset_then_runs_once_and_is_reported(self):
        self._graphql_out()
        self.assertEqual(1, gh_budget.enqueue(["gh", "issue", "close", "783"], cwd=str(self.home)))
        calls = []
        self.assertIn("wait for the GraphQL reset", gh_budget.replay(run=lambda a, c: calls.append(a)))
        self.assertEqual([], calls)
        gh_budget.clear()
        done = subprocess.CompletedProcess([], 0, "", "")
        report = gh_budget.replay(run=lambda a, c: calls.append(a) or done)
        self.assertEqual([["gh", "issue", "close", "783"]], calls)
        self.assertIn("wrote: gh issue close 783", report)
        self.assertIn("wrote", (self.home / "gh-queue-report.txt").read_text())
        self.assertEqual("", gh_budget.replay(run=lambda a, c: done))
        sys.path.insert(0, str(REPO_ROOT / "scripts"))
        from lib import cmd_ghreplay
        self.assertEqual("", cmd_ghreplay.run(), "an idle job run prints nothing")
        with mock.patch.object(cmd_ghreplay.batch_project, "replay", side_effect=OSError("gh not found")), \
                mock.patch.object(cmd_ghreplay.gh_budget, "replay", return_value="wrote: gh issue close 9"):
            self.assertEqual("wrote: gh issue close 9\nboard queue not replayed: gh not found", cmd_ghreplay.run(),
                             "a board queue that cannot run is named after the gh part")

    def test_a_failed_replay_stays_queued(self):
        gh_budget.enqueue(["gh", "issue", "close", "5"], cwd=str(self.home))
        bad = subprocess.CompletedProcess([], 1, "", "boom")
        self.assertIn("kept: gh issue close 5", gh_budget.replay(run=lambda a, c: bad))
        self.assertIn("close", (self.home / "gh-queue.jsonl").read_text())

    def test_only_gh_commands_are_queued(self):
        with self.assertRaises(ValueError):
            gh_budget.enqueue(["rm", "-rf", "x"])

    def test_the_launchd_job_runs_the_replay(self):
        sys.path.insert(0, str(REPO_ROOT / "scripts"))
        from lib import cmd_ghreplay
        self.assertEqual(["gh-limit", "replay"], cmd_ghreplay.plist()["ProgramArguments"][-2:])
