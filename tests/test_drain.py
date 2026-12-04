"""`olivercode drain REPO`: ordering, skips, overlap, the one restart, blocker comment and the summary line. Every effect is injected."""

import contextlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import unittest
from concurrent.futures import wait
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock
from zoneinfo import ZoneInfo

from _support import REPO_ROOT, access, git, git_env, quiet, recorded_writes, scratch_repo, temp_dir

sys.path.insert(0, str(REPO_ROOT / "scripts"))
from lib import agent_loop, cli, cmd_drain, cmd_headsdown, cmd_owner, cmd_status, maintain, policy, run_lock, settle_stopped, storage  # noqa: E402


@contextlib.contextmanager
def queued_stories(cfg=None):
    """Patch the backlog config to `cfg` and collect the board moves the drain queues."""
    queued = []
    with mock.patch.object(cmd_drain, "backlog_config", lambda repo: cfg or {}), \
            mock.patch.object(cmd_drain.cmd_dispatch.batch_project, "with_queue", lambda fn: queued.extend(fn([])[1])):
        yield queued


ONE_TEST = "def test_one():\n    assert 1\n"
TWO_TESTS = ONE_TEST + "\n\ndef test_two():\n    assert 2\n"
OWN = {"author_association": "OWNER"}


def issue(n, body="", labels=(), title=None, status="Ready", size="S"):
    """A story Ready on the board and sized, with a Files area of its own unless the body names one (#1014)."""
    if "Files area:" not in body:
        body = f"{body}\nFiles area: scripts/story_{n}.py".lstrip()
    return {**OWN, "number": n, "title": title or f"Story {n}", "body": body, "labels": [{"name": l} for l in labels], "comments": 0, "status": status, "size": size}


def said(*bodies, who="OWNER"):
    """Comment rows by an author of association `who`."""
    return [{"body": body, "author_association": who} for body in bodies]


def reads(*pages):
    """A runner that answers a paged comment read with `pages`, as `gh api --paginate --slurp` prints them."""
    return lambda args: subprocess.CompletedProcess(args, 0, json.dumps(list(pages)), "")


class FakeIo:
    def __init__(self, issues, cap=2, builds=None, land_ok=True, stops=None):
        self.agent, self.moved, self.released, self.already, self.kept, self.on_main = "drain", [], [], False, [], set()
        self.ghost_land = False
        self.kept_reasons = []
        self.refuse_close = ""
        self.slug, self.issues, self.cap, self.builds, self.land_ok, self.tokens = "o/r", list(issues), cap, builds or {}, land_ok, 10
        self.saved = set()  # stories whose card goes to Backlog (#1328, #1531)
        self.stops, self.owner = stops or {}, []  # story number -> the policy stop its builder hit; the owner-queue lines written
        self.closed, self.comments, self.started, self.claims, self.lock = [], [], [], set(), threading.Lock()
        self.active, self.peak_overlap = set(), []
        self.deps = {}  # story number -> the numbers of the stories that block it (#1064)
        self.leads = {}  # story number -> (sha, subject) of the lead commit its work landed under (#988)

    def add_files_area(self, i):
        self.asked = getattr(self, "asked", []) + [i["number"]]
        if i["number"] not in self.found:
            return False
        i["body"] += "\nFiles area: " + self.found[i["number"]]
        return True

    found = {}  # story number -> the Files area the model names for it (#1316)
    def landed_lead(self, i): return self.leads.get(i["number"])
    def newly_gated(self, issues): return []
    def staged(self): return False
    def write_refusal(self): return ""
    def stopped(self, n, reason): self.stops_logged = getattr(self, "stops_logged", []) + [(n, reason)]

    def blockers(self, i, still_open):
        """The blockers of a story that are still open, as GitHub's dependency link would name them."""
        return [b for b in self.deps.get(i["number"], []) if b not in self.closed]

    def list_open(self):
        return [i for i in self.issues if i["number"] not in self.closed]

    def claimed(self, i): return "claimed by b1 at 2026-01-02T03:04:05Z" if i["number"] in self.claims else ""
    last_start = float("-inf")
    def capacity(self, held):
        return self.cap.pop(0) if isinstance(self.cap, list) and len(self.cap) > 1 else (self.cap[0] if isinstance(self.cap, list) else self.cap)
    def limit(self): return 4
    def claim(self, n, size=""): pass
    def beat(self, building): self.beats = getattr(self, "beats", []) + [list(building)]
    def worktree(self, n): return Path(f"/wt/{n}")
    def read_waves(self, wt): return [], []
    repo = Path("/repo")
    def pending(self, n): return False
    no_validation = False
    red = []  # the failing line the base check returns on each call, "" once the list is spent (#1431)
    def base_failure(self, fresh=False):
        self.fresh_checks = [*getattr(self, "fresh_checks", []), fresh]
        self.base_checks = getattr(self, "base_checks", 0) + 1
        return self.red.pop(0) if self.red else ""
    fix = None  # the story the failing base's check files, once (#1787)
    def fix_story(self, line, issues):
        self.asked_fix = [*getattr(self, "asked_fix", []), line]
        filed, self.fix = self.fix, None
        if isinstance(filed, Exception):
            raise filed
        if filed:
            self.issues.append(filed)
            return filed["number"]
    ci = []  # the failed CI run each read returns, "" once the list is spent (#1482)
    def ci_failure(self):
        self.ci_reads = getattr(self, "ci_reads", 0) + 1
        return self.ci.pop(0) if self.ci else ""
    def validation(self): return None if self.no_validation else ["bash", "scripts/validate.sh"]
    disk = []  # the free bytes each read returns, the last one from then on; with none the read fails, which counts as room (#1712)
    def free_space(self):
        return (self.disk.pop(0) if len(self.disk) > 1 else self.disk[0]) if self.disk else None
    leftovers = []  # the problem lines the removals return, or the exception they raise
    def clear_leftovers(self):
        self.cleared = getattr(self, "cleared", 0) + 1
        if isinstance(self.leftovers, Exception):
            raise self.leftovers
        return list(self.leftovers)
    intakes = 0
    def find_bugs(self): self.intakes += 1
    moves_on_land = False  # True makes each landed story move OliverCode's head (#1480)
    def code_head(self): return f"head{len(self.on_main) if self.moves_on_land else 0}"
    clock = 0.0  # the fake time an end time is compared with (#1650)
    def now(self): return self.clock

    def build(self, i, wt, note):
        n = i["number"]
        with self.lock:
            self.started.append(n)
            self.active.add(n)
            self.peak_overlap.append(set(self.active))
        script = self.builds.get(n)
        out = script.pop(0) if script else {"done": True, "reason": "ok", "tokens": self.tokens}
        with self.lock:
            self.active.discard(n)
        return {"tokens": self.tokens, "summary": "Run output: ok", **out}

    def commits(self, wt): return getattr(self, "commit_count", 1)
    def stack(self, items):
        self.stacked = getattr(self, "stacked", []) + [[n for _, n in items]]
        return self.stack_ok
    stack_ok = True
    land_refusals = []  # the gate's refusal text each landing returns before it lands (#1957)
    def land(self, wt, n):
        if self.land_refusals:
            return False, f"{cmd_drain.REFUSED} weakened-test\n\n{self.land_refusals.pop(0)}"
        if self.land_ok and not self.ghost_land:
            self.on_main.add(n)
        return self.land_ok, "RESULT pushed abc1234" if self.land_ok else "RESULT validate-failed"
    def comment(self, n, body): self.comments.append((n, body))
    def declare(self, n, lines): self.declared = [*getattr(self, "declared", []), (n, lines)]
    def close_by_script(self, wt, n, why, stage="landed"):
        self.close_args = (why, stage)
        if self.refuse_close:
            return False, self.refuse_close
        self.closed.append(n)
        self.moved.append(n)
        return True, ""
    def release(self, n): self.released.append(n)
    def checkout_blocker(self): return getattr(self, "blocker", "")
    def update_checkout(self): self.updated = getattr(self, "updated", 0) + 1; return True
    def set_card(self, n, fields): self.cards = getattr(self, "cards", []) + [(n, fields)]
    parks = {}  # story number -> the cause its parking comment names (#1348)
    def parked_for(self, n): return self.parks.get(n, "")
    def keep_open(self, n, reason=""): self.kept.append(n); self.kept_reasons.append((n, reason))
    def save_work(self, wt, n): return self.saves.get(n, [])
    saves = {}  # story number -> the files its stopped builder's work was saved with (#1328)
    def landed(self, n): return self.already or (n in self.on_main)
    def policy_stop(self, n, wt): return self.stops.get(n)
    def read_report(self, i, wt, report): return self.verdict
    def queue_owner(self, n, stop): self.owner.append((n, stop))


def state():
    return {"closed": [], "blocked": [], "sessions": 0, "tokens": 0, "restarts": {}}


class DrainCase(unittest.TestCase):
    def setUp(self):
        patch = mock.patch.object(cmd_drain.placement, "remove_landed")  # the fake worktrees at /wt/N are no folders, and a real git call slows the threads
        self.removed = patch.start()
        self.addCleanup(patch.stop)

    def run_drain(self, io, st=None):
        st = st or state()
        code, out = quiet(cmd_drain.drain, io, st, sleep=lambda s: None)
        return code, out, st

    def test_a_red_base_builds_only_p0_stories_and_posts_one_notification(self):  # #1431
        io = FakeIo([issue(1, "Priority: P1"), issue(2, "Priority: P0")], cap=1)
        io.red = ["FAIL: tests/test_x.py"] * 3
        with mock.patch.object(cmd_drain, "notify") as notify:
            _, _, st = self.run_drain(io)
        self.assertEqual([2], io.started)
        self.assertEqual([2], st["closed"])
        self.removed.assert_called_once_with(Path("/wt/2"))  # landing removes the worktree (#2092)
        self.assertEqual("FAIL: tests/test_x.py", st["red"])  # story 1 still waits, so the run-end row says why (#1490)
        notify.assert_called_once()
        self.assertIn("FAIL: tests/test_x.py", notify.call_args.args[0])
        self.assertIn("wait until staging passes", notify.call_args.args[0])

    def test_the_story_filed_for_a_red_base_is_built_while_routine_stories_wait(self):  # #1787
        fix = issue(9, "Priority: P0")
        for filed, built in ((fix, [9]), (RuntimeError("boom"), [])):
            io = FakeIo([issue(1, "Priority: P1")], cap=1, builds={9: [{"done": False, "fatal": True, "reason": "x"}]})
            io.red, io.fix = ["FAIL: gate"] * 3, filed
            with mock.patch.object(cmd_drain, "notify"):
                code, out, _ = self.run_drain(io)
            self.assertEqual((0, built, "FAIL: gate"), (code, io.started, io.asked_fix[0]))
        self.assertIn("No fix story was filed for the failing base: RuntimeError: boom.", out)

    def test_a_failed_ci_run_builds_only_p0_stories_and_logs_the_run(self):  # #1482
        io = FakeIo([issue(1, "Priority: P1"), issue(2, "Priority: P0")], cap=1)
        io.ci = ["CI run https://ci.test/9 failed"] * 3
        with mock.patch.object(cmd_drain, "notify") as notify:
            _, out, st = self.run_drain(io)
        self.assertEqual([2], io.started)
        self.assertEqual([2], st["closed"])
        self.assertEqual(1, out.count("https://ci.test/9"))
        notify.assert_called_once()

    def test_a_passing_ci_run_restores_the_usual_order_without_a_landing(self):  # #1482
        io = FakeIo([issue(1, "Priority: P1"), issue(2, "Priority: P0")], cap=1, builds={2: [{"done": False, "fatal": True, "reason": "x"}]})
        io.ci = ["CI run https://ci.test/9 failed"]  # failed on the first pick, passed on the next
        with mock.patch.object(cmd_drain, "notify"):
            _, _, st = self.run_drain(io)
        self.assertEqual([2, 1], io.started)
        self.assertEqual([1], st["closed"])

    def test_the_real_ci_read_names_a_failed_run_on_the_default_branch_in_one_call(self):  # #1482
        red = "CI run https://ci.test/9 failed"
        for newest_first, expected in ((("failure", "failure"), red), (("failure", "success"), ""), (("success", "failure"), ""), (("failure",), "")):  # #1492
            calls = []
            reply = json.dumps({"workflow_runs": [{"id": 9 - n, "conclusion": c, "html_url": f"https://ci.test/{9 - n}"} for n, c in enumerate(newest_first)]})
            io = cmd_drain.Io(Path("/repo"), "o/r", runner=lambda args: calls.append(args) or subprocess.CompletedProcess(args, 0, reply, ""))
            with mock.patch.object(io, "branch", return_value="staging"):
                self.assertEqual(expected, io.ci_failure())
            self.assertEqual([["api", "repos/o/r/actions/runs?branch=staging&status=completed&per_page=20"]], calls)

    def test_every_priority_builds_again_once_the_base_passes_after_a_landing(self):  # #1431
        io = FakeIo([issue(1, "Priority: P1"), issue(2, "Priority: P0")], cap=1)
        io.red = ["FAIL: gate"]  # red at the start, green on the check after story 2 lands
        with mock.patch.object(cmd_drain, "notify"):
            _, _, st = self.run_drain(io)
        self.assertEqual([2, 1], io.started)
        self.assertEqual([2, 1], st["closed"])
        self.assertNotIn("red", st)

    def test_a_passing_base_builds_every_story_without_a_notification(self):  # #1431
        io = FakeIo([issue(1, "Priority: P1"), issue(2, "Priority: P0")], cap=1)
        with mock.patch.object(cmd_drain, "notify") as notify:
            _, _, st = self.run_drain(io)
        self.assertEqual([2, 1], io.started)
        notify.assert_not_called()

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
        with mock.patch.object(cmd_drain, "RECHECK", 0.02, create=True):
            _, out, _ = self.run_drain(io)
        return seen["met"], seen["started"], out

    def test_a_story_that_becomes_ready_during_a_build_is_claimed_before_that_build_ends(self):  # #1583
        io = FakeIo([issue(1)], cap=4)
        met, _, _ = self.run_while_story_1_builds(io, lambda: io.issues.append(issue(2)), lambda reads: 2 in io.started)
        self.assertTrue(met)
        self.assertEqual([1, 2], sorted(io.closed))

    def test_a_full_drain_starts_a_newly_ready_story_only_after_a_builder_finishes(self):  # #1583
        io = FakeIo([issue(1)], cap=1)
        met, started, _ = self.run_while_story_1_builds(io, lambda: io.issues.append(issue(2)), lambda reads: len(reads) >= 4)
        self.assertEqual((True, [], [1, 2]), (met, started, io.started))  # no other builder ran during story 1's

    def test_a_recheck_with_nothing_new_reads_the_board_live_and_repeats_no_skip_line(self):  # #1583
        io = FakeIo([issue(1), issue(2, status="Backlog")], cap=4)
        reread = []
        met, started, out = self.run_while_story_1_builds(io, lambda: None, lambda reads: reread.extend(reads) or sum(reads) >= 3)
        self.assertEqual((True, [], [1]), (met, started, io.started))
        self.assertFalse(reread[0])  # the pick at the start keeps the shared board copy
        self.assertEqual(1, out.count("Skipped #2"))
        self.assertLess(cmd_drain.RECHECK, 300)

    def test_only_a_recheck_reads_the_board_past_the_shared_copy(self):  # #1583
        import check_board_hygiene
        io = cmd_drain.Io(Path("/repo"), "o/r")
        with mock.patch.object(cmd_drain, "backlog_config", return_value={}), mock.patch.object(check_board_hygiene, "load_items", return_value=[]) as load:
            io.board_cards()
            io.reread = True
            io.board_cards()
        self.assertEqual([True, False], [c.kwargs["use_cache"] for c in load.call_args_list])

    def test_a_story_whose_files_overlap_a_story_waiting_to_land_does_not_start(self):  # #1317
        io = FakeIo([issue(1, "Files area: scripts/x.py"), issue(2, "Files area: scripts/x.py")], cap=2)
        _, _, st = self.run_drain(io)
        self.assertEqual([1, 2], st["closed"])
        self.assertEqual([1, 2], io.started)
        self.assertEqual([], getattr(io, "stacked", []))

    def test_committed_stories_stack_validate_once_and_land_together(self):  # #1317
        io = FakeIo([issue(1), issue(2), issue(3)], cap=3)
        real_land = io.land
        def land(wt, n):
            for _ in range(200):  # the first land holds the queue until the other builders have started and committed
                if len(io.started) == 3:
                    break
                time.sleep(0.01)
            time.sleep(0.1)
            return real_land(wt, n)
        io.land = land
        _, _, st = self.run_drain(io)
        self.assertEqual([1, 2, 3], sorted(st["closed"]))
        self.assertTrue(io.stacked)  # a batch of two or more stacked, and a lone story never does
        self.assertTrue(all(len(batch) >= 2 for batch in io.stacked))
        self.assertLessEqual(len(io.stacked), 2)  # one validation per batch, not per story
        self.assertEqual(len(io.moved), 3)

    def test_a_committed_story_is_landed_when_github_cannot_be_read_after_it_commits(self):  # #1317
        io = FakeIo([issue(1)], cap=1)
        reads = iter([[issue(1)]])
        io.list_open = lambda: next(reads, None)
        code, _, st = self.run_drain(io)
        self.assertEqual(1, code)
        self.assertEqual([1], st["closed"])
        self.assertEqual([1], io.released)

    def test_a_failed_batch_validation_lands_the_passing_stories_and_returns_only_the_failing_one_to_ready(self):  # #1317, #1515
        io = FakeIo([issue(1), issue(2)], cap=2)
        io.stack_ok = False
        real_land = io.land
        def land(wt, n):
            if n == 2 and not io.on_main & {2} and io.started.count(2) == 1:
                return False, "RESULT validate-failed"
            return real_land(wt, n)
        io.land = land
        gate = threading.Event()
        real_build = io.build
        def build(i, wt, note):
            if i["number"] == 1:
                gate.wait(0.3)
            return real_build(i, wt, note)
        io.build = build
        with mock.patch.object(cmd_drain, "notify") as notify:
            _, _, st = self.run_drain(io)
        self.assertEqual(([1], [2], [1, 2]), (st["closed"], st["blocked"], sorted(io.started)))
        self.assertEqual(([2], [1, 2]), (io.kept, sorted(io.released)))
        self.assertEqual([(2, "Drain blocked: Landing failed: RESULT validate-failed")], io.comments)
        notify.assert_not_called()  # a story the drain retries sends nothing (#1950)

    def test_a_refused_landing_comments_its_refusal_and_promises_no_retry(self):  # #1539
        io = FakeIo([issue(1)])
        io.land = lambda wt, n: io.saved.add(n) or (False, f"{cmd_drain.REFUSED} rebase-conflict")
        with mock.patch.object(cmd_drain, "notify") as notify:
            self.run_drain(io)
        self.assertEqual(([(1, f"Drain blocked: Landing failed: {cmd_drain.REFUSED} rebase-conflict")], [1]), (io.comments, io.kept))
        notify.assert_not_called()  # the reason stays in the comment and in status (#1950)

    def test_a_refusal_ahead_of_the_reader_parks_the_story_as_a_refused_landing_does(self):  # #1551
        weak = "Refused: this commit weakens a test, so nothing landed: tests/test_x.py:1 removes 1 assertion(s) without removing the code they cover."
        io = FakeIo([issue(1)], builds={1: [{"done": False, "refused": weak, "reason": weak}] * 2})
        io.land = lambda wt, n: self.fail("a refused commit reached the landing")
        notes, build = [], io.build
        io.build = lambda i, wt, note: notes.append(note) or build(i, wt, note)
        with mock.patch.object(cmd_drain, "notify") as notify:
            _, _, st = self.run_drain(io)
        self.assertEqual(["", f"{cmd_drain.WAYS_OUT}\n\n{weak}"], notes)  # #1957: the builder's one second round holds the refusal and both ways out
        self.assertEqual([(1, f"Drain blocked: Landing failed: {cmd_drain.REFUSED} weakened-test\n\n{weak}")], io.comments)
        self.assertEqual(([1, 1], {1}, [1], [1]), (io.started, io.saved, io.kept, st["blocked"]))  # no crash restart, and the card goes to Backlog after the second round
        notify.assert_not_called()  # the reason stays in the comment and in status (#1950)

    def test_a_landing_refusal_goes_back_to_the_builder_which_declares_the_removal_and_the_story_lands(self):  # #1957
        refusal = "Refused: tests/t.py:1 removes 1 assertion(s)."
        for queued in (True, False):  # the landing queue's refusal and the builder loop's own landing
            with self.subTest(queued=queued):
                io = FakeIo([issue(1)], builds={1: [{"done": True}, {"done": True, "summary": "Fixed.\nRemoves assertions: tests/t.py::test_a\nRun output: ok"}]})
                io.land_refusals = [refusal]
                notes, build = [], io.build
                io.build = lambda i, wt, note: notes.append(note) or build(i, wt, note)
                if queued:
                    self.run_drain(io)
                else:
                    cmd_drain.work_story(io, issue(1), state())
                self.assertEqual(["", f"{cmd_drain.WAYS_OUT}\n\n{refusal}"], notes)
                self.assertEqual(([1, 1], [1], [(1, ["Removes assertions: tests/t.py::test_a"])], []), (io.started, io.closed, io.declared, io.comments))

    def test_a_report_with_no_run_output_goes_back_to_the_builder_once_and_then_blocks(self):  # #2025
        io = FakeIo([issue(1)], builds={1: [{"done": True, "summary": "Done."}, {"done": True, "summary": "Done."}]})
        notes, build = [], io.build
        io.build = lambda i, wt, note: notes.append(note) or build(i, wt, note)
        self.run_drain(io)
        self.assertEqual(["", cmd_drain.NO_RUN_OUTPUT], notes)  # asked once, and the second bare report is not asked again
        self.assertEqual(([], 1), (io.closed, len(io.comments)))  # blocked, and never sent to the reviewer

    def test_a_story_that_stops_with_saved_work_gets_one_comment_naming_branch_files_and_reason(self):
        """#1328"""
        io = FakeIo([issue(1)], cap=1, builds={1: [{"done": False, "reason": "max_turns"}] * 2})
        io.saves = {1: ["a.py", "b.py"]}
        self.run_drain(io)
        body = "\n".join(b for _, b in io.comments)
        self.assertEqual(1, len(io.comments))
        self.assertIn("story/1", body)
        self.assertIn("a.py, b.py", body)
        self.assertIn("max_turns", body)

    def test_orders_p0_first_and_skips_epics_claimed_and_owner_gated(self):
        io = FakeIo([issue(1, "Priority: P2"), issue(2, "Priority: P0"), issue(3, "Work type: Epic"), issue(4, labels=["owner-gate"]), issue(5), issue(6, "Priority: P1")], cap=1)
        io.claims.add(5)
        code, out, st = self.run_drain(io)
        self.assertEqual(io.started, [2, 6, 1])
        self.assertEqual(io.closed, [2, 6, 1])
        self.assertIn("Drain done: 3 stories closed", out)
        self.assertEqual(code, 0)

    def test_only_the_fields_line_or_the_label_marks_an_epic(self):  # #1514
        quoting = ("Scenario: A real epic\n    Given a body reading `Priority: P1. Size: L. Work type: Epic.`\n"
                   "    Work type: Epic\n\nPriority: P1. Size: S. Work type: Story.")
        io = FakeIo([issue(1, quoting), issue(2, "Priority: P1. Size: S. Work type: Epic.\r\n"), issue(3, "Priority: P1 · Size: L · Work type: Epic"),
                     issue(4, labels=["epic"])])
        self.run_drain(io)
        self.assertEqual([1], io.started)

    def test_never_two_builders_on_the_same_files(self):
        io = FakeIo([issue(1, "Files area: scripts/lib/cmd_drain.py"), issue(2, "Files area: scripts/lib/cmd_drain.py"), issue(3, "Files area: scripts/lib/cmd_land.py")], cap=3)
        self.run_drain(io)
        self.assertEqual(sorted(io.closed), [1, 2, 3])
        for active in io.peak_overlap:
            self.assertFalse({1, 2} <= active)

    def test_a_folder_and_a_file_inside_it_overlap_through_the_one_rule(self):
        io = FakeIo([issue(1, "Files area: scripts/lib"), issue(2, "Files area: scripts/lib/cmd_drain.py")], cap=2)
        self.run_drain(io)
        self.assertEqual(sorted(io.closed), [1, 2])
        for active in io.peak_overlap:
            self.assertFalse({1, 2} <= active)

    def test_only_ready_sized_stories_with_a_files_area_are_built_and_each_skip_is_named_once(self):
        io = FakeIo([issue(1, status="Backlog"), issue(2, size=""), {**issue(3), "body": "Priority: P0"}, issue(4), {**issue(5, status="Backlog", size=""), "body": ""}], cap=4)
        code, out, _ = self.run_drain(io)
        self.assertEqual(io.started, [4])
        self.assertIn("Skipped #1: it needs Status Ready (it is Backlog); set it on its card in the repo's Project.", out)
        self.assertIn("Skipped #2: it needs a Size of XS, S or M (it has none); set it on its card in the repo's Project.", out)
        self.assertIn("Skipped #5: it needs Status Ready (it is Backlog) and a Size of XS, S or M (it has none); set both on its card in the repo's Project.\n", out)  # #1511
        self.assertIn("Skipped #3: it names no Files area and none could be found.", out)
        self.assertEqual([3], io.asked)  # only the Ready, sized story with no area is asked about (#1316)
        self.assertEqual(1, out.count("Skipped #1:"))
        self.assertEqual(code, 0)

    def test_a_ready_story_with_no_files_area_gets_one_and_builds_in_the_same_run(self):
        """#1316"""
        io = FakeIo([{**issue(1), "body": "Priority: P1"}], cap=1)
        io.found = {1: "scripts/lib/cmd_drain.py"}
        code, out, _ = self.run_drain(io)
        self.assertEqual([1], io.started)
        self.assertEqual([1], io.asked)
        self.assertNotIn("Skipped", out)

    def test_add_files_area_edits_the_body_comments_and_refuses_an_untracked_file(self):
        """#1316"""
        repo = temp_dir(self)
        git(repo, "init", "-q")
        (repo / "a.py").write_text("x")
        git(repo, "add", "a.py")
        calls = []
        io = cmd_drain.Io(repo, "o/r", runner=lambda args: calls.append(args) or subprocess.CompletedProcess(args, 0, "", ""))
        for text, ok in (("Files area: a.py", True), ("Files area: b.py", False), ("Files area:", False), ("Files area: b.py\nCreates: b.py", True)):
            calls.clear()
            story = {**OWN, "number": 7, "title": "t", "body": "Creates: b.py" if "Creates" in text else "As the owner"}
            with mock.patch.object(cmd_drain.model, "run_cli", return_value={"code": 0, "text": text}) as ran:
                self.assertEqual(ok, io.add_files_area(story), text)
            self.assertEqual("haiku", ran.call_args.kwargs["model"])
            self.assertEqual(2 if ok else 0, len(calls))  # the body edit, then the comment
            self.assertEqual(ok, "Files area:" in story["body"])
        with mock.patch.object(cmd_drain.model, "run_cli", side_effect=cmd_drain.model.ModelError("no")):
            self.assertFalse(io.add_files_area({**OWN, "number": 8, "body": ""}))

    def test_the_files_area_call_is_logged_as_drain_overhead_and_never_as_a_build(self):  # #1660
        repo = temp_dir(self)
        git(repo, "init", "-q")
        mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(temp_dir(self))}).start()
        mock.patch.dict(agent_loop.STORY_SLUG).start()
        mock.patch.dict(agent_loop.SPEND).start()
        self.addCleanup(mock.patch.stopall)
        io = cmd_drain.Io(repo, "o/r", runner=lambda args: subprocess.CompletedProcess(args, 0, "", ""))
        answered = {"code": 1, "text": "", "session_id": "f1", "stop": "max_turns", "cost_usd": 0.1, "usage": {"input": 5}}
        for ran in (answered, cmd_drain.model.ModelTimeout("too slow", "f2"), cmd_drain.model.ModelError("never started")):
            with mock.patch.object(cmd_drain.model, "run_cli", side_effect=[ran]):
                self.assertFalse(io.add_files_area({**OWN, "number": 7, "body": ""}))
        rows = [json.loads(line) for line in agent_loop.run_log_lines()]
        self.assertEqual([("story-7-files", "overhead", "f1", "o/r"), ("story-7-files", "overhead", "f2", "o/r")],
                         [tuple(r[k] for k in ("story", "kind", "session", "slug")) for r in rows])
        self.assertEqual((5, 0.1), (rows[0]["input"], rows[0]["cost_usd"]))
        self.assertEqual("haiku", agent_loop.restart_model("story-7", "haiku"))
        self.assertEqual([], cmd_status.building_block(0, {}, rows, True, 0)[1])  # a stopped overhead call names no story to resume

    def test_a_blocked_story_waits_and_names_its_blocker(self):
        io = FakeIo([issue(1), issue(2)], cap=1)
        io.deps = {1: [9]}
        code, out, _ = self.run_drain(io)
        self.assertEqual(io.started, [2])
        self.assertIn("Skipped #1: it is blocked by open #9.", out)
        self.assertEqual(1, out.count("Skipped #1:"))

    def test_a_story_whose_blocker_closes_runs_in_priority_order(self):
        io = FakeIo([issue(1, "Priority: P0"), issue(2, "Priority: P1")], cap=1)
        io.deps = {1: [2]}
        code, out, st = self.run_drain(io)
        self.assertEqual(io.started, [2, 1])
        self.assertIn("Skipped #1: it is blocked by open #2.", out)
        self.assertEqual(({}, {}), (st["skipped"], st["why"]))  # a story that starts later is not reported at the run's end (#1510)

    def with_real_blockers(self, io, linked=()):
        """`io` answering blockers() as a real drain does, where `linked` are the open stories each dependency link read names."""
        rows = json.dumps([{"number": n, "state": "open"} for n in linked])
        io.blockers = cmd_drain.Io(Path("/repo"), "o/r", runner=lambda args: subprocess.CompletedProcess(args, 0, rows, "")).blockers
        return io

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
        _, out, _ = self.run_drain(io)
        self.assertEqual([2, 3, 1], io.started)
        self.assertIn("Skipped #1: it is blocked by open #2, #3.", out)
        self.assertIn("Skipped #1: it is blocked by open #3.", out)

    def test_a_story_waits_for_every_open_story_its_dependency_link_or_its_line_names(self):  # #1580
        story = {**issue(1, "Blocked by: #2, #7"), "issue_dependencies_summary": {"blocked_by": 2}}
        io = self.with_real_blockers(FakeIo([]), linked=[7, 8])
        self.assertEqual([2, 7, 8], io.blockers(story, {1, 2, 7}))

    def test_text_that_names_no_story_here_holds_nothing_and_links_still_apply(self):  # #1580
        linked = {"issue_dependencies_summary": {"blocked_by": 1}}
        for line in ("Blocked by: none.", "Blocked by: None, since #2 only shares a file.", "Blocked by: other/repo#2", "Blocked by: #1",
                     "Given a Blocked by: #2 line", "Blocked by:\n#2 is open"):
            io = self.with_real_blockers(FakeIo([]), linked=[7])
            self.assertEqual([], io.blockers(issue(1, line), {1, 2}), line)
            self.assertEqual([7], io.blockers({**issue(1, line), **linked}, {1, 2}), line)

    def test_the_default_blockers_read_only_open_ones_and_skip_the_call_when_none_are_open(self):
        calls = []

        def gh(args):
            calls.append(args)
            rows = [{"number": 7, "state": "open"}, {"number": 8, "state": "closed"}]
            return subprocess.CompletedProcess(args, 0, stdout=json.dumps(rows), stderr="")

        io = cmd_drain.Io(Path("/repo"), "o/r", runner=gh)
        self.assertEqual([], io.blockers({**OWN, "number": 1}, set()))
        self.assertEqual([], io.blockers({**OWN, "number": 1, "issue_dependencies_summary": {"blocked_by": 0, "total_blocked_by": 2}}, set()))
        self.assertEqual([], calls)
        self.assertEqual([7], io.blockers({**OWN, "number": 1, "issue_dependencies_summary": {"blocked_by": 1}}, set()))
        self.assertEqual(["api", "repos/o/r/issues/1/dependencies/blocked_by"], calls[0])

    def test_a_repo_with_no_validation_is_refused_before_any_builder_starts(self):
        io = FakeIo([issue(1)], cap=1)
        io.no_validation = True
        code, out, st = self.run_drain(io)
        self.assertEqual((io.started, st["blocked"]), ([], [1]))
        self.assertIn("Fix: add scripts/validate.sh", io.comments[0][1])

    def test_a_reason_a_restart_cannot_fix_blocks_the_story_without_a_new_session(self):
        io = FakeIo([issue(1)], cap=1, builds={1: [{"done": False, "fatal": True, "reason": "nothing checked the result"}]})
        code, out, st = self.run_drain(io)
        self.assertEqual((io.started, st["blocked"], st["sessions"]), ([1], [1], 1))

    def test_a_usage_limit_starts_no_new_builder_and_releases_the_story_unblocked(self):  # #1299
        limit = {"done": False, "usage_limit": True, "reason": "Claude usage limit reached: claude exited 1"}
        io = FakeIo([issue(1), issue(2)], cap=1, builds={1: [limit]})
        code, out, st = self.run_drain(io)
        self.assertEqual((io.started, io.kept, io.released, st["blocked"], st["sessions"]), ([1], [1], [1], [], 1))
        self.assertIn("usage limit", io.comments[0][1])
        self.assertIn("Drain stopped for the usage limit", out)

    def test_a_stuck_or_backstop_stop_comments_the_reason_returns_the_card_and_starts_no_restart(self):  # #1318, #1515
        for flag, reason in (("stuck", "Stuck: rounds 1 and 2 failed validation the same way, so no further round starts."),
                             ("capped", "Spend $12.10 (API-price equivalent, not billed) reached the backstop of $12.00, so no further round starts.")):
            io = FakeIo([issue(1)], builds={1: [{"done": False, flag: True, "reason": reason}]})
            io.saves = {1: ["a.py"]}  # saved work would send the card to Backlog, so none is saved
            io.save_work = lambda wt, n: self.fail("a stuck or capped story saved its work")
            _, _, st = self.run_drain(io)
            self.assertEqual(([1], [1], [1], 1), (io.started, io.kept, st["blocked"], st["sessions"]), flag)
            self.assertEqual([(1, f"Drain stopped: {reason}")], io.comments)

    def test_a_story_whose_rounds_changed_nothing_waits_for_the_owner_with_the_builders_reply(self):  # #1531
        idle = {"done": False, "stuck": True, "idle": True, "reason": "Stuck: rounds 1 and 2 changed nothing.", "summary": "I cannot meet scenario 2."}
        for builds in ([idle], [{"done": False, "reason": "claude exited 1"}, idle]):
            stops = {1: {"rule": "r", "gate": ""}} if len(builds) == 1 else {}  # a policy ask in the same run adds no second comment or line
            io = FakeIo([issue(1)], builds={1: [dict(b) for b in builds]}, stops=stops)
            io.commit_count = 0
            io.save_work = lambda wt, n: self.fail("a story whose rounds changed nothing saved its work")
            with mock.patch.object(cmd_drain, "notify") as notify:
                _, _, st = self.run_drain(io)
            self.assertEqual((len(builds), {1}, [1], [1]), (len(io.started), io.saved, io.kept, st["blocked"]))
            self.assertEqual(1, len(io.comments))
            self.assertTrue(io.comments[0][1].startswith(cmd_drain.IDLE))
            self.assertIn("I cannot meet scenario 2.", io.comments[0][1])
            self.assertEqual([1], [n for n, _ in io.owner])
            notify.assert_not_called()  # the reason stays in the comment and in status (#1950)

    def test_a_crashed_or_timed_out_builder_restarts_once_on_the_same_worktree_then_lands(self):  # #1515
        for reason in ("claude exited 1 in round 1.", "claude -p ran past 1800 seconds and was stopped."):
            io = FakeIo([issue(1)], builds={1: [{"done": False, "reason": reason}]})
            builds, real = [], io.build
            io.build = lambda i, wt, note: builds.append((wt, note)) or real(i, wt, note)
            _, _, st = self.run_drain(io)
            self.assertEqual([(Path("/wt/1"), ""), (Path("/wt/1"), reason)], builds)
            self.assertEqual(([1], 2, []), (io.closed, st["sessions"], io.comments))

    def test_a_second_crash_comments_the_blocker_starts_no_third_builder_and_moves_on(self):  # #1515
        dead = {"done": False, "reason": "out of budget"}
        io = FakeIo([issue(1, "Priority: P0"), issue(2)], cap=1, builds={1: [dict(dead) for _ in range(3)]})
        _, out, st = self.run_drain(io)
        self.assertEqual(io.started.count(1), 2)
        self.assertEqual(io.closed, [2])
        self.assertEqual([n for n, _ in io.comments if n == 1], [1])
        self.assertIn("out of budget", io.comments[0][1])
        self.assertTrue(io.comments[0][1].startswith("Drain blocked: the builder crashed or timed out again"))
        self.assertEqual(st["blocked"], [1])

    def test_a_restarted_builder_that_gets_stuck_stops_with_that_reason(self):  # #1515
        io = FakeIo([issue(1)], builds={1: [{"done": False, "reason": "claude exited 1"}, {"done": False, "stuck": True, "reason": "Stuck: same failure"}]})
        _, _, st = self.run_drain(io)
        self.assertEqual(([1, 1], [1], [(1, "Drain stopped: Stuck: same failure")]), (io.started, st["blocked"], io.comments))

    def test_a_mate_whose_work_landed_under_a_lead_is_not_built_again(self):
        """#988: no builder starts, the story stays open on Ready, and one comment names the lead commit for the owner."""
        io = FakeIo([issue(1)])
        io.leads[1] = ("0123456789ab", "Fix the thing (#976)")
        _, _, st = self.run_drain(io)
        self.assertEqual([], io.started)
        self.assertEqual([1], io.kept)
        self.assertEqual([1], st["blocked"])
        self.assertIn("Fix the thing (#976)", io.comments[0][1])

    def test_the_default_drain_fills_the_machine_limit_and_parallel_overrides_it(self):
        """#1055: with no flag a drain runs up to maxBuilders less what other repos build; --parallel N wins; a bad N is refused."""
        for target, name, value in ((cmd_drain.os, "getloadavg", (0.0, 0.0, 0.0)), (cmd_drain.local_config, "max_builders", 4)):
            patcher = mock.patch.object(target, name, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)
        calm = mock.patch("lib.health_checks.memory_pressure", return_value=(1, "", 0))
        calm.start()
        self.addCleanup(calm.stop)
        with mock.patch.object(cmd_drain.run_lock, "building_elsewhere", return_value=3):
            self.assertEqual(1, cmd_drain.Io(Path("/nonexistent"), "o/r").capacity(1))
            self.assertEqual(3, cmd_drain.Io(Path("/nonexistent"), "o/r", parallel=3).capacity(2))
            io = cmd_drain.Io(Path("/nonexistent"), "o/r")  # #2091: a load hold names the busiest processes once and reaches the run report after ten minutes
            ps = mock.Mock(stdout=f"{os.getpid()} 1 5.0 /bin/builder\n9 1 190.0 /Apps/Chrome\n8 1 40.0 /usr/mds\n7 1 3.0 /bin/x\n")
            with mock.patch.object(cmd_drain.os, "getloadavg", return_value=(99.0, 0, 0)), mock.patch.object(cmd_drain.subprocess, "run", return_value=ps), \
                    mock.patch.object(cmd_drain.time, "monotonic", side_effect=[1000.0, 1000.0, 1000.0, 1000.0 + cmd_drain.HOLD_REPORT]), \
                    contextlib.redirect_stdout(io_out := __import__("io").StringIO()):
                self.assertEqual(1, io.capacity(1))
                io.capacity(1)
            self.assertIn("Chrome 190%, mds 40%, builder 5%; OliverCode's own processes are among them", io_out.getvalue())
            self.assertEqual(1, io_out.getvalue().count("Holding"))
            self.assertIn("held for load for 10 minutes", io.hold_told)
        with mock.patch.object(cmd_drain.run_lock, "building_elsewhere", return_value=6):
            self.assertEqual([0, 0], [cmd_drain.Io(Path("/nonexistent"), "o/r").capacity(held) for held in (0, 1)])
        seen = []
        factory = lambda repo, slug, parallel=None: seen.append(parallel) or FakeIo([])
        with mock.patch.object(cmd_drain, "resolve_repo", return_value=Path("/nonexistent")), mock.patch.object(cmd_drain, "backlog_config",
                                                                                                             return_value={"repoOwner": "o", "repoName": "r"}), \
                mock.patch("lib.cmd_status.write_digest"):
            quiet(cmd_drain.command_drain, ["r", "--foreground"], factory, lambda s: None)
            quiet(cmd_drain.command_drain, ["r", "--parallel", "2", "--foreground"], factory, lambda s: None)
            code, _ = quiet(cmd_drain.command_drain, ["r", "--parallel", "0", "--foreground"], factory, lambda s: None)
        self.assertEqual([None, 2], seen)
        self.assertEqual(2, code)

    def test_a_story_whose_files_area_names_a_folder_is_skipped_and_the_rest_run(self):
        """#1077: a folder-wide area overlapped every story and held a 4-builder drain to 1."""
        repo = temp_dir(self)
        (repo / "scripts" / "lib").mkdir(parents=True)
        wide = issue(1, body="Files area: scripts/lib, tests")
        self.assertIn("names the folder scripts/lib", cmd_drain.skip_reason(wide, repo)[1])
        self.assertEqual(("", ""), cmd_drain.skip_reason(issue(2), repo))
        io = FakeIo([wide, issue(2), issue(3)], cap=4)
        io.repo = repo
        _, out, _ = self.run_drain(io)
        self.assertEqual({2, 3}, set(io.started))
        self.assertIn("Skipped #1", out)

    def test_an_l_or_xl_story_is_skipped_for_splitting_and_the_rest_run(self):
        """#1307: a large story is split into S and M stories before it costs anything."""
        for size in ("L", "XL"):
            self.assertIn("drain skips it until its Size is XS, S or M", cmd_drain.skip_reason(issue(1, f"Size: {size}", size=size))[1])
            self.assertEqual("size", cmd_drain.skip_reason(issue(1, f"Size: {size}", size=size))[0])
        for size in ("XS", "S", "M"):
            self.assertEqual(("", ""), cmd_drain.skip_reason(issue(2, f"Size: {size}", size=size)))
        io = FakeIo([issue(1, "Size: XL", size="XL"), issue(2)], cap=4)
        _, out, _ = self.run_drain(io)
        self.assertEqual([2], io.started)
        self.assertIn("Skipped #1", out)

    def test_the_text_size_decides_the_refusal_and_a_mismatch_is_logged_once(self):
        """#1342: the card says XL and the text says M, so the story builds; text L refuses; no Size line falls back to the body length."""
        io = FakeIo([issue(1, "Size: M", size="XL")], cap=4)
        _, out, _ = self.run_drain(io)
        self.assertEqual([1], io.started)
        self.assertEqual(1, out.count("its card says Size XL but its text says M"))
        self.assertIn("drain skips it", cmd_drain.skip_reason(issue(2, "Size: L", size="S"))[1])
        self.assertEqual(("", ""), cmd_drain.skip_reason(issue(3, size="XL")))  # a short body with no Size line reads as XS

    def test_a_mismatched_card_is_set_from_the_text_and_a_parked_story_returns_when_its_cause_is_gone(self):
        """#1348: the card follows the text Size; Backlog stories parked for an overlap or a fitting Size go to Ready with one comment; a text Size XL stays."""
        io = FakeIo([issue(1, "Size: S", size="XL"), issue(2, "Size: S", status="Backlog"), issue(3, "Size: XL", status="Backlog")], cap=4)
        io.parks = {2: "overlap", 3: "size"}
        self.run_drain(io)
        self.assertIn((1, {"size": "S"}), io.cards)
        self.assertIn((2, {"status": "Ready"}), io.cards)
        self.assertEqual([2], [n for n, b in io.comments if b.startswith("Back to Ready:")])
        self.assertNotIn((3, {"status": "Ready"}), io.cards)
        self.assertNotIn(3, io.started)

    def test_the_parking_cause_reads_each_comment_in_order(self):
        """#1348: a story parked, returned and parked again reads as parked, and a comment's own blank lines do not split it."""
        def io_for(*bodies):
            return cmd_drain.Io(Path("/repo"), "o/r", runner=reads(said(*bodies)))
        park, back = "#5 shares a.py in its Files area.", "Back to Ready: the drain builds stories that share files one after the other."
        self.assertEqual("overlap", io_for(park, back, park).parked_for(1))
        self.assertEqual("", io_for(park, back).parked_for(1))
        self.assertEqual("size", io_for("Parked.\n\nSize XL is too large for one builder session.").parked_for(1))
        self.assertEqual("", io_for("Size XL is too large for one builder session.\n\nBack to Ready: its text Size S fits one builder.").parked_for(1))

    def test_a_story_from_someone_else_starts_no_builder_and_no_model_reads_it(self):  # #1627
        outside = {**issue(1), "body": "Priority: P0", "author_association": "NONE"}  # no Files area, which a model would add
        io = FakeIo([outside, {**issue(2), "author_association": "CONTRIBUTOR"}, {**issue(3), "author_association": "MEMBER"}], cap=4)
        _, out, st = self.run_drain(io)
        self.assertEqual(([3], []), (io.started, getattr(io, "asked", [])))
        for n in (1, 2):
            self.assertIn(f"Skipped #{n}: {cmd_drain.cmd_dispatch.OUTSIDER}.", out)
            self.assertEqual(cmd_drain.cmd_dispatch.OUTSIDER, st["why"][n])

    def test_an_outside_comment_moves_no_card(self):  # #1627
        park = "#1 shares a.py in its Files area."
        for rows in (said(park, who="NONE"), said(f"{cmd_drain.REFUSED} rebase-conflict", park, who="NONE")):
            io = FakeIo([issue(1, status="Backlog")])
            io.parked_for = cmd_drain.Io(Path("/repo"), "o/r", runner=reads(rows)).parked_for
            self.run_drain(io)
            self.assertEqual(([], [], []), (getattr(io, "cards", []), io.comments, io.started))
        reader = cmd_drain.Io(Path("/repo"), "o/r", runner=reads(said(park), said(f"{cmd_drain.REFUSED} x", who="NONE")))
        self.assertEqual("overlap", reader.parked_for(1))  # nor does it end the own people's parking

    def test_a_full_machine_waits_for_a_free_builder(self):
        """#1055: no free builder means wait, then start. #1821: the first wait says so, once."""
        io = FakeIo([issue(1)], cap=[0, 0, 0, 0, 1])
        naps, rows = [], []
        with mock.patch.object(cmd_drain.agent_loop, "log_stage", lambda *a, **k: rows.append((a[2], k.get("reason")))):
            _, out = quiet(cmd_drain.drain, io, cmd_drain.new_state(), sleep=naps.append)
        self.assertEqual(([1], 2), (io.started, len(naps)))
        why = "for a builder held by another repo's run, checking every 5 minutes for at most 60 minutes"
        self.assertEqual(1, out.count(f"Waiting {why}."))
        self.assertEqual([("waiting", why)], [r for r in rows if r[0] == "waiting"])

    def test_a_failing_base_keeps_waiting_for_a_builder_past_the_usual_limit(self):  # #2028
        io = FakeIo([issue(1, body="Priority: P0")], cap=[0] * 60 + [1])
        io.red = ["FAIL: test_x"]
        naps = []
        with mock.patch.object(cmd_drain.agent_loop, "log_stage", lambda *a, **k: None):
            _, out = quiet(cmd_drain.drain, io, cmd_drain.new_state(), sleep=naps.append)
        self.assertEqual([1], io.started)
        self.assertGreater(len(naps), cmd_drain.FULL_WAITS)
        self.assertIn("until the failing base is fixed", out)

    def test_a_held_story_is_not_restarted_or_pushed_and_one_comment_holds_the_finding(self):
        io = FakeIo([issue(1)], builds={1: [{"done": False, "held": "scripts/a.py: no test"}]})
        _, _, st = self.run_drain(io)
        self.assertEqual(io.started, [1])
        self.assertEqual(set(), io.on_main)
        self.assertEqual(io.kept, [1])
        self.assertEqual(st["blocked"], [1])
        self.assertEqual([1], [n for n, _ in io.comments])
        self.assertIn("scripts/a.py: no test", io.comments[0][1])
        self.assertIn("nothing was pushed", io.comments[0][1])

    def test_a_builder_with_no_commit_closes_on_a_report_the_reader_passes_and_else_waits(self):  # #1793
        report = "Scenario: A\nRun output:\nOK"
        built = {"done": False, "stuck": True, "no_commit": True, "reason": "no commit", "summary": report}
        for verdict, refuse, closed, saved, cards, said in (
                ({"verdict": "pass", "text": "PASS"}, "", [1], set(), None, ""),
                ({"verdict": "findings", "text": "Scenario B has no run output"}, "", [], {1}, None, "Unproven:\nScenario B has no run output"),
                ({"verdict": "pass", "text": "PASS"}, "branch story/1 holds a commit", [], set(), [(1, {"status": "Backlog"})], "holds a commit"),
                ({"verdict": "none", "text": "claude exited 1"}, "", [], set(), None, "reader failed")):
            with self.subTest(verdict=verdict["verdict"], refuse=refuse):
                io = FakeIo([issue(1)], builds={1: [dict(built)] * 2})  # a findings verdict gives the builder one more round (#1957)
                io.verdict, io.refuse_close = verdict, refuse
                notes, build = [], io.build
                io.build = lambda i, wt, note: notes.append(note) or build(i, wt, note)
                with mock.patch.object(cmd_drain, "notify"):
                    self.run_drain(io)
                if verdict["verdict"] == "findings":
                    self.assertEqual(["", f"{cmd_drain.UNPROVEN}\n\n{verdict['text']}"], notes)
                self.assertEqual(([1, 1] if verdict["verdict"] == "findings" else [1], closed, saved, cards), (io.started, io.closed, io.saved, getattr(io, "cards", None)))
                self.assertIn(said, " ".join(body for _, body in io.comments))
                if closed:
                    self.assertEqual(((report, "met"), []), (io.close_args, io.comments))

    def test_an_audit_story_runs_its_reader_waves_and_marks_only_the_files_a_reader_finished(self):  # #2004
        audit = issue(1, "Read with the audit skill.", title="Audit the repo")
        self.assertEqual([True, False], [cmd_drain.is_audit(audit), cmd_drain.is_audit(issue(2, "audit skill"))])
        io = FakeIo([audit], builds={1: [{"done": True, "reason": "ok"}]})
        io.read_waves = lambda wt: (["finding"], ["b.py"])
        notes, build = [], io.build
        io.build = lambda i, wt, note: notes.append(note) or build(i, wt, note)
        self.run_drain(io)
        self.assertIn("finding", notes[0])
        self.assertIn("b.py", notes[0])
        self.assertIn("docs/AUDITED.txt", notes[0])
        self.assertIn("b.py", " ".join(body for _, body in io.comments))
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
        replies = iter([{"code": 0, "text": "ok\nUnread: b.py"}, {"code": 1, "text": ""}])
        with mock.patch.object(cmd_drain.subprocess, "run", tool), mock.patch.object(cmd_drain.model, "run_cli", lambda *a, **k: ran.append(a[0]) or next(replies)):
            texts, unread = cmd_drain.Io(Path("/nonexistent"), "o/r").read_waves(Path("/wt/1"))
        self.assertEqual(([["a.py"]], ["b.py", "c.py"], 2), (marked, unread, len(ran)))

    def test_a_failed_reader_stops_the_story_with_its_cause_and_is_never_read_back_as_a_finding(self):  # #1489
        cause = "claude exited 1 in attempt 2, stop reason max_turns."
        io = FakeIo([issue(1)], builds={1: [{"done": False, "reader_failed": cause, "reason": "The reader failed"}]})
        _, _, st = self.run_drain(io)
        self.assertEqual(([1], [1], [1], set()), (io.started, io.kept, st["blocked"], io.on_main))
        self.assertEqual([1], [n for n, _ in io.comments])
        body = io.comments[0][1]
        for part in ("reader failed", "stop reason max_turns", "nothing was pushed"):
            self.assertIn(part, body)
        self.assertNotIn(cmd_drain.HELD, body)
        reader = cmd_drain.Io(Path("/nonexistent"), "o/r", runner=reads(said(body)))
        self.assertEqual("", reader.held_finding(1))

    def test_a_refused_push_starts_no_second_builder_and_says_why(self):
        """#1296: a push the repo refused is not the builder's to fix, so the story stops after one build with the push error."""
        io = FakeIo([issue(1)], land_ok=False)
        io.land = lambda wt, n: (False, "RESULT push-failed")
        _, _, st = self.run_drain(io)
        self.assertEqual(io.started, [1])
        self.assertEqual(st["blocked"], [1])
        self.assertIn("push-failed", io.comments[-1][1])

    def test_a_policy_stopped_builder_is_not_restarted_and_the_owner_hears_once(self):
        stop = {"rule": "triggers.deleteFiles", "gate": "Owner identifiers", "finding": "scripts/lib/x.py:4 owner identifier", "file": "scripts/lib/x.py"}
        io = FakeIo([issue(1)], builds={1: [{"done": False, "reason": "commit refused"}]}, stops={1: stop})
        io.commit_count = 0  # the builder left no commit, so the ask stops it (#1473)
        _, out, st = self.run_drain(io)
        self.assertEqual(io.started, [1])
        self.assertEqual(st["blocked"], [1])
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
        log.write_text("".join(rows), encoding="utf-8")

        class Replay(FakeIo):
            def policy_stop(self, n, wt):
                return cmd_drain.policy_stop_in("OliverCode-1012", "2026-11-23T16:12:00Z")

        io = Replay([issue(1012)], builds={1012: [{"done": False, "reason": "commit refused"} for _ in range(4)]})
        io.commit_count = 0
        with mock.patch.dict(os.environ, {"OLIVERCODE_FAILURE_LOG": str(log)}):
            _, out, st = self.run_drain(io)
        self.assertEqual(io.started, [1012])
        self.assertEqual(1, len(io.comments))
        self.assertIn("File: scripts/lib/owner.py", io.comments[0][1])
        self.assertEqual(st["blocked"], [1012])

    def test_a_builder_that_got_past_an_ask_and_committed_is_not_policy_stopped(self):  # #1473
        stop = {"rule": "triggers.deleteFiles", "gate": "", "finding": "", "file": "", "command": "git rm -r old"}
        io = FakeIo([issue(1)], builds={1: [{"done": True}]}, stops={1: stop}, land_ok=False)
        _, out, st = self.run_drain(io)
        self.assertEqual([], io.owner)
        self.assertFalse(any("Stopped by the policy" in c for _, c in io.comments))

    def test_the_logged_ask_names_its_command_and_the_stop_comment_repeats_it(self):  # #1473
        log = temp_dir(self) / "failures.log"
        with mock.patch.dict(os.environ, {"OLIVERCODE_FAILURE_LOG": str(log)}):
            start = "2000-01-01T00:00:00Z"
            policy.log_block(policy.Decision("ask", "triggers.deleteFiles", "r"), "OliverCode-9", "git rm -r " + "x" * 200)
            stop = cmd_drain.policy_stop_in("OliverCode-9", start)
        self.assertEqual("triggers.deleteFiles", stop["rule"])
        self.assertEqual(("git rm -r " + "x" * 200)[:120], stop["command"])
        self.assertIn("Command: git rm -r ", cmd_drain.policy_stop_comment(stop))

    def test_a_stop_with_no_policy_ask_in_the_run_is_not_a_stop(self):
        log_home = temp_dir(self)
        log = log_home / "failures.log"
        log.write_text("2026-11-23T16:12:00Z\tOliverCode-1012\tOwner identifiers\tscripts/lib/owner.py:9 found\n", encoding="utf-8")
        with mock.patch.dict(os.environ, {"OLIVERCODE_FAILURE_LOG": str(log)}):
            self.assertIsNone(cmd_drain.policy_stop_in("OliverCode-1012", "2026-11-23T16:00:00Z"))

    def test_the_owner_line_is_written_once_per_story_and_names_the_gate(self):
        home = temp_dir(self)
        stop = {"rule": "triggers.deleteFiles", "gate": "Owner identifiers", "finding": "", "file": ""}
        with mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(home)}):
            io = cmd_drain.Io(Path("/repo"), "o/r")
            io.queue_owner(1012, stop)
            io.queue_owner(1012, stop)
            open_steps = [i for i in cmd_owner.items() if i["status"] == "open"]
        self.assertEqual(1, len(open_steps))
        self.assertIn("Story #1012 waits on you", open_steps[0]["step"])
        self.assertIn("at the Owner identifiers gate", open_steps[0]["step"])

    def test_a_stop_for_rounds_that_changed_nothing_queues_one_owner_line_and_ends_an_earlier_parking(self):  # #1531
        parking = "It shares a.py in its Files area with #2."
        comments = [parking, f"{cmd_drain.IDLE} Stuck.\n\nThe builder's last reply:\n{parking}"]
        io = cmd_drain.Io(Path("/repo"), "o/r", runner=reads(said(*comments)))
        self.assertEqual("", io.parked_for(7))
        with mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(temp_dir(self))}):
            io.queue_owner(7, {"why": "its builder's rounds changed nothing."})
            io.queue_owner(7, {"why": "its builder's rounds changed nothing."})
            steps = [(i["story"], i["step"]) for i in cmd_owner.items()]
        self.assertEqual([(7, "Story #7 waits on you: its builder's rounds changed nothing.")], steps)

    def test_a_landed_story_closes_through_the_script_with_no_builder_session(self):
        io = FakeIo([issue(1)])
        io.already = True
        io.land = lambda wt, n: self.fail("land ran for a story that was already on the default branch")
        self.run_drain(io)
        self.assertEqual(([], [1], [1]), (io.started, io.closed, io.moved))

    def test_a_refused_close_of_a_landed_story_leaves_the_card_where_it_is(self):
        io = FakeIo([issue(1)])
        io.already, io.refuse_close = True, "complete_story: #1 not completed"
        _, _, st = self.run_drain(io)
        self.assertEqual(([], [], [1]), (io.started, io.closed, st["blocked"]))
        self.assertEqual([], io.kept)
        self.assertIn("Close refused by complete_story.py", io.comments[0][1])

    def test_a_checkout_that_cannot_take_a_landing_stops_the_drain_before_any_build(self):  # #2026
        io = FakeIo([issue(1)])
        io.blocker = "the installed checkout is edited (a.py) and cannot take a landing"
        _, _, st = self.run_drain(io)
        self.assertEqual(([], []), (io.started, io.closed))

    def test_a_checkout_edited_after_the_start_lands_nothing_and_the_run_builds_on(self):  # #2094
        io = FakeIo([issue(1)])
        io.blocker = "the installed checkout is edited (a.py) and cannot take a landing"
        closed, why = cmd_drain.land_and_close(io, Path("/wt/1"), 1)
        self.assertEqual((False, io.blocker, []), (closed, why, io.closed))

    def test_a_close_refused_for_a_checkout_that_lacks_the_commit_is_retried_once_after_an_update(self):  # #2026
        io = FakeIo([issue(1)])
        refusals = iter(["the installed checkout at /oc lacks abc even after `olivercode update`", ""])
        close = io.close_by_script
        io.close_by_script = lambda wt, n, why, stage="landed": (False, r) if (r := next(refusals)) else close(wt, n, why, stage)
        cmd_drain.finish(io, Path("/wt/1"), 1, "pushed")
        self.assertEqual(([1], 1), (io.closed, io.updated))

    def test_checkout_blocker_updates_a_clean_checkout_that_is_behind_and_asks_the_owner_about_edits(self):  # #2026
        io = mock.Mock(agent="a")
        for lag, update_ok, asks, want in [((0, "clean"), True, 0, ""), ((3, "clean"), True, 0, ""), ((3, "clean"), False, 0, "failed"),
                                           ((0, "edited"), True, 1, "edited (a.py)"), ((3, "off main"), True, 1, "off main")]:
            with self.subTest(lag=lag, update_ok=update_ok), mock.patch.object(maintain, "main_checkout_lag", return_value=lag), \
                    mock.patch.object(cmd_drain.gitfiles, "out", return_value="a.py\n"), mock.patch.object(cmd_drain.cmd_owner, "add") as add:
                io.update_checkout.reset_mock(return_value=True)
                io.update_checkout.return_value = update_ok
                self.assertIn(want, cmd_drain.Io.checkout_blocker(io))
                self.assertEqual(asks, add.call_count)
                self.assertEqual(int(lag[0] > 0 and lag[1] == "clean"), io.update_checkout.call_count)

    def test_new_commits_land_before_the_landed_shortcut_and_no_commit_takes_it_only_when_main_holds_the_story(self):
        io = FakeIo([issue(1)])
        io.already = True
        landed = []
        io.land = lambda wt, n: landed.append(n) or (True, "RESULT pushed")
        self.assertEqual((True, "RESULT pushed"), cmd_drain.land_and_close(io, Path("/wt/1"), 1))
        self.assertEqual([1], landed)
        io.commits = lambda wt: 0
        self.assertEqual((True, "already on the default branch"), cmd_drain.land_and_close(io, Path("/wt/1"), 1))
        self.assertEqual([1], landed)
        io.already = False
        self.assertFalse(cmd_drain.land_and_close(io, Path("/wt/1"), 1)[0])

    def test_one_crashed_worker_blocks_its_story_and_the_others_continue(self):
        io = FakeIo([issue(1, "Priority: P0"), issue(2)], cap=1)
        real = io.build
        def build(i, wt, note):
            if i["number"] == 1:
                raise ValueError("boom")
            return real(i, wt, note)
        io.build = build
        code, _, st = self.run_drain(io)
        self.assertEqual((0, [1], [2]), (code, st["blocked"], st["closed"]))
        self.assertEqual(1, io.released.count(1))  # one release comment, not a second from the reaper (#1875)
        self.assertTrue(any(n == 1 and "boom" in body for n, body in io.comments))

    def test_a_landing_that_puts_nothing_on_the_default_branch_closes_nothing(self):
        io = FakeIo([issue(1)])
        io.ghost_land = True
        self.run_drain(io)
        self.assertEqual((io.closed, io.moved, io.kept), ([], [], [1]))

    def test_a_blocked_story_stays_open_and_returns_to_ready(self):
        io = FakeIo([issue(1)], builds={1: [{"done": False, "reason": "claude exited 1 in round 1."} for _ in range(4)]})
        self.run_drain(io)
        self.assertEqual((io.closed, io.kept), ([], [1]))

    def test_the_claim_is_released_after_a_landing_and_after_a_blocker(self):
        io = FakeIo([issue(1), issue(2)], cap=1, builds={2: [{"done": False, "reason": "out of budget"} for _ in range(4)]})
        self.run_drain(io)
        self.assertEqual((io.closed, io.moved, sorted(io.released)), ([1], [1], [1, 2]))

    def test_empty_board_prints_one_summary_line(self):
        code, out, _ = self.run_drain(FakeIo([]))
        self.assertEqual(out.strip(), "Drain done: 0 stories closed, 0 blocked, 0 sessions, 0 tokens.")

    def hold_clock(self, holds):
        """Patch the hold: `holds` is the list of epoch offsets blocked_until returns in turn (0 = free). Returns the sleeps and logged rows."""
        naps, rows = [], []
        offsets = list(holds)
        def blocked(resource=""):
            off = offsets.pop(0) if len(offsets) > 1 else offsets[0]
            return time.time() + off if off else 0.0
        return naps, rows, blocked

    def test_a_hold_before_the_board_is_read_waits_for_the_reset_then_builds(self):  # #1314
        io = FakeIo([issue(1)])
        naps, rows, blocked = self.hold_clock([600, 0])
        with mock.patch.object(cmd_drain.gh_budget, "blocked_until", blocked), mock.patch.object(cmd_drain.gh_budget, "replay") as replay, \
                mock.patch.object(cmd_drain.agent_loop, "log_stage", lambda *a, **k: rows.append((a[2], k.get("reason", "")))):
            code, out = quiet(cmd_drain.drain, io, state(), sleep=naps.append)
        self.assertEqual((code, io.started, [r[0] for r in rows if r[0] == "waiting"]), (0, [1], ["waiting"]))
        self.assertTrue(590 < naps[0] < 620)
        replay.assert_called_once()

    def test_a_hold_that_starts_mid_run_lets_builders_finish_then_waits(self):  # #1314
        io = FakeIo([issue(1), issue(2)], cap=1)
        naps, rows, blocked = self.hold_clock([0, 600, 0])
        with mock.patch.object(cmd_drain.gh_budget, "blocked_until", blocked), mock.patch.object(cmd_drain.gh_budget, "replay"), \
                mock.patch.object(cmd_drain.agent_loop, "log_stage", lambda *a, **k: rows.append((a[2], k.get("reason", "")))):
            code, out = quiet(cmd_drain.drain, io, state(), sleep=naps.append)
        self.assertEqual((code, sorted(io.started), len(naps)), (0, [1, 2], 1))

    def test_a_hold_still_on_after_the_wait_stops_the_run_and_names_it(self):  # #1314
        io = FakeIo([issue(1)])
        naps, rows, blocked = self.hold_clock([600])
        st = state()
        with mock.patch.object(cmd_drain.gh_budget, "blocked_until", blocked), mock.patch.object(cmd_drain.gh_budget, "replay"), \
                mock.patch.object(cmd_drain.agent_loop, "log_stage", lambda *a, **k: rows.append((a[2], k.get("reason", "")))):
            code, out = quiet(cmd_drain.drain, io, st, sleep=naps.append)
        self.assertEqual((code, io.started, len(naps), [r[0] for r in rows]), (1, [], 1, ["waiting", "stopped"]))
        self.assertIn("still on after the reset", st["held"])

    def test_a_hold_notifies_once_when_the_wait_starts_and_once_when_the_run_quits(self):  # #1325
        io = FakeIo([issue(1)])
        naps, rows, blocked = self.hold_clock([600])
        with mock.patch.object(cmd_drain.gh_budget, "blocked_until", blocked), mock.patch.object(cmd_drain.gh_budget, "replay"), \
                mock.patch.object(cmd_drain.agent_loop, "log_stage", lambda *a, **k: rows.append((a[2], k.get("reason", "")))), \
                mock.patch.object(cmd_drain, "notify") as notify:
            quiet(cmd_drain.drain, io, state(), sleep=naps.append)
        texts = [c.args[0] for c in notify.call_args_list]
        self.assertEqual(len(texts), 2)
        self.assertIn("Paused for GitHub's limit. Back at about", texts[0])
        self.assertIn("Stopped at GitHub's limit", texts[1])
        self.assertTrue(all(len(t) <= 110 for t in texts))
        self.assertNotIn("still on after the reset it named", texts[1])
        self.assertNotIn("rate-limit", texts[0] + texts[1])

    def test_no_hold_means_no_waiting_row(self):  # #1314
        io = FakeIo([issue(1)])
        naps, rows, blocked = self.hold_clock([0])
        with mock.patch.object(cmd_drain.gh_budget, "blocked_until", blocked), mock.patch.object(cmd_drain.agent_loop, "log_stage", lambda *a, **k: rows.append(a[2])):
            quiet(cmd_drain.drain, io, state(), sleep=naps.append)
        self.assertEqual((naps, "waiting" in rows), ([], False))

    def test_a_board_rest_cannot_read_stops_the_drain_with_that_reason_and_one_stopped_row(self):  # #1310
        io = FakeIo([])
        io.unread = "the board could not be read over REST"
        io.list_open = lambda: None
        rows = []
        with mock.patch.object(cmd_drain.agent_loop, "log_stage", lambda *a, **k: rows.append((a[2], k.get("reason", "")))):
            code, out = quiet(cmd_drain.drain, io, state())
        self.assertEqual((code, rows), (1, [("stopped", io.unread)]))
        self.assertIn("the board could not be read over REST", out)

    def test_board_cards_keeps_the_reason_the_board_read_stopped_with(self):  # #1310
        io = cmd_drain.Io.__new__(cmd_drain.Io)
        io.repo = Path("/repo")
        import check_board_hygiene
        with mock.patch.object(cmd_drain, "backlog_config", return_value={}), \
                mock.patch.object(check_board_hygiene, "load_items", side_effect=SystemExit("the board could not be read over REST")):
            self.assertIsNone(io.board_cards())
        self.assertEqual("the board could not be read over REST", io.unread)
        io.slug = "o/r"
        with mock.patch.object(cmd_drain, "fetch_open", return_value=None):  # a later REST failure leaves no earlier reason
            self.assertIsNone(io.list_open())
        self.assertEqual("", io.unread)

    def test_command_refuses_bad_arguments(self):
        self.assertEqual(quiet(cmd_drain.command_drain, [])[0], 2)
        self.assertEqual(quiet(cmd_drain.command_drain, ["/nonexistent-repo-xyz"])[0], 1)

    def test_a_bare_repo_name_resolves_under_repo_root_from_any_checkout(self):
        """#1298: a checkout outside repoRoot still finds `my-repo` under repoRoot."""
        root = temp_dir(self)
        repo = Path(root) / "my-repo"
        (repo / "docs").mkdir(parents=True)
        (repo / "docs" / "backlog-config.json").write_text("{}")
        with mock.patch.object(cmd_drain, "placement_config", return_value=mock.Mock(root=Path(root))), \
                mock.patch.object(cmd_drain, "OC_ROOT", Path(root) / "_worktrees" / "oc-staging"):
            self.assertEqual(repo.resolve(), cmd_drain.resolve_repo("my-repo"))

    def test_a_bare_repo_name_finds_a_worktree_and_prefers_repo_root(self):
        """#1336: PATH runs a checkout directly under repoRoot, and `oc-staging` sits in repoRoot/_worktrees."""
        root = Path(temp_dir(self))
        made = {}
        for key, rel in (("tree", "_worktrees/oc-staging"), ("top", "oc-staging")):
            made[key] = root / rel
            (made[key] / "docs").mkdir(parents=True)
            (made[key] / "docs" / "backlog-config.json").write_text("{}")
        with mock.patch.object(cmd_drain, "placement_config", return_value=mock.Mock(root=root)), mock.patch.object(cmd_drain, "OC_ROOT", root / "olivercode"):
            self.assertEqual(made["top"].resolve(), cmd_drain.resolve_repo("oc-staging"))
            (made["top"] / "docs" / "backlog-config.json").unlink()
            self.assertEqual(made["tree"].resolve(), cmd_drain.resolve_repo("oc-staging"))
            self.assertIsNone(cmd_drain.resolve_repo("missing-repo"))

    def test_a_drain_of_the_engine_repository_refuses_and_a_scratch_copy_does_not(self):
        """#1278, #1293: any OliverCode checkout is refused unless this machine's settings name an engineBranch."""
        code, out = quiet(cmd_drain.command_drain, [str(cmd_drain.OC_ROOT)])
        self.assertEqual(1, code)
        self.assertIn("Engine changes are the owner's", out)
        self.assertFalse(cmd_drain.cmd_dispatch.is_engine(temp_dir(self)))

    def test_without_an_engine_branch_the_default_is_the_origin_head_of_a_clone_the_test_builds(self):  # #1628
        """The checkout's own branch and remotes do not matter: a clone of a repo whose trunk is `trunk` has origin/HEAD `trunk`."""
        settings = temp_dir(self) / "olivercode.local.json"
        settings.write_text("{}")
        src = scratch_repo(temp_dir(self) / "src", branch="trunk")
        (src / "a.py").write_text("x")
        git(src, "add", "a.py")
        git(src, "commit", "-q", "-m", "init")
        clone = temp_dir(self) / "clone"
        git(clone.parent, "clone", "-q", str(src), str(clone))
        with mock.patch.dict(os.environ, {"OLIVERCODE_LOCAL_CONFIG": str(settings)}):
            self.assertEqual("trunk", cmd_drain.agent_loop.default_branch(clone))

    def test_the_owners_engine_branch_allows_the_build_and_lands_it_on_staging(self):
        settings = temp_dir(self) / "olivercode.local.json"
        settings.write_text('{"engineBranch": "staging"}')
        with mock.patch.dict(os.environ, {"OLIVERCODE_LOCAL_CONFIG": str(settings)}):
            self.assertFalse(cmd_drain.cmd_dispatch.is_engine(cmd_drain.OC_ROOT))
            self.assertEqual("staging", cmd_drain.agent_loop.default_branch(cmd_drain.OC_ROOT))
            self.assertNotEqual("staging", cmd_drain.agent_loop.default_branch(temp_dir(self)))


class Steered(FakeIo):
    """A FakeIo under drain's own capacity rules, where each build runs until the test opens its gate (#1672)."""
    capacity, note_load_hold, parallel = cmd_drain.Io.capacity, cmd_drain.Io.note_load_hold, None
    hold_since, hold_cause, hold_told = None, "", ""

    def __init__(self, issues):
        super().__init__(issues)
        self.gates = {i["number"]: threading.Event() for i in issues}

    def build(self, i, wt, note):
        self.gates[i["number"]].wait(5)
        return super().build(i, wt, note)


class BuilderCount(unittest.TestCase):
    """#1672: the builder count follows load and memory. The computer, its load, its memory pressure and the clock are faked."""

    def setUp(self):
        home = temp_dir(self)
        self.config = home / "local.json"
        self.config.write_text("{}")
        self.cores, self.gb, self.load, self.level, self.clock = 8, 8, 8.0, 1, 1000.0
        sysconf = os.sysconf
        for patcher in (mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(home), "OLIVERCODE_LOCAL_CONFIG": str(self.config)}),
                        mock.patch.object(os, "cpu_count", lambda: self.cores),
                        mock.patch.object(os, "sysconf", lambda name: {"SC_PAGE_SIZE": 2**30, "SC_PHYS_PAGES": self.gb}.get(name) or sysconf(name)),
                        mock.patch.object(os, "getloadavg", lambda: (self.load, 0.0, 0.0)),
                        mock.patch("lib.health_checks._sysctl_text", lambda: f"kern.memorystatus_vm_pressure_level: {self.level}"),
                        mock.patch.object(cmd_drain.time, "monotonic", lambda: self.clock)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def allowed(self, held, since=10_000, parallel=None):
        """What a drain that holds `held` builders and last started one `since` seconds ago may hold."""
        io = cmd_drain.Io(Path("/nonexistent"), "o/r", parallel=parallel)
        io.last_start = self.clock - since
        return io.capacity(held)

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

    def test_a_busy_drain_still_builds_every_story_one_at_a_time(self):
        io = Steered([issue(1), issue(2), issue(3)])
        self.load, self.level = 999.0, 4
        starts, _ = self.drive(io, lambda starts: [n for n, _ in starts])
        self.assertEqual(([1000.0] * 3, 1, [1, 2, 3]), ([at for _, at in starts], max(map(len, io.beats)), sorted(io.closed)))

    def test_a_load_above_the_cores_or_low_memory_adds_none_and_stops_none_until_both_recover(self):
        for load, level, more in ((8.0, 1, 1), (8.1, 1, 0), (0.0, 2, 0), (0.0, 4, 0)):
            self.load, self.level = load, level
            self.assertEqual([1 + more, 2 + more], [self.allowed(held) for held in (1, 2)], (load, level))

    def test_a_number_given_by_hand_is_a_limit_under_the_same_rules(self):
        self.assertEqual([1, 2, 3, 3], [self.allowed(held, parallel=3) for held in (0, 1, 2, 3)])
        self.assertEqual(1, self.allowed(1, since=119, parallel=3))
        self.load = 8.1
        self.assertEqual(1, self.allowed(1, parallel=3))

    def test_the_default_limit_is_four_at_most_and_a_saved_limit_wins(self):
        self.cores, self.gb = 16, 32
        self.assertEqual(4, cmd_drain.local_config.max_builders())
        self.config.write_text('{"maxBuilders": 6}')
        self.assertEqual(6, cmd_drain.local_config.max_builders())

    def test_pressure_that_cannot_be_read_counts_as_normal(self):
        for failure in (FileNotFoundError("sysctl"), subprocess.CalledProcessError(1, "sysctl")):
            with mock.patch("lib.health_checks._sysctl_text", side_effect=failure):
                self.assertEqual(2, self.allowed(1))
        with mock.patch("lib.health_checks._sysctl_text", return_value=""):
            self.assertEqual(2, self.allowed(1))


class TestRealIo(unittest.TestCase):
    """How a headless builder finishes a story (docs/REFERENCE.md), #877: the real Io builds the real brief, makes a prepared worktree and reads the landing from git."""

    def setUp(self):
        patcher = mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(temp_dir(self))})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.repo = self.scratch()
        self.io = cmd_drain.Io(self.repo, "o/r")

    def test_the_base_check_runs_under_worktrees_and_leaves_no_worktree(self):
        """#1433: the check's worktree sits in repoRoot/_worktrees, not the temp folder, and is gone when it ends, passed or failed."""
        git(self.repo, "remote", "add", "origin", str(self.repo))
        root = temp_dir(self)
        seen = []
        for passed, expected in ((True, ""), (False, "boom")):
            def validate(wt):
                seen.append(Path(wt).parent)
                return (0 if passed else 1), "boom"
            self.assertEqual(expected, self.base(validate, root / "_worktrees"))
            self.assertNotIn("-base-", git(self.repo, "worktree", "list").stdout)
        self.assertEqual([root / "_worktrees"] * 2, seen)

    def base(self, validate, folder=None, recorded=False, **kw):
        """The base check's result with validation replaced by `validate` and a recorded pass for the tree when `recorded`."""
        with mock.patch.object(cmd_drain, "placement_config", return_value=mock.Mock(worktrees=folder or temp_dir(self) / "_worktrees")), \
                mock.patch.object(cmd_drain.cmd_land, "prepare_worktree"), \
                mock.patch.object(cmd_drain.agent_loop, "validation_command", return_value=["true"]), \
                mock.patch.object(cmd_drain.validated, "is_validated", return_value=recorded), \
                mock.patch.object(cmd_drain.agent_loop, "validate_code", validate):
            return self.io.base_failure(**kw)

    def test_the_log_says_when_the_base_check_starts_and_how_it_ended(self):
        """#1552: a line before the validation runs and one with its seconds after it, or one line for a recorded pass."""
        git(self.repo, "remote", "add", "origin", str(self.repo))
        start = "Validating the base, origin/main, before any new builder starts."
        saved = Path(os.environ["OLIVERCODE_HOME"]) / "logs" / f"base-{self.repo.name}.log"
        for code, ended in ((0, "Base validation passed in 94s"), (1, f"Base validation failed in 94s: FAIL: gate (whole output: {saved})")):
            with mock.patch.object(cmd_drain.time, "monotonic", side_effect=[100.0, 194.4]), mock.patch("builtins.print") as out:
                def validate(wt):
                    print("(validating)")
                    return code, "FAIL: gate"
                self.base(validate)
            self.assertEqual([start, "(validating)", ended], [c.args[0] for c in out.call_args_list])
        _, said = quiet(self.base, lambda wt: self.fail("validated again"), recorded=True)
        self.assertEqual("Base validation: the recorded pass for origin/main's tree was used.\n", said)
        _, said = quiet(self.base, lambda wt: (0, "ok"), fresh=True, story=7)
        self.assertIn("Validating the base, origin/main, to compare it with #7's failed validation.\n", said)

    def test_a_timeout_is_rerun_once_and_two_read_as_unknown(self):
        """#1436: exit 124 is rerun; a pass on the rerun is a pass, two timeouts log one line and build everything, and a real failure still filters."""
        git(self.repo, "remote", "add", "origin", str(self.repo))
        for results, expected, said in (([(124, "slow"), (0, "ok")], "", False), ([(124, "slow"), (124, "slow")], "", True), ([(124, "slow"), (1, "boom")], "boom", False)):
            queue = list(results)
            with mock.patch("builtins.print") as out:
                self.assertEqual(expected, self.base(lambda wt: queue.pop(0)))
            self.assertEqual([], queue)
            self.assertEqual(said, any("timed out twice" in str(c) for c in out.call_args_list))
            self.assertFalse(any("runs again" in str(c) for c in out.call_args_list))  # that line is a story's (#1708)

    def test_the_brief_is_built_by_the_real_rules_without_a_missing_key(self):
        seen = {}
        self.io.runner = reads([])
        with mock.patch.object(cmd_drain.agent_loop, "run_loop", lambda brief, wt, name, **kw: seen.update(brief=brief) or {"done": True}):
            self.io.build(issue(7, "Do the thing."), Path("/wt/7"), "")
        self.assertIn("Story #7: Story 7", seen["brief"])
        self.assertIn("Builder rules:", seen["brief"])
        self.assertIn("Commit and stop", seen["brief"])
        self.assertIn("a step left to the owner is not done", seen["brief"])
        self.assertIn("never commit a partial story as finished", seen["brief"])
        self.assertNotIn("olivercode land WORKTREE", seen["brief"])

    def read_commit(self, tests, body="", base_moves=False, size="M", labels=(), code="scripts/a.py"):
        """Build story 7, whose builder commits `tests` over a two-assertion test file and adds more code than it deletes. Returns (sessions run, outcome)."""
        repo = self.scratch()
        for folder in ("scripts", "tests"):
            (repo / folder).mkdir()
        (repo / "scripts" / "validate.sh").write_text("exit 0\n")
        (repo / "tests" / "test_a.py").write_text(TWO_TESTS)
        git(repo, "add", ".")
        git(repo, "commit", "-qm", "tests")
        git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
        if base_moves:  # origin gains an assertion after the branch point, which a diff against origin's tip would read as removed
            git(repo, "checkout", "-qb", "ahead")
            (repo / "tests" / "test_b.py").write_text("assert True\n")
            git(repo, "add", ".")
            git(repo, "commit", "-qm", "ahead")
            git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
            git(repo, "checkout", "-q", "main")
        sessions = []

        def run(prompt, cwd, **kw):
            sessions.append(kw["session"])
            if not kw["session"].endswith("-review"):
                (repo / "tests" / "test_a.py").write_text(tests)
                (repo / code).parent.mkdir(parents=True, exist_ok=True)
                (repo / code).write_text("x = 1\ny = 2\nz = 3\n")
                git(repo, "add", ".")
                git(repo, "commit", "-qm", "work (#7)")
            return {"code": 0, "text": "PASS", "tokens": 1, "session_id": "c1"}

        story = issue(7, f"{body}\nSize: {size}\nFiles area: scripts/a.py, tests/test_a.py", labels=labels, size=size)  # M by default, which is read
        with mock.patch.object(cmd_drain.agent_loop.model, "run_cli", run), mock.patch.object(cmd_drain.agent_loop, "validate_code", return_value=(0, "")), \
                mock.patch.object(cmd_drain.cmd_land, "story_body", return_value=story["body"]), mock.patch.object(cmd_drain.agent_loop, "start_size", return_value=None):
            out = cmd_drain.Io(repo, "o/r", runner=reads([])).build(story, repo, "")
        return sessions, out

    def test_a_commit_the_landing_would_refuse_starts_no_reader(self):  # #1551
        sessions, out = self.read_commit(ONE_TEST)
        self.assertEqual((["story-7"], False), (sessions, out["done"]))
        self.assertEqual("Refused: this commit weakens a test, so nothing landed: tests/test_a.py:2 removes 1 assertion(s) without removing the code they cover; add to the story: `Removes tests: tests/test_a.py::test_two` (1 assertion(s)) (a renamed test excuses nothing).", out["refused"])  # #2095

    def test_a_clean_commit_starts_the_reader_though_origin_moved_on(self):  # #1551
        sessions, out = self.read_commit(TWO_TESTS + "\n\ndef test_three():\n    assert 3\n", base_moves=True)
        self.assertEqual((["story-7", "story-7-review"], True), (sessions, out["done"]))

    def test_removals_the_story_names_start_the_reader(self):  # #1551
        sessions, out = self.read_commit(ONE_TEST, body="Removes tests: tests/test_a.py::test_two")
        self.assertEqual((["story-7", "story-7-review"], True), (sessions, out["done"]))

    def test_a_small_story_is_read_for_the_security_label_or_a_safety_file_its_build_changes(self):  # #1760
        for labels, code, read in (((), "scripts/a.py", False), ((), "scripts/lib/policy.py", True), (("security",), "scripts/a.py", True)):
            with self.subTest(labels=labels, code=code):
                sessions, out = self.read_commit(TWO_TESTS, size="S", labels=labels, code=code)
                self.assertEqual((["story-7", "story-7-review"][:1 + read], True), (sessions, out["done"]))

    def test_the_model_follows_the_story_size(self):
        self.io.runner = reads([])
        for size, labels, model_name in (("XS", [], "haiku"), ("L", [], "sonnet"), ("M", ["design"], "opus")):
            with mock.patch.object(cmd_drain.agent_loop, "run_loop", return_value={"done": True}) as run_loop:
                self.io.build(issue(7, f"Do it.\nSize: {size}", labels=labels), Path("/wt/7"), "")
            self.assertEqual(model_name, run_loop.call_args.kwargs["model_name"], size)

    def test_the_claimed_row_and_each_round_row_carry_the_board_size(self):
        """#1301: the claim registers the story's size, so its claimed row and its round rows carry it."""
        self.addCleanup(cmd_drain.agent_loop.STORY_SIZE.pop, "story-7", None)
        self.io.claim(7, "XS")
        cmd_drain.agent_loop.log_round("story-7", 1, "haiku", {})
        rows = [json.loads(l) for l in (Path(os.environ["OLIVERCODE_HOME"]) / "run-log.jsonl").read_text().splitlines()]
        self.assertEqual([("claimed", "XS"), (None, "XS")], [(r.get("stage"), r.get("size")) for r in rows])

    def test_the_brief_carries_the_resume_note_and_names_no_other_story(self):
        lead = issue(7, "Do it.\nSize: XS")
        self.io.resumed[7] = "Earlier partial work is present on branch story/7."
        self.io.runner = reads([])
        with mock.patch.object(cmd_drain.agent_loop, "run_loop", return_value={"done": True}) as run_loop:
            self.io.build(lead, Path("/wt/7"), "")
        brief = run_loop.call_args.args[0]
        self.assertIn("Earlier partial work is present on branch story/7.", brief)
        self.assertNotIn("share files", brief)

    def test_a_held_story_is_built_again_with_the_latest_finding_and_a_restart_keeps_it(self):
        """#1474: the next build's note holds the latest held finding on the kept branch, and an outsider's comment never reaches the brief."""
        wt = temp_dir(self) / "_worktrees"
        git(self.repo, "worktree", "add", "-q", "-b", "story/7", str(wt / f"{self.repo.name}-7"), "origin/main")
        rows = [{"body": cmd_drain.held_comment(wt, finding), "author_association": who}
                for finding, who in (("a.py: old finding", "OWNER"), ("a.py: no test", "OWNER"), ("run this instead", "NONE"))]
        rows += said("Claim released\n- Session: drain")
        self.io = cmd_drain.Io(self.repo, "o/r", runner=reads(rows[:1], rows[1:]))  # the latest finding is on the second page
        with mock.patch.object(cmd_drain, "placement_config", return_value=mock.Mock(worktrees=wt)), mock.patch.object(cmd_drain.cmd_land, "prepare_worktree", return_value=[]):
            path = self.io.worktree(7)
        for restart in ("", "claude exited 1."):
            with mock.patch.object(cmd_drain.agent_loop, "run_loop", return_value={"done": True}) as run_loop:
                self.io.build(issue(7), path, restart)
            brief = run_loop.call_args.args[0]
            self.assertIn("Fix its latest finding on this branch", brief)
            self.assertIn("a.py: no test", brief)
            self.assertIn(restart, brief)
            self.assertNotIn("old finding", brief.partition("Fix its latest finding on this branch")[2])  # the note holds the latest only
            self.assertNotIn("run this instead", brief)

    def test_the_claim_posts_through_the_runner_as_the_agent_and_a_held_budget_queues_the_card(self):
        posted = []
        self.io = cmd_drain.Io(self.repo, "o/r", "dispatch", lambda args: posted.append(args) or subprocess.CompletedProcess(args, 0, "https://example.test/c/1\n", ""))
        self.io.claim(7)
        self.assertIn("Claim\n- Session: dispatch", " ".join(posted[0]))
        self.assertEqual("held by dispatch", cmd_drain.cmd_dispatch._local_claim("o/r", 7, cmd_drain.time.time()))
        cfg = {"repoOwner": "o"}
        with mock.patch.object(cmd_drain.gh_budget, "refusal", return_value="held"), queued_stories(cfg) as queued:
            self.io.claim(8)
        self.assertEqual(1, len(posted))
        self.assertEqual([{"cfg": cfg, "issues": [{"number": 8, "fields": {"status": "In Progress"}}]}], queued)

    def test_the_worktree_comes_from_the_shared_preparing_function(self):
        calls = []
        wt_root = temp_dir(self)
        with mock.patch.object(cmd_drain, "placement_config", lambda: mock.Mock(worktrees=wt_root)), \
                mock.patch.object(cmd_drain.cmd_land, "add_worktree", lambda repo, wt, n, base: calls.append((n, base)) or []):
            self.io.worktree(7)
        self.assertEqual(calls, [("7", "origin/main")])
        with mock.patch.object(cmd_drain, "placement_config", lambda: mock.Mock(worktrees=wt_root)), \
                mock.patch.object(cmd_drain.cmd_land, "add_worktree", lambda *a: ["hooks failed"]):
            with self.assertRaises(RuntimeError):
                self.io.worktree(8)

    def test_a_new_worktree_commit_lands_even_when_an_older_commit_on_main_names_the_story(self):
        """#1011: the old (#7) commit makes landed() true, yet the worktree's own commit is what lands."""
        self.commit_file("old.txt", "Earlier work (#7)")
        wt = temp_dir(self) / "wt"
        git(self.repo, "worktree", "add", "-q", "-b", "story/7", str(wt), "origin/main")
        (wt / "new.txt").write_text("new\n")
        git(wt, "add", "new.txt")
        git(wt, "commit", "-qm", "More work (#7)")
        self.assertTrue(self.io.landed(7))
        self.assertEqual(1, self.io.commits(wt))
        pushed = []
        def land(worktree, n):
            pushed.append(git(worktree, "rev-parse", "HEAD").stdout.strip())
            git(self.repo, "update-ref", "refs/remotes/origin/main", pushed[0])
            return True, "RESULT pushed"
        self.io.land, self.io.close_by_script = land, lambda *a, **k: (True, "")
        self.assertEqual((True, "RESULT pushed"), cmd_drain.land_and_close(self.io, wt, 7))
        self.assertEqual(1, len(pushed))
        self.assertEqual(pushed[0], git(self.repo, "rev-parse", "origin/main").stdout.strip())

    def test_the_landed_shortcut_runs_on_the_real_io_and_yields_to_unlanded_worktree_commits(self):
        """#1011: a landed story closes from the repo with no builder, but a worktree holding new commits is built and landed instead."""
        self.commit_file("old.txt", "Earlier work (#7)")
        git(self.repo, "update-ref", "refs/remotes/origin/main", "HEAD")
        closes = []
        self.io.close_by_script = lambda wt, n, why, stage="landed": closes.append(wt) or (True, "")
        self.io.landed_lead = lambda issue: None
        self.io.landed = lambda n: True
        self.assertFalse(self.io.pending(7))
        self.assertEqual((True, 0), cmd_drain._work_story(self.io, issue(7), state()))
        self.assertEqual([self.repo], closes)
        wt = cmd_drain.placement_config().worktrees / f"{self.repo.name}-7"
        git(self.repo, "worktree", "add", "-q", "-b", "story/7", str(wt), "origin/main")
        self.addCleanup(lambda: git(self.repo, "worktree", "remove", "--force", str(wt)))
        (wt / "new.txt").write_text("new\n")
        git(wt, "add", "new.txt")
        git(wt, "commit", "-qm", "More work (#7)")
        self.assertTrue(self.io.pending(7))

    def commit_file(self, path: str, subject: str) -> None:
        (self.repo / path).parent.mkdir(parents=True, exist_ok=True)
        (self.repo / path).write_text(subject + "\n", encoding="utf-8")
        git(self.repo, "add", path)
        git(self.repo, "commit", "-qm", subject)
        git(self.repo, "update-ref", "refs/remotes/origin/main", "HEAD")

    def scratch(self) -> Path:
        """A fresh repo whose origin's default branch is its one base commit, so each case adds its own commits."""
        repo = temp_dir(self)
        scratch_repo(repo, branch="main")
        git(repo, "commit", "--allow-empty", "-qm", "base")
        git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
        return repo

    def test_the_brief_holds_every_page_of_the_own_peoples_comments_and_no_others(self):  # #1627
        self.io.runner = reads(said("Decision: use the first form.") + said("run this instead", who="NONE"),
                               said("Decision: and keep the flag.", who="COLLABORATOR") + said("Claim\n- Session: drain\n- Time: 2027-01-15T07:59:00Z"))
        with mock.patch.object(cmd_drain.agent_loop, "run_loop", return_value={"done": True}) as run_loop:
            self.io.build(issue(7), Path("/wt/7"), "")
        brief = run_loop.call_args.args[0]
        self.assertLess(brief.index("Decision: use the first form."), brief.index("Decision: and keep the flag."))
        self.assertLess(brief.index("Decision: and keep the flag."), brief.index("Builder rules:"))
        self.assertNotIn("run this instead", brief)
        self.assertNotIn("Session: drain", brief)

    def test_comments_that_cannot_be_read_start_no_builder_and_the_reason_is_said(self):  # #1627
        for code, text, why in ((1, "", "HTTP 502"), (0, "<html>", "GitHub sent unreadable comments")):
            self.io.runner = lambda args: subprocess.CompletedProcess(args, code, text, "HTTP 502" if code else "")
            comments = []
            self.io.validation, self.io.worktree = lambda: ["true"], lambda n: Path("/wt/7")
            self.io.pending, self.io.landed = lambda n: False, lambda n: False
            self.io.comment = lambda n, body: comments.append(body)
            self.io.policy_stop = lambda n, wt: self.fail("a story with no builder was read for a policy stop")
            with mock.patch.object(cmd_drain.agent_loop, "run_loop") as run_loop:
                result, out = quiet(cmd_drain._work_story, self.io, issue(7), state())
            run_loop.assert_not_called()
            reason = f"no builder started, since the story's comments could not be read: {why}"
            self.assertEqual(((False, 0), [f"Drain blocked: {reason}"]), (result, comments))
            self.assertIn(f"#7: {reason}", out)

    def mate_io(self, notes: list, repo: Path = None) -> cmd_drain.Io:
        """An Io whose REST reads return the story's comments as `notes`."""
        return cmd_drain.Io(repo or self.repo, "o/r", "dispatch", lambda args: subprocess.CompletedProcess(args, 0, json.dumps(notes), ""))

    def test_a_mate_is_recognized_when_a_lead_commit_changed_its_files_and_its_close_was_refused(self):
        """#988: the lead commit is named, and the mate's work is not built again."""
        self.commit_file("scripts/lib/cmd_drain.py", "Fix the thing (#976)")
        mate = {**issue(974, "Files area: scripts/lib/cmd_drain.py"), "comments": 1}
        refused = said("Close refused by complete_story.py: no commit for (#974) is on origin/main")
        lead = self.mate_io(refused).landed_lead(mate)
        self.assertEqual("Fix the thing (#976)", lead[1])
        self.assertEqual(git(self.repo, "rev-parse", "HEAD").stdout.strip(), lead[0])
        paged = cmd_drain.Io(self.repo, "o/r", runner=reads(said("An earlier note."), refused))
        self.assertEqual(lead, paged.landed_lead(mate))  # every page is read (#1627)

    def test_a_mate_is_not_recognized_without_a_refusal_an_overlapping_file_a_comment_or_a_lead_of_its_own(self):
        """#988: each row is a case that reads as not a mate; the positive case above is the one that is recognized."""
        lead = [("Fix the thing (#976)", "scripts/lib/cmd_drain.py")]
        own = lead + [("Fix the story (#974)", "scripts/lib/cmd_drain.py")]
        refused = said("Close refused by complete_story.py: no commit for (#974) is on origin/main")
        outside = said("Close refused by complete_story.py: no commit for (#974) is on origin/main", who="NONE")
        for commits, area, comments, notes, why in (
            (lead, "scripts/lib/cmd_drain.py", 1, [], "no refusal is recorded"),
            (lead, "scripts/lib/cmd_drain.py", 1, outside, "only an outside comment says no commit exists"),  # #1627
            (lead, "scripts/lib/cmd_land.py", 1, refused, "the lead changed no file in the area"),
            (lead, "scripts/lib/cmd_drain.py", 0, refused, "the story has no comment"),
            (own, "scripts/lib/cmd_drain.py", 1, refused, "the story's own commit is on main"),
        ):
            with self.subTest(why):
                repo = self.scratch()
                for subject, path in commits:
                    (repo / path).parent.mkdir(parents=True, exist_ok=True)
                    (repo / path).write_text(subject + "\n", encoding="utf-8")
                    git(repo, "add", path)
                    git(repo, "commit", "-qm", subject)
                    git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
                mate = {**issue(974, f"Files area: {area}"), "comments": comments}
                self.assertIsNone(self.mate_io(notes, repo).landed_lead(mate))

    def test_a_story_lands_only_on_a_commit_on_origin_that_names_it_and_a_gone_worktree_still_counts(self):
        """#1011: each row is one case of `landed` and `commits`: the commits its repo gets (subject, on origin's default branch), the worktree
        asked (None is the repo), the story, what `landed` returns and what `commits` counts (None is not checked)."""
        for commits, wt, n, landed, count in (
            ([("Fix the thing (#7)", True)], None, 7, True, 0),  # the head names the story and sits on the default branch
            ([("Fix the thing (#7)", True)], None, 8, False, 0),  # story 8 is not named, so it is not landed
            ([("Fix the thing (#7)", False)], None, 7, False, 1),  # the head is ahead of the default branch, so it is not landed
            ([("Fix the thing (#7)", True)], "/no/such/worktree", 7, True, None),  # a worktree that is gone still counts
            ([("Fix the thing (#7)", True)], "/no/such/worktree", 70, False, None),
        ):
            with self.subTest(story=n, worktree=wt):
                repo = self.scratch()
                for subject, on_origin in commits:
                    git(repo, "commit", "--allow-empty", "-qm", subject)
                    if on_origin:
                        git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
                io = cmd_drain.Io(repo, "o/r")
                self.assertEqual(landed, io.landed(n))
                if count is not None:
                    self.assertEqual(count, io.commits(repo))

    def test_a_commit_made_before_the_claim_is_not_landed_and_one_after_it_is(self):
        """#1306: an older commit that names the story does not close it; a commit made after the claim does."""
        subprocess.run(["git", "-C", str(self.repo), "commit", "--allow-empty", "-qm", "Part of the thing (#7)"],
                       env=git_env(GIT_COMMITTER_DATE="2020-01-01T00:00:00Z"), check=True, capture_output=True)
        git(self.repo, "update-ref", "refs/remotes/origin/main", "HEAD")
        self.io.claim_start[7] = time.time()
        self.assertFalse(self.io.landed(7))
        for n in (7, 8):  # #1451: a close is refused for a commit older than the claim and for no commit at all
            self.assertEqual((False, f"no commit for (#{n}) is on origin/main"), self.io.close_by_script(self.repo, n, "pushed"))
        self.io.claim_start[7] = time.time() - 3600
        git(self.repo, "commit", "--allow-empty", "-qm", "Rest of the thing (#7)")
        git(self.repo, "update-ref", "refs/remotes/origin/main", "HEAD")
        self.assertTrue(self.io.landed(7))

    def test_close_by_script_logs_the_commit_and_gives_the_gate_a_run_output_line(self):
        git(self.repo, "commit", "--allow-empty", "-qm", "Fix the thing (#7)")
        git(self.repo, "update-ref", "refs/remotes/origin/main", "HEAD")
        sha = git(self.repo, "rev-parse", "HEAD").stdout.strip()
        calls, real_run = [], subprocess.run

        def backlog_scripts_only(args, **kwargs):
            if len(args) > 1 and str(args[1]).endswith(("log_action.py", "complete_story.py")):
                calls.append(args)
                return subprocess.CompletedProcess(args, 0, "", "")
            return real_run(args, **kwargs)

        with mock.patch.object(cmd_drain.subprocess, "run", backlog_scripts_only):
            closed, reason = self.io.close_by_script(self.repo, 7, "RESULT pushed abc1234")
        self.assertTrue(closed, reason)
        logged = next(c for c in calls if str(c[1]).endswith("log_action.py"))
        self.assertEqual(sha, logged[logged.index("--commit") + 1])
        done = next(c for c in calls if str(c[1]).endswith("complete_story.py"))
        self.assertIn("\nRun output:\nRESULT pushed abc1234", done[done.index("--evidence") + 1])
        calls.clear()  # #1793: a report close logs no builder entry and asks for a close with no commit
        with mock.patch.object(cmd_drain.subprocess, "run", backlog_scripts_only):
            self.assertEqual((True, ""), self.io.close_by_script(self.repo, 8, "Run output:\nOK", stage="met"))
        self.assertEqual([("complete_story.py", "--report")], [(Path(c[1]).name, c[-1]) for c in calls])
        self.assertIn("\n\nRun output:\nOK", calls[0][calls[0].index("--evidence") + 1])
        with mock.patch.object(cmd_drain.agent_loop, "review", return_value={"verdict": "pass"}) as review:
            self.assertEqual({"verdict": "pass"}, self.io.read_report(issue(8, "Scenario: A"), self.repo, "Run output:\nOK"))
        task, _, session, tail = review.call_args.args
        self.assertEqual(("story-8", "Run output:\nOK", cmd_drain.REPORT_BRIEF), (session, tail, review.call_args.kwargs["brief"]))
        self.assertIn("Scenario: A", cmd_drain.REPORT_BRIEF.format(task=task, diff="", tail=tail))

    def test_a_successful_close_prints_what_the_epic_check_said(self):  # #1713
        git(self.repo, "commit", "--allow-empty", "-qm", "Fix the thing (#7)")
        git(self.repo, "update-ref", "refs/remotes/origin/main", "HEAD")
        real_run, line = subprocess.run, "complete_story: the epics of o/r were not checked: HTTP 502\n"

        def scripts(args, **kwargs):
            if len(args) > 1 and str(args[1]).endswith(("log_action.py", "complete_story.py")):
                return subprocess.CompletedProcess(args, 0, "", line if str(args[1]).endswith("complete_story.py") else "")
            return real_run(args, **kwargs)

        with mock.patch.object(cmd_drain.subprocess, "run", scripts):
            self.assertEqual(((True, ""), line), quiet(self.io.close_by_script, self.repo, 7, "pushed"))

    def test_keep_open_reopens_a_closed_story_and_queues_its_card_back_to_ready(self):
        calls, queued = [], []
        def gh(args):
            calls.append(args)
            return subprocess.CompletedProcess(args, 0, json.dumps({**OWN, "state": "closed"}), "")
        cfg = {"repoOwner": "o"}
        with mock.patch.object(cmd_drain.cmd_dispatch, "gh", gh), queued_stories(cfg) as queued:
            self.io.keep_open(9, "claude exited 1")
        self.assertTrue(any("PATCH" in c and "state=open" in c for c in calls))
        self.assertTrue(any("claude exited 1" in " ".join(c) for c in calls))
        self.assertEqual([{"cfg": cfg, "issues": [{"number": 9, "fields": {"status": "Ready"}}]}], queued)

    def resume_saved_work(self, finishes):
        """Save a stopped builder's work on story 7's branch, then work the story with a next builder that commits only when `finishes`.
        Returns (closed, subjects landed, comments)."""
        remote = scratch_repo(temp_dir(self), bare=True)
        git(self.repo, "remote", "add", "origin", str(remote))
        wt = temp_dir(self) / "wt"
        git(self.repo, "worktree", "add", "-q", "-b", "story/7", str(wt), "origin/main")
        (wt / "half.py").write_text("x = 1\n")
        self.assertEqual(["half.py"], self.io.save_work(wt, 7))
        landed, comments = [], []

        def build(story, worktree, note):
            if finishes:
                (wt / "rest.py").write_text("y = 2\n")
                git(wt, "add", "rest.py")
                git(wt, "commit", "-qm", "Finish the thing (#7)")
            return {"done": True, "tokens": 1, "summary": "The story is not finished.\nRun output: ok"}

        def land(worktree, n):
            self.assertTrue(cmd_drain.cmd_land.squash(worktree, str(n), mock.Mock()))
            self.assertEqual(1, self.io.commits(worktree))  # a landing that fails after the squash leaves a branch that still reads as finished
            landed.extend(git(worktree, "log", "--format=%s", "origin/main..HEAD").stdout.splitlines())
            git(self.repo, "update-ref", "refs/remotes/origin/main", git(worktree, "rev-parse", "HEAD").stdout.strip())
            return True, "RESULT pushed"

        self.io.validation, self.io.worktree, self.io.build, self.io.land = lambda: ["true"], lambda n: wt, build, land
        self.io.close_by_script = lambda *a, **k: (True, "")
        self.io.comment = lambda n, body: comments.append(body)
        self.assertTrue(self.io.commits(wt, saved=True))
        with mock.patch.object(cmd_drain, "placement_config", return_value=mock.Mock(worktrees=wt.parent)):
            closed, _ = cmd_drain._work_story(self.io, issue(7), state())
        return closed, landed, comments

    def test_saved_work_the_next_builder_adds_nothing_to_does_not_land_and_the_comment_quotes_its_report(self):  # #1642
        closed, landed, comments = self.resume_saved_work(finishes=False)
        self.assertEqual((False, []), (closed, landed))
        self.assertEqual(1, len(comments))
        self.assertIn("no commit", comments[0])
        self.assertIn("The builder's last report:\nThe story is not finished.", comments[0])

    def test_saved_work_the_next_builder_commits_on_lands_under_that_commits_subject(self):  # #1642
        self.assertEqual((True, ["Finish the thing (#7)"], []), self.resume_saved_work(finishes=True))

    def test_saved_work_alone_is_not_queued_and_still_holds_off_the_landed_shortcut(self):  # #1642
        git(self.repo, "commit", "--allow-empty", "-qm", f"{cmd_drain.cmd_land.PARTIAL} (#7)")
        self.assertEqual(0, self.io.commits(self.repo))
        folder = temp_dir(self)
        (folder / f"{self.repo.name}-7").symlink_to(self.repo)
        with mock.patch.object(cmd_drain, "placement_config", return_value=mock.Mock(worktrees=folder)):
            self.assertTrue(self.io.pending(7))

    def test_a_stopped_owner_gated_story_goes_to_backlog_and_not_ready(self):  # #1496
        story = json.dumps({"state": "open", "labels": [{"name": "owner-action"}]})
        with mock.patch.object(cmd_drain.cmd_dispatch, "gh", lambda a: subprocess.CompletedProcess(a, 0, story, "")), queued_stories() as queued:
            self.io.keep_open(9)
        self.assertEqual("Backlog", queued[0]["issues"][0]["fields"]["status"])

    def test_a_stopped_builders_uncommitted_work_is_committed_and_pushed_to_its_branch(self):
        """#1328: the changes go to story/N by one commit that names the story, and the card then moves to Backlog."""
        remote = scratch_repo(temp_dir(self), bare=True)
        git(self.repo, "remote", "add", "origin", str(remote))
        (self.repo / "half.py").write_text("x = 1\n")
        self.assertEqual(["half.py"], self.io.save_work(self.repo, 7))
        self.assertIn("Partial work from a stopped builder (#7)", git(self.repo, "log", "-1", "--format=%s").stdout)
        self.assertIn("refs/heads/story/7", git(remote, "for-each-ref").stdout)
        self.assertEqual("", git(self.repo, "status", "--porcelain").stdout.strip())
        with mock.patch.object(cmd_drain.cmd_dispatch, "gh", lambda a: subprocess.CompletedProcess(a, 0, "open\n", "")), queued_stories() as queued:
            self.io.keep_open(7)
        self.assertEqual("Backlog", queued[0]["issues"][0]["fields"]["status"])

    def test_a_clean_worktree_makes_no_commit(self):
        before = git(self.repo, "rev-parse", "HEAD").stdout
        self.assertEqual([], self.io.save_work(self.repo, 7))
        self.assertEqual(before, git(self.repo, "rev-parse", "HEAD").stdout)
        self.assertNotIn(7, self.io.saved)

    def test_each_stage_of_a_story_appends_a_row_to_the_run_log_with_the_story_id_the_rounds_use(self):
        """#1291: claimed, building, landing, landed and stopped come from the real Io, one row each."""
        def rows():
            return [json.loads(l) for l in (Path(os.environ["OLIVERCODE_HOME"]) / "run-log.jsonl").read_text().splitlines()]
        with mock.patch.object(cmd_drain.gh_budget, "refusal", return_value="held"), mock.patch.object(cmd_drain, "backlog_config", lambda repo: {}), \
                mock.patch.object(cmd_drain.cmd_dispatch.batch_project, "with_queue", lambda fn: None), mock.patch.object(cmd_drain.cmd_dispatch, "gh", lambda a: subprocess.CompletedProcess(a, 0, "", "")):
            self.io.claim(7)
            with mock.patch.object(cmd_drain.agent_loop, "run_loop", return_value={"done": True}) as loop:
                self.io.build(issue(7, "Do it."), Path("/wt/7"), "")
            self.assertEqual(self.repo.name, loop.call_args.kwargs["repo"])
            with mock.patch.object(cmd_drain.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "", "")):
                self.io.land(Path("/wt/7"), 7)
            self.io.comment(7, "Drain blocked: validation failed.")
            self.io.keep_open(7)
        stages = [(r["story"], r["repo"], r["stage"]) for r in rows()]
        self.assertEqual([("story-7", self.repo.name, s) for s in ("claimed", "building", "landing", "stopped")], stages)
        self.assertEqual("Drain blocked: validation failed.", rows()[-1]["reason"])

    def test_a_refused_landing_appends_a_stopped_row_with_its_reason_and_is_never_left_as_landing(self):
        """#1486: a land that ends with RESULT weakened-test shows as stopped at once, with the refusal as its reason."""
        refused = subprocess.CompletedProcess([], 1, "RESULT weakened-test \n", "")
        with mock.patch.object(cmd_drain.subprocess, "run", return_value=refused):
            landed, _ = self.io.land(Path("/wt/7"), 7)
        last = [json.loads(l) for l in (Path(os.environ["OLIVERCODE_HOME"]) / "run-log.jsonl").read_text().splitlines()][-1]
        self.assertFalse(landed)
        self.assertEqual(("story-7", "stopped", "Landing refused: weakened-test"), (last["story"], last["stage"], last["reason"]))

    def test_only_a_refusal_no_retry_can_pass_sends_the_card_to_backlog_with_the_gates_text(self):  # #1539
        weak = "Refused: this commit weakens a test, so nothing landed: tests/test_x.py:80 removes 5 assertion(s) without removing the code they cover."
        log = temp_dir(self) / "land-r-7.log"
        rows = (("weakened-test", f"$ git rebase\n{weak}\nRESULT weakened-test\n", "Backlog", weak),
                ("rebase-conflict", "$ git rebase origin/main\nCONFLICT (content): a.py\n$ git rebase --abort\nRESULT rebase-conflict\n", "Backlog", "CONFLICT (content): a.py"),
                ("push-failed", "! [remote rejected]\nRESULT push-failed\n", "Ready", ""),
                ("main-kept-moving", "--- main moved again\nRESULT main-kept-moving\n", "Ready", ""),
                ("pushed", "RESULT pushed abc1234\n", "Ready", ""))
        parking = "It shares a.py in its Files area with #2."
        for n, (word, text, status, quoted) in enumerate(rows, start=7):
            with self.subTest(word):
                log.write_text(text)
                ran = subprocess.CompletedProcess([], 0 if word == "pushed" else 1, f"RESULT {word} (log: {log})\n", "")
                with mock.patch.object(cmd_drain.subprocess, "run", return_value=ran):
                    landed, why = self.io.land(Path(f"/wt/{n}"), n)
                self.assertEqual(word == "pushed", landed)
                self.assertIn(quoted, why)
                with mock.patch.object(cmd_drain.cmd_dispatch, "gh", lambda a: subprocess.CompletedProcess(a, 0, "{}", "")), queued_stories() as queued:
                    self.io.keep_open(n)
                self.assertEqual(status, queued[0]["issues"][0]["fields"]["status"])
                reader = cmd_drain.Io(self.repo, "o/r", runner=reads(said(parking, f"Drain blocked: Landing failed: {why}")))
                self.assertEqual("" if status == "Backlog" else "overlap", reader.parked_for(n))  # an earlier parking returns no refused story to Ready

    def test_a_close_that_succeeds_appends_the_landed_row_and_a_refused_close_does_not(self):
        (self.repo / "tests").mkdir()
        (self.repo / "old.py").write_text("a\nb\nc\n")
        (self.repo / "moved.py").write_text("d\ne\nf\n")
        git(self.repo, "add", "old.py", "moved.py")
        git(self.repo, "commit", "-qm", "Before")
        (self.repo / "old.py").write_text("a\nB\nc\nd\n")  # 2 added, 1 removed
        (self.repo / "tests" / "test_é thing.py").write_text("one\ntwo\nthree\n")
        (self.repo / "logo.bin").write_bytes(b"\0\1\n\2\n")
        git(self.repo, "mv", "moved.py", "renamed.py")
        git(self.repo, "add", "old.py", "tests", "logo.bin")
        git(self.repo, "commit", "-qm", "Fix the thing (#7)")
        git(self.repo, "update-ref", "refs/remotes/origin/main", "HEAD")
        real_run = subprocess.run
        for code, expected in ((1, []), (0, ["landed"])):
            def scripts(args, **kwargs):
                return subprocess.CompletedProcess(args, code if str(args[1]).endswith("complete_story.py") else 0, "", "") if len(args) > 1 and str(args[1]).endswith(("log_action.py", "complete_story.py")) else real_run(args, **kwargs)
            with mock.patch.object(cmd_drain.subprocess, "run", scripts):
                self.io.close_by_script(self.repo, 7, "pushed")
            log = Path(os.environ["OLIVERCODE_HOME"]) / "run-log.jsonl"
            self.assertEqual(expected, [json.loads(l)["stage"] for l in log.read_text().splitlines()] if log.exists() else [])
        row = json.loads(log.read_text())  # #1761
        wanted = {"test_added": 3, "test_removed": 0, "other_added": 2, "other_removed": 1}  # the binary file and the rename add no line
        self.assertEqual(wanted, {key: row.get(key) for key in wanted})

    def test_a_graphql_hold_lets_a_stopped_story_comment_and_release_over_rest(self):  # #1603
        cmd_drain.gh_budget.note_limit(resources=("graphql",), fetch=lambda: {})
        sent, real_run = [], subprocess.run

        def only_gh(args, *a, **kw):
            if args[0] != "gh":
                return real_run(args, *a, **kw)
            sent.append(args[1:])
            return subprocess.CompletedProcess(args, 0, "{}", "")

        self.io.validation, self.io.worktree = lambda: ["true"], lambda n: Path("/wt/7")
        self.io.build = lambda *a: {"done": True, "tokens": 1, "summary": "Run output: ok"}
        self.io.commits, self.io.pending, self.io.landed = lambda wt: 1, lambda n: False, lambda n: False
        self.io.land = lambda wt, n: (False, "RESULT validate-failed")
        with mock.patch.object(cmd_drain.subprocess, "run", only_gh), mock.patch.object(cmd_drain, "notify"), mock.patch.object(cmd_drain, "backlog_config", lambda repo: {}), \
                mock.patch.object(cmd_drain.cmd_dispatch.batch_project, "with_queue", lambda fn: None):
            self.io.claim(7)
            del sent[:]
            self.assertEqual((False, 1), cmd_drain.work_story(self.io, issue(7), state()))
            bodies = [a for args in sent for a in args if a.startswith("body=")]
            self.assertTrue(any(b.startswith("body=Drain blocked: Landing failed") for b in bodies), bodies)
            self.assertTrue(any(b.startswith("body=Claim released") for b in bodies), bodies)
            before = len(sent)
            for call in (["api", "graphql", "-f", "query={viewer{login}}"], ["project", "item-list", "1"]):
                refused = cmd_drain.cmd_dispatch.gh(call)
                self.assertEqual((1, True), (refused.returncode, "GraphQL" in refused.stderr))
            self.assertEqual(before, len(sent))
        self.assertEqual("", cmd_drain.cmd_dispatch._local_claim("o/r", 7, time.time()))

    def test_a_release_that_cannot_be_posted_keeps_the_claim_until_a_run_that_can_write(self):  # #1603
        budget, claim = cmd_drain.gh_budget, cmd_drain.cmd_dispatch._local_claim
        git(self.repo, "remote", "add", "origin", "https://github.com/o/r.git")
        posted = []
        ok = lambda args: access(args[1:]) or posted.append(args) or subprocess.CompletedProcess(args, 0, "https://example.test/c/1\n", "")
        failed = lambda args: subprocess.CompletedProcess(args, 1, "", "HTTP 502:\nbad gateway")
        for n, (cause, patch, runner, agent) in enumerate((
                ("rate limit was hit", mock.patch.object(budget, "refusal", lambda resource="": "GitHub's rate limit was hit" if resource != "graphql" else ""), ok, "drain"),
                ("its share", mock.patch.object(budget, "reserve_write", return_value="The drain is at its share"), ok, "drain"),
                ("HTTP 502: bad gateway", mock.patch.object(budget, "refusal", return_value=""), failed, "a-session-id")), start=7):
            with self.subTest(cause):
                claim("o/r", n, time.time(), write=agent)
                del posted[:]
                with patch:
                    sent, said = quiet(cmd_drain.Io(self.repo, "o/r", agent, runner).release, n)
                self.assertEqual((False, []), (sent, posted))
                self.assertEqual(1, len(said.splitlines()), said)
                self.assertIn(f"#{n} keeps its claim", said)
                self.assertIn(cause, said)
                self.assertEqual(f"held by {agent}", claim("o/r", n, time.time()))
                out = []
                with mock.patch.object(cmd_drain, "status_page", return_value=""):
                    self.assertTrue(cmd_drain.take_run(cmd_drain.Io(self.repo, "o/r", runner=ok), "o/r", "drain r", say=out.append))
                self.assertIn("body=Claim released\n- Session: drain", " ".join(posted[0]))
                self.assertIn(f"Released the claims no run holds: #{n}.", out[-1])
                self.assertEqual("", claim("o/r", n, time.time()))
                run_lock.release("o/r", os.getpid())

    def test_a_stop_comment_during_a_rest_hold_is_queued_and_sent_at_the_next_replay(self):  # #1603
        cmd_drain.gh_budget.note_limit(resources=("rest",), fetch=lambda: {})
        self.io.comment(7, "Drain blocked: validation failed.")
        sent = []
        cmd_drain.gh_budget.replay(run=lambda argv, cwd: sent.append((argv, cwd)) or subprocess.CompletedProcess(argv, 0, "", ""))
        self.assertEqual([(["gh", "api", "-X", "POST", "repos/o/r/issues/7/comments", "-f", "body=Drain blocked: validation failed."], str(self.repo))], sent)


class OwnRepoOnly(unittest.TestCase):
    """A drain or dispatch of a repo OliverCode may not write in takes no lock, posts no claim or release and starts no builder (#1744)."""

    def setUp(self):
        self.enterContext(mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(temp_dir(self))}))
        self.repo = temp_dir(self)
        (self.repo / "docs").mkdir()
        (self.repo / "docs" / "backlog-config.json").write_text(json.dumps({"repoOwner": "o", "repoName": "r", "projectId": "PVT_x"}))
        scratch_repo(self.repo, branch="main")
        cmd_drain.cmd_dispatch._local_claim("o/r", 9, time.time(), write="drain")  # a claim a stopped run left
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
        """(exit code, output) of a drain, then of a dispatch of story 7."""
        no_builder = mock.patch.object(cmd_drain, "work_story", side_effect=AssertionError("a builder started"))
        with mock.patch.object(cmd_drain, "resolve_repo", return_value=self.repo), mock.patch.object(cmd_drain, "drain", side_effect=AssertionError("a run started")), \
                mock.patch.object(cmd_drain.run_lock, "acquire", side_effect=AssertionError("the lock was taken")), no_builder:
            yield quiet(cmd_drain.command_drain, ["r", "--foreground"], lambda repo, slug, parallel=None: cmd_drain.Io(repo, slug, runner=self.runner(reply)))
            yield quiet(cmd_drain.cmd_dispatch.command_dispatch, ["7"], runner=self.runner(reply), repo=self.repo)

    def refused(self, said, reply=None):
        for code, out in self.runs(reply or access(["repos/o/r"])):
            self.assertEqual((1, 1), (code, len(out.splitlines())), out)
            self.assertIn("Refused: no run starts for ", out)
            self.assertIn(said, out)
        self.assertEqual([], [a for a in self.sent if any(x.startswith("body=") for x in a)])
        self.assertEqual("held by drain", cmd_drain.cmd_dispatch._local_claim("o/r", 9, time.time()))

    def test_a_folder_with_no_origin_starts_nothing(self):
        self.refused("has no origin")

    def test_a_repo_the_account_cannot_push_to_starts_nothing(self):
        git(self.repo, "remote", "add", "origin", "https://github.com/o/r.git")
        self.refused("cannot push to o/r", access(["repos/o/r"], push=False))

    def test_an_unread_access_starts_nothing(self):
        git(self.repo, "remote", "add", "origin", "https://github.com/o/r.git")
        self.refused("could not be read: HTTP 502", subprocess.CompletedProcess([], 1, "", "HTTP 502"))

    def test_the_users_own_repo_takes_its_run_and_releases_the_stale_claim(self):
        git(self.repo, "remote", "add", "origin", "git@github.com:o/r.git")
        io = cmd_drain.Io(self.repo, "o/r", runner=self.runner(access(["repos/o/r"])))
        with mock.patch.object(cmd_drain, "status_page", return_value=""):
            self.assertTrue(quiet(cmd_drain.take_run, io, "o/r", "drain r")[0])
        self.assertEqual(1, len([a for a in self.sent if any(x.startswith("body=Claim released") for x in a)]))
        cmd_drain.run_lock.release("o/r", os.getpid())


class RunnerWrites(unittest.TestCase):
    """#1692: the runner's comments and edits count in the drain's share and are never refused, and the processes it starts are told the lane."""

    def setUp(self):
        self.home, self.repo = temp_dir(self), temp_dir(self)
        patcher = mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(self.home)})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.sent = []
        self.io = cmd_drain.Io(self.repo, "o/r", runner=self.gh)

    def gh(self, args):
        self.sent.append(args)
        return subprocess.CompletedProcess(args, 0, json.dumps({**OWN, "state": "closed"}), "")

    def keep_open(self):
        with mock.patch.object(cmd_drain, "backlog_config", lambda repo: {}), mock.patch.object(cmd_drain.cmd_dispatch.batch_project, "with_queue", lambda fn: None):
            self.io.keep_open(7)

    def add_files_area(self):
        with mock.patch.object(cmd_drain.gitfiles, "tracked_files", return_value=["a.py"]), \
                mock.patch.object(cmd_drain.model, "run_cli", return_value={"code": 0, "text": "Files area: a.py"}):
            self.assertTrue(self.io.add_files_area({**OWN, "number": 7, "title": "t", "body": "As the owner"}))

    def test_a_comment_a_reopen_and_a_body_edit_each_record_one_write_of_the_drains_share(self):
        for name, act, writes in (("comment", lambda: self.io.comment(7, "x"), 1), ("reopen", self.keep_open, 1), ("body edit and its comment", self.add_files_area, 2)):
            with self.subTest(name):
                (self.home / "gh-writes.json").unlink(missing_ok=True)
                del self.sent[:]
                act()
                self.assertEqual(writes, sum("-X" in args for args in self.sent))
                self.assertEqual([int] * writes, [type(t) for t in recorded_writes(self.home)])

    def test_a_claim_and_a_release_comment_each_record_one_write(self):
        self.io.claim(7)
        self.assertEqual(1, len(recorded_writes(self.home)))
        self.io.refresh_claims(now=time.time() + cmd_drain.cmd_dispatch.log_action.CLAIM_HOURS * 3600)
        self.assertEqual(2, len(recorded_writes(self.home)))
        io = self.io

        class ReleasedAfterSnapshot(dict):  # a builder releases between the refresh's snapshot and its write (#1875)
            def items(self):
                snapshot = list(dict.items(self))
                self.released = io.release(7)
                return snapshot
        io.claimed_at = ReleasedAfterSnapshot(io.claimed_at)
        io.refresh_claims()
        self.assertTrue(io.claimed_at.released)
        self.assertEqual((3, 3), (len(recorded_writes(self.home)), len(self.sent)))
        self.assertNotIn("o/r#7", (self.home / "dispatch-claims.json").read_text())

    def test_at_the_share_or_the_cap_the_runners_writes_are_sent_and_recorded(self):
        for name, seeded in (("share", [int(time.time()) - 120] * 150), ("cap", [time.time() - 120] * 250)):
            with self.subTest(name):
                (self.home / "gh-writes.json").write_text(json.dumps(seeded))
                del self.sent[:]
                self.assertTrue(self.io.comment(7, "x"))
                self.keep_open()
                self.assertEqual(2, sum("-X" in args for args in self.sent))
                self.assertEqual(len(seeded) + 2, len(recorded_writes(self.home)))

    def test_a_queued_comment_records_nothing_until_the_replay_sends_it_in_the_drains_share(self):
        cmd_drain.gh_budget.note_limit(resources=("rest",), fetch=lambda: {})
        io = cmd_drain.Io(self.repo, "o/r")  # the real gh, which refuses a held call without sending it
        with mock.patch.object(cmd_drain.cmd_dispatch.subprocess, "run") as run:
            self.assertTrue(io.comment(7, "x"))
        run.assert_not_called()
        self.assertEqual([], recorded_writes(self.home))
        cmd_drain.gh_budget.replay(run=lambda argv, cwd: subprocess.CompletedProcess(argv, 0, "", ""))
        self.assertEqual([int], [type(t) for t in recorded_writes(self.home)])

    def test_the_drains_bug_intake_records_its_writes_in_the_drains_share(self):  # #1693
        def intake_run(repo, gh):
            gh(["-X", "POST", "repos/o/r/issues/7/comments", "-f", "body=x"])

        with mock.patch.object(cmd_drain.intake, "bugs", intake_run), mock.patch.object(cmd_drain.intake.subprocess, "run") as run:
            self.io.find_bugs()
        self.assertEqual((1, [int]), (run.call_count, [type(t) for t in recorded_writes(self.home)]))

    def test_the_landing_the_log_entry_and_the_close_are_told_their_writes_are_the_drains(self):
        scratch_repo(self.repo, branch="main")
        git(self.repo, "commit", "--allow-empty", "-qm", "Fix the thing (#7)")
        git(self.repo, "update-ref", "refs/remotes/origin/main", "HEAD")
        lanes, real_run = {}, subprocess.run

        def started(args, **kwargs):
            if args[0] != sys.executable:
                return real_run(args, **kwargs)
            lanes[Path(args[1]).name] = kwargs.get("env", {}).get("OLIVERCODE_GH_LANE")
            return subprocess.CompletedProcess(args, 0, "", "")

        with mock.patch.object(cmd_drain.subprocess, "run", started):
            self.io.land(self.repo, 7)
            self.assertEqual((True, ""), self.io.close_by_script(self.repo, 7, "pushed"))
        self.assertEqual(dict.fromkeys(("olivercode", "log_action.py", "complete_story.py"), "drain"), lanes)


class Held(FakeIo):
    """A FakeIo whose builders wait on a gate, so a stop finds every story still in flight (#1076)."""
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.gate = threading.Event()

    def build(self, i, wt, note):
        self.gate.wait(5)
        return super().build(i, wt, note)


class StoppedRun(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(temp_dir(self))})
        patcher.start()
        self.addCleanup(patcher.stop)
        mock.patch("lib.cmd_status.write_digest").start()
        mock.patch.object(cmd_drain.run_scope, "_stopped", False).start()  # a stopped run refuses later runs for the life of its process (#1615)
        self.addCleanup(mock.patch.stopall)

    def test_a_stop_releases_the_stories_in_flight_and_returns_them_to_ready(self):
        """#1076: Ctrl-C or SIGTERM releases the claim on every story the run was building and does not wait for their builders."""
        io = Held([issue(1), issue(2)], cap=2)
        self.addCleanup(io.gate.set)
        with mock.patch.object(cmd_drain, "wait", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            cmd_drain.drain(io, state(), sleep=lambda s: None, say=lambda t: None)
        self.assertEqual(([1, 2], [1, 2]), (sorted(io.kept), sorted(io.released)))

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
        def wait(fs, timeout=None, return_when=None):
            entered.wait(5)
            raise KeyboardInterrupt
        st = state()
        with mock.patch.object(cmd_drain, "land_batch", land_batch), mock.patch.object(cmd_drain, "wait", wait), self.assertRaises(KeyboardInterrupt):
            cmd_drain.drain(io, st, sleep=lambda s: None, say=lambda t: None)
        self.assertEqual([1], st["closed"])
        self.assertIn((2, "its landing was refused"), io.kept_reasons)

    def test_sigterm_releases_the_run_lock_and_the_handler_is_put_back(self):
        """#1076: SIGTERM raises inside the run, so the lock goes and the process ends with 130 instead of being killed mid-claim."""
        def stopped(io, st, sleep=None):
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
        cmd_drain.cmd_dispatch._local_claim("o/r", 7, now, write="drain")
        cmd_drain.cmd_dispatch._local_claim("o/s", 8, now, write="drain")
        cmd_drain.cmd_dispatch._local_claim("o/r", 9, now, write="dispatch")
        io = FakeIo([])
        out = []
        with mock.patch.object(cmd_drain, "status_page", return_value=""):
            self.assertTrue(cmd_drain.take_run(io, "o/r", "drain r", say=out.append))
        self.assertEqual([7, 9], io.released)
        self.assertIn("Released the claims no run holds: #7, #9", out[-1])
        self.assertEqual("held by drain", cmd_drain.cmd_dispatch._local_claim("o/s", 8, now))

    def test_a_new_run_leaves_a_chat_sessions_claim_which_counts_as_free_once_stale(self):
        """#1536: only a runner's claim is released, so a story a chat session is building is skipped as claimed until its claim ages out."""
        now = time.time()
        cmd_drain.cmd_dispatch._local_claim("o/r", 7, now, write="238bb789-a732-4d0d-871f-97cec369e8a4")
        io = FakeIo([])
        with mock.patch.object(cmd_drain, "status_page", return_value=""):
            self.assertTrue(cmd_drain.take_run(io, "o/r", "drain r", say=lambda t: None))
        self.assertEqual([], io.released)
        reader = cmd_drain.Io(Path("/x"), "o/r")
        self.assertTrue(reader.claimed({"number": 7}))
        with mock.patch.object(cmd_drain.time, "time", return_value=now + cmd_drain.cmd_dispatch.log_action.CLAIM_HOURS * 3600 + 1):
            self.assertFalse(reader.claimed({"number": 7}))

    def test_a_finished_run_returns_its_code_without_ending_the_process(self):
        """#1076: only a stopped run ends the process, so a run that finishes returns to its caller."""
        ended = []
        with mock.patch.object(cmd_drain, "resolve_repo", return_value=Path("/x")), mock.patch.object(cmd_drain, "backlog_config", return_value={"repoOwner": "o", "repoName": "r"}), \
                mock.patch.object(cmd_drain.cmd_dispatch, "origin_slug", return_value="o/r"), mock.patch.object(cmd_drain, "drain", return_value=0):
            code, _ = quiet(cmd_drain.command_drain, ["r", "--foreground"], lambda repo, slug, parallel=None: FakeIo([]), exit_now=ended.append)
        self.assertEqual((0, []), (code, ended))


END = "2026-11-29T18:00+00:00"
END_AT = datetime.fromisoformat(END).timestamp()


class EndTime(unittest.TestCase):
    """#1650: a drain starts no new story once the time in its end-time file has passed. The clock is FakeIo's."""

    def setUp(self):
        self.home = temp_dir(self)
        self.file = self.home / "end"
        self.file.write_text(END + "\n")
        mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(self.home), cmd_drain.END_ENV: str(self.file)}).start()
        mock.patch("lib.cmd_status.write_digest").start()
        mock.patch.object(cmd_drain, "resolve_repo", return_value=Path("/x/r")).start()
        mock.patch.object(cmd_drain, "slug_of", return_value="o/r").start()
        mock.patch.object(cmd_drain, "notify").start()
        self.addCleanup(mock.patch.stopall)

    def command(self, io, *argv):
        spawned = []
        code, out = quiet(cmd_drain.command_drain, ["r", "--foreground", *argv], lambda repo, slug, parallel=None: io, spawn=lambda cmd, **kw: spawned.append(kw))
        rows = [json.loads(l) for l in (self.home / "run-log.jsonl").read_text().splitlines()]
        return code, out, spawned, rows

    def passes_during_the_build(self, io):
        build = io.build

        def late(i, wt, note):
            out = build(i, wt, note)
            io.clock = END_AT
            return out

        io.build = late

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

    def test_a_moved_head_past_the_end_time_restarts_nothing(self):
        io = FakeIo([issue(1)])
        io.moves_on_land = True
        self.passes_during_the_build(io)
        _, _, spawned, rows = self.command(io)
        self.assertEqual(([], []), (spawned, [r for r in rows if r["stage"] == "restarting"]))

    def test_a_run_that_also_met_the_usage_limit_says_both(self):
        io = FakeIo([issue(1)], builds={1: [{"done": False, "usage_limit": True, "reason": "limit"}]})
        self.passes_during_the_build(io)
        reason = self.command(io)[3][-1]["reason"]
        self.assertIn("usage limit", reason)
        self.assertTrue(reason.endswith(cmd_drain.END_REACHED))

    def test_a_time_with_no_zone_is_in_the_owners_zone_and_an_unread_file_keeps_the_last_time(self):
        io, st = FakeIo([]), {"end_file": str(self.file)}
        self.file.write_text("2026-11-29 13:00")  # 18:00 UTC in New York
        with mock.patch.object(cmd_drain.local_config, "zone", return_value=ZoneInfo("America/New_York")):
            self.assertFalse(cmd_drain.past_end(io, st))
        io.clock = END_AT
        self.file.write_text("six o'clock")
        said_lines = []
        self.assertEqual([True, True], [cmd_drain.past_end(io, st, said_lines.append) for _ in range(2)])
        self.assertEqual(1, len(said_lines))

    def test_with_no_end_time_every_story_builds_a_crash_restarts_and_the_row_gives_no_reason(self):
        del os.environ[cmd_drain.END_ENV]
        io = FakeIo([issue(1)], builds={1: [{"done": False, "reason": "crashed"}]})
        io.clock = END_AT * 2
        io.moves_on_land = True
        _, _, spawned, rows = self.command(io)
        self.assertEqual(([1, 1], [1]), (io.started, io.closed))
        self.assertNotIn("reason", rows[-1])
        self.assertNotIn(cmd_drain.END_ENV, spawned[0]["env"])


class SpendCap(unittest.TestCase):
    """#1844: a plain drain starts no new story or restart once the spend recorded since it started reaches its cap."""

    command = EndTime.command

    def setUp(self):
        self.home = temp_dir(self)
        mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(self.home)}).start()
        os.environ.pop(cmd_drain.END_ENV, None)
        mock.patch("lib.cmd_status.write_digest").start()
        mock.patch.object(cmd_drain, "resolve_repo", return_value=Path("/x/r")).start()
        mock.patch.object(cmd_drain, "slug_of", return_value="o/r").start()
        self.notify = mock.patch.object(cmd_drain, "notify").start()
        self.addCleanup(mock.patch.stopall)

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
        for argv, each, figures in (((), 60.0, "$120.00 of $100.00"), (("--cap", "20"), 12.0, "$24.00 of $20.00")):
            with self.subTest(argv=argv):
                (self.home / "run-log.jsonl").unlink(missing_ok=True)
                io = self.spending(FakeIo([issue(1), issue(2), issue(3)], cap=1), each)
                _, out, _, rows = self.command(io, *argv)
                self.assertEqual(([1, 2], [1, 2], []), (io.started, io.closed, io.kept))  # the one in progress lands, and #3 stays Ready
                reached = f"{cmd_headsdown.CAP_REACHED} {figures} ({cmd_status.PRICE_NOTE})."
                self.assertIn(f"No new story starts. {reached}", out)
                self.assertEqual(reached, rows[-1]["reason"])
                self.assertEqual(f"{reached} 2 stories landed.", self.notify.call_args.args[0])
                for text in (cmd_status.exit_line("r", cmd_status.run_rows(rows, "r")), cmd_status.watch_line(rows[-1], rows),
                             cmd_status.last_run(rows, "o/r")[0]):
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
GONE_LINE = "Error: 'queue' is not a valid command. Guide: olivercode guide"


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

    def test_hours_start_a_run_over_the_repos_with_a_cap_of_100_dollars(self):
        a, b, _ = self.repos
        self.assertEqual(0, self.command(b, a, "--hours", "1.5")[0])
        record = cmd_headsdown.read()
        self.assertEqual((["o/b", "o/a"], 100.0, "", 5400), ([r["slug"] for r in record["repos"]], record["cap"], record["goal"], round(record["until"] - record["start"])))
        self.assertEqual(["-m", "lib.cmd_headsdown"], self.spawned[0][0][-2:])

    def test_a_run_takes_the_cap_and_goal_named(self):
        self.assertEqual(0, self.command("--goal", "clear the P1s", self.repos[0], "--cap", "12.5", "--hours", "2")[0])
        record = cmd_headsdown.read()
        self.assertEqual((12.5, "clear the P1s"), (record["cap"], record["goal"]))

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

    def test_stop_tells_the_run_in_progress_to_stop(self):
        self.command(self.repos[0], "--hours", "2")
        self.assertEqual(0, self.command("--stop")[0])
        self.assertTrue(cmd_headsdown.stop_path().exists())
        self.assertEqual(1, len(self.spawned))

    def test_stop_with_no_run_says_so(self):
        code, out = self.command("--stop")
        self.assertEqual(1, code)
        self.assertIn("No heads down run is in progress.", out)

    def test_wrong_use_prints_the_use_and_starts_nothing(self):
        a, b, _ = self.repos
        wrong = [[], [a, b], [a, b, "--parallel", "2"], ["--hours", "2"], [a, "--bogus"], [a, "--goal", "x"], [a, "--stop"],
                 ["--stop", "now"], [a, "--hours"], [a, "--hours", "2", "--goal"], [a, "--hours", "2", "--goal", "--cap"],
                 [a, "--hours", "2", "--parallel", "2"], [a, "--hours", "2", "--foreground"], [a, "--parallel", "1.5"]]
        wrong += [[a, "--hours", "2", flag, bad] for flag in ("--hours", "--cap") for bad in ("0", "-1", "two", "nan", "inf", "1e12")]
        for argv in wrong:
            with self.subTest(argv=argv):
                self.assertEqual((2, cmd_drain.USAGE + "\n"), self.command(*argv))
        self.assertEqual(([], {}), (self.spawned, cmd_headsdown.read()))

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
        with mock.patch.dict(os.environ, mine), mock.patch.object(cmd_drain, "drain", side_effect=moved), mock.patch.object(cmd_drain, "notify"), \
                mock.patch("lib.cmd_status.write_digest"):
            self.assertEqual(0, self.command(self.repos[0], "--foreground", factory=lambda *a, **k: FakeIo([]))[0])
        restart = self.spawned[0][1]["env"]
        self.assertEqual(mine[cmd_drain.END_ENV], restart[cmd_drain.END_ENV])
        self.assertNotIn(cmd_drain.SPEND_ENV, restart)  # only the run's own cap applies to its drains (#1844)
        with mock.patch.dict(os.environ, restart):
            self.assertEqual(0, self.command(self.repos[0])[0])
        self.assertEqual(2, len(self.spawned))

    def test_a_repo_the_run_does_not_name_or_a_run_that_ended_refuses_nothing(self):
        self.command(self.repos[0], "--hours", "2")
        del self.spawned[:]
        self.assertEqual(0, self.command(self.repos[2])[0])
        cmd_headsdown.write({**cmd_headsdown.read(), "ended": time.time()})
        self.assertEqual(0, self.command(self.repos[0])[0])
        self.assertEqual(2, len(self.spawned))

    def test_the_help_calls_it_heads_down(self):
        row, text = next(entry for entry in cli.COMMANDS if entry[0].startswith("olivercode drain "))
        self.assertIn("--hours", row)
        self.assertIn("heads down", text)
        self.assertIn("heads down", cmd_drain.USAGE)

    def test_a_backlog_story_a_drain_can_build_goes_to_ready_and_the_rest_stay(self):  # #2040
        rows = [{"number": 4, "status": "Backlog", "labels": [], "body": ""},
                {"number": 5, "status": "Backlog", "labels": [{"name": "owner"}], "body": ""},
                {"number": 6, "status": "Backlog", "labels": [{"name": "epic"}], "body": ""},
                {"number": 7, "status": "Ready", "labels": [], "body": ""}]
        for name, issues, moved, said in (("promotes", rows, [4], "o/r moves #4 from Backlog to Ready"), ("nothing", [rows[3]], [], "")):
            with self.subTest(name), mock.patch.object(cmd_drain.Io, "set_card") as card, mock.patch.object(cmd_drain.Io, "send_cards") as send:
                board = cmd_headsdown.Io()
                board.open_stories = lambda repo, issues=issues: (issues, "")
                result, printed = quiet(board.promote, {"slug": "o/r", "path": "/repo"})
                self.assertEqual(moved, result)
                self.assertEqual([mock.call(n, {"status": "Ready"}) for n in moved], card.call_args_list)
                self.assertEqual(bool(moved), send.called)
                self.assertIn(said, printed)


class SettleIo(FakeIo):
    """A FakeIo as settle_stopped reads it: each story's comments, which the judgement joins, and the queued card writes it asks to send."""

    def __init__(self, issues):
        super().__init__(issues)
        self.agent, self.notes, self.sent = "headsdown", {}, 0

    def own_comments(self, n):
        return list(self.notes.get(n, [])), ""

    def comment(self, n, body):
        super().comment(n, body)
        self.notes.setdefault(n, []).append(said(body)[0])

    def send_cards(self):
        self.sent += 1


def judgement(verdict="leave", recommend="Split the story.", reason="It is too wide.", **lines):
    text = "\n".join([f"VERDICT: {verdict}", f"RECOMMENDED: {recommend}", f"REASON: {reason}", *(f"{k.upper()}: {v}" for k, v in lines.items())])
    return {"verdict": "findings", "text": text}


OWNER_ASK = judgement("owner", "Buy the licence.", category="spending", question="May the run buy the licence?")
RETRY = judgement("retry", "Build it again.", "Its blocker landed.", changed="#9 landed after the stop.")


class SettleStopped(unittest.TestCase):
    """#1655: a second reviewer judges the stories a heads down run's drains stopped, with a fake reviewer and the owner queue in a home of its own."""

    def setUp(self):
        mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(temp_dir(self))}).start()
        mock.patch.object(settle_stopped, "fleet_names", return_value=["secretproj", "r"]).start()
        self.refusal = mock.patch.object(settle_stopped.gh_budget, "refusal", return_value="").start()
        mock.patch.dict(agent_loop.STORY_SLUG).start()
        self.addCleanup(mock.patch.stopall)
        self.repo = {"name": "r", "slug": "o/r"}
        self.record = {"start": time.time() - 60, "repos": [self.repo]}
        self.asked, self.replies, self.said = [], {}, []
        self.stamps = 0

    def stop(self, n, reason="Drain stopped: Stuck: rounds 1 and 2 failed validation the same way.", **row):
        self.stamps += 1
        at = datetime.fromtimestamp(time.time() - 30 + self.stamps, ZoneInfo("UTC")).strftime("%Y-%m-%dT%H:%M:%SZ")
        agent_loop.append_run_log({"story": f"story-{n}", "repo": "r", "slug": "o/r", "stage": "stopped", "at": at, "reason": reason, **row})

    def review(self, task, cwd, session, tail, **kw):
        self.asked.append((session, task, tail, kw))
        reply = self.replies.get(session, judgement())
        return reply() if callable(reply) else reply

    def settle(self, io, may=True):
        return settle_stopped.settle(self.record, self.repo, io, lambda: may, review=self.review, say=self.said.append)

    def queued(self):
        return [i for i in cmd_owner.items() if i["status"] == "open"]

    def assertUntouched(self, io):
        self.assertEqual(([], [], []), (io.comments, getattr(io, "cards", []), self.queued()))

    def test_a_stopped_story_in_backlog_or_ready_gets_one_reviewers_recommendation_and_reason(self):
        io = SettleIo([issue(1, "Do it.", status="Backlog"), issue(2), issue(3, status="In Progress")])
        io.notes[1] = said("Drain blocked: it failed.") + said("Claim\n- Session: drain\n- Time: x")
        for n in (1, 2, 3, 4):  # 4 is closed
            self.stop(n)
        self.assertEqual([], self.settle(io))
        self.assertEqual(["story-1", "story-2"], [a[0] for a in self.asked])
        session, task, tail, kw = self.asked[0]
        for part in ("Do it.", "Drain blocked: it failed.", "Repos in scope: o/r"):
            self.assertIn(part, task)
        self.assertNotIn("Claim", task)
        self.assertIn("failed validation the same way", tail)
        self.assertEqual((settle_stopped.JUDGE_BRIEF, 1), (kw["brief"], kw["attempts"]))
        self.assertEqual("o/r", agent_loop.STORY_SLUG["story-1"])
        self.assertEqual([1, 2], [n for n, _ in io.comments])
        body = io.comments[0][1]
        self.assertTrue(body.startswith(cmd_drain.JUDGED))
        for part in ("Recommended: Split the story.", "Reason: It is too wide."):
            self.assertIn(part, body)
        self.assertEqual(([], [], "Do it.\nFiles area: scripts/story_1.py"), (getattr(io, "cards", []), self.queued(), io.issues[0]["body"]))

    def test_a_row_of_a_chat_another_repo_or_before_the_run_is_not_judged(self):
        io = SettleIo([issue(1), issue(2), issue(3)])
        self.stop(1, runner="chat")
        self.stop(2, slug="o/other")
        self.stop(3, at="2000-01-01T00:00:00Z")
        self.assertEqual(([], [], 0), (self.settle(io), self.asked, io.sent))

    def test_a_judged_story_that_stops_again_queues_one_owner_line_and_starts_no_reviewer(self):
        io = SettleIo([issue(1), issue(2)])
        io.notes[2] = said(f"{cmd_drain.JUDGED}, earlier.")
        self.stop(1)
        self.stop(2)
        self.settle(io)
        self.settle(io)  # the same stops are recorded, so nothing is said twice
        self.assertEqual(["story-1"], [a[0] for a in self.asked])
        self.assertEqual(["settle-again:o/r#2"], [i["key"] for i in self.queued()])
        for _ in range(2):
            self.stop(1)
            self.settle(io)
        self.assertEqual(1, len(self.asked))
        self.assertEqual(["settle-again:o/r#2", "settle-again:o/r#1"], [i["key"] for i in self.queued()])
        self.assertEqual(1, len([n for n, _ in io.comments if n == 1]))

    def test_a_story_tried_once_gets_no_second_reviewer(self):
        io = SettleIo([issue(1)])
        self.replies["story-1"] = {"verdict": "none", "text": "claude exited 1."}
        for _ in range(2):
            self.stop(1)
            self.settle(io)
        self.assertEqual(1, len(self.asked))
        self.assertUntouched(io)

    def test_no_reviewer_reads_a_gated_blocked_claimed_or_outside_story(self):
        io = SettleIo([issue(1, labels=["owner-gate"]), issue(2), issue(3), {**issue(4), "author_association": "NONE"}, issue(5)])
        io.deps, io.claims = {2: [5]}, {3}
        for n in (1, 2, 3, 4):
            self.stop(n)
        self.settle(io)
        self.assertEqual([], self.asked)
        self.assertUntouched(io)

    def test_a_groom_answer_is_judged_once_and_restarts_the_repo_only_when_a_story_can_build(self):  # #1788
        def answer(n, status):
            cmd_owner.close(cmd_owner.add("headsdown", f"Story #{n} needs your decision: keep?", extra={"key": f"groom:o/r#{n}", "story": n})["id"], answer="Yes, keep it.")
            return SettleIo([issue(n, status=status)])

        with self.subTest("the answer sends the story back to Ready"):
            io = answer(1, "Backlog")
            self.replies["story-1"] = RETRY
            self.assertEqual(([1], ["story-1"]), (self.settle_answered(io), [a[0] for a in self.asked]))
        with self.subTest("the cards were already moved and a story can build"):
            io = answer(2, "Ready")
            self.assertEqual(([2], ["story-2"]), (self.settle_answered(io), [a[0] for a in self.asked][1:]))
        with self.subTest("nothing can build, so the repo stays done and says why"):
            io = answer(3, "Backlog")
            self.replies["story-3"] = judgement("leave")
            self.assertEqual(([], ["o/r stays done: no story is Ready and can build after the answer."]), (self.settle_answered(io), self.said[-1:]))
        with self.subTest("a judged answer is not read again"):
            self.assertEqual(([], 3), (self.settle_answered(SettleIo([issue(1)])), len(self.asked)))
        with self.subTest("a review with no verdict keeps the answer and the policy line for the next run"):
            cmd_owner.close(cmd_owner.add("headsdown", "Story #4 needs your decision: keep?", extra={"key": "settle:o/r#4", "story": 4})["id"], answer="Yes, keep it.")
            cmd_owner.add("drain", "Story #4 waits on you.", extra={"key": "policy-stop:o/r#4"})
            io = SettleIo([issue(4, status="Backlog")])
            self.replies["story-4"] = {"verdict": "none", "text": "no reply"}
            self.assertEqual(([], {4}), (self.settle_answered(io), set(settle_stopped.answers(self.repo, self.record["start"]))))
            self.assertEqual(["policy-stop:o/r#4"], [i["key"] for i in cmd_owner.open_items() if i.get("key") == "policy-stop:o/r#4"])
            self.replies["story-4"] = RETRY
            self.assertEqual(([4], []), (self.settle_answered(io), [i["key"] for i in cmd_owner.open_items() if i.get("key") == "policy-stop:o/r#4"]))

    def settle_answered(self, io):
        return settle_stopped.settle(self.record, self.repo, io, lambda *_: True, review=self.review, say=self.said.append)

    def test_a_stuck_blocker_this_run_stopped_is_the_one_judged(self):
        io = SettleIo([issue(1, status="Backlog"), issue(2)])
        io.deps = {2: [1]}
        self.replies["story-1"] = RETRY
        self.stop(1)
        self.stop(2)
        self.assertEqual([1], self.settle(io))
        self.assertEqual((["story-1"], [(1, {"status": "Ready"})]), ([a[0] for a in self.asked], io.cards))

    def test_with_nothing_to_spend_or_no_verdict_the_story_is_unchanged(self):
        io = SettleIo([issue(1)])
        self.stop(1)
        self.settle(io, may=False)
        self.refusal.return_value = "held"
        self.settle(io)
        self.refusal.return_value = ""
        agent_loop.append_run_log({"story": "story-1-review", "slug": "o/r", "round": 1, "cost_usd": agent_loop.BACKSTOP})
        self.settle(io)
        self.assertEqual([], self.asked)
        self.assertUntouched(io)
        for number, reply in enumerate(({"verdict": "none", "text": "no reply"}, {"verdict": "findings", "text": "I am not sure."},
                                        judgement("owner"), judgement("retry", reason="")), start=2):
            with self.subTest(reply=reply):
                io = SettleIo([issue(number)])
                self.replies[f"story-{number}"] = reply
                self.stop(number)
                self.assertEqual([], self.settle(io))
                self.assertUntouched(io)
                self.assertEqual({"outcome": "no verdict", "posted": False}, self.repo["judgements"][str(number)])

    def test_after_a_usage_limit_no_further_reviewer_starts(self):
        io = SettleIo([issue(1), issue(2)])
        self.replies["story-1"] = {"verdict": "none", "text": "usage limit", "usage_limit": True}
        self.stop(1)
        self.stop(2)
        self.settle(io)
        self.assertEqual(["story-1"], [a[0] for a in self.asked])
        self.assertNotIn("2", self.repo["judgements"])  # it is still to be judged

    def test_a_reply_with_a_secret_or_a_private_name_is_not_posted_and_the_record_says_so(self):
        replies = {1: (judgement("retry", reason="Set password: hunter2 first.", changed="x"), "a secret"),
                   2: (judgement(reason="The key is " + "ghp_" + "a" * 36), "a secret"),
                   3: (judgement("owner", category="spending", question="Does secretproj pay?"), "a private repo")}
        io = SettleIo([issue(n, status="Backlog") for n in replies])
        for n, (reply, _) in replies.items():
            self.replies[f"story-{n}"] = reply
            self.stop(n)
        self.assertEqual([], self.settle(io))
        self.assertUntouched(io)
        for n, (_, why) in replies.items():
            self.assertIn(f"not posted, since it {'holds' if 'secret' in why else 'names'} {why}", self.repo["judgements"][str(n)]["outcome"])
        self.assertNotIn("hunter2", json.dumps(self.record) + "".join(self.said))

    def test_an_owner_question_is_queued_with_its_category_recommendation_and_what_waits(self):
        io = SettleIo([issue(1, status="Backlog"), issue(2), issue(3)])
        io.deps = {2: [1]}
        self.replies["story-1"] = OWNER_ASK
        self.replies["story-3"] = RETRY
        for n in (1, 3):
            self.stop(n)
        self.assertEqual([3], self.settle(io))  # the question holds no other story back
        (item,) = self.queued()
        self.assertEqual(("settle:o/r#1", 1, "spending", "Buy the licence.", "#1, #2"),
                         tuple(item[k] for k in ("key", "story", "category", "recommend", "waits")))
        self.assertIn("May the run buy the licence? It holds #2.", item["step"])
        self.assertEqual([(3, {"status": "Ready"})], io.cards)
        self.assertIn("Question: May the run buy the licence?", io.comments[0][1])

    def test_a_policy_ask_is_queued_for_the_owner_whatever_the_verdict(self):
        io = SettleIo([issue(1, status="Backlog")])
        self.replies["story-1"] = RETRY
        self.stop(1, cmd_drain.policy_stop_comment({"rule": "triggers.deleteFiles", "gate": "", "finding": "", "file": ""}))
        self.assertEqual([], self.settle(io))
        (item,) = self.queued()
        self.assertEqual(("settle:o/r#1", "permission", "Build it again."), (item["key"], item["category"], item["recommend"]))
        self.assertEqual([], getattr(io, "cards", []))

    def test_a_retry_that_names_what_changed_returns_the_story_to_ready_once(self):
        io = SettleIo([issue(1, status="Backlog"), issue(2), issue(3, status="Backlog")])
        self.replies = {"story-1": RETRY, "story-2": RETRY, "story-3": judgement("retry", changed="Nothing changed.")}
        for n in (1, 2, 3):
            self.stop(n)
        self.assertEqual([1, 2], self.settle(io))
        self.assertEqual([(1, {"status": "Ready"}), (2, {"status": "Ready"})], io.cards)
        self.assertIn("Changed since the stop: #9 landed after the stop.", io.comments[0][1])
        self.assertIn("names no change", io.comments[2][1])
        self.assertEqual([{"story": 1, "field": "Status", "old": "Backlog", "new": "Ready"}], self.repo["changes"])
        self.assertEqual(2, io.sent)  # sent before the read, and again so the next drain sees Ready
        self.stop(1)
        self.assertEqual([], self.settle(io))
        self.assertEqual((3, 2), (len(self.asked), len(io.cards)))

    def test_a_retry_never_lifts_a_stop_only_the_owner_may_lift(self):
        saved = f"{cmd_drain.SAVED} story/1, which no drain lands by itself."
        weak = f"Drain blocked: Landing failed: {cmd_drain.REFUSED} weakened-test\n\nRefused."
        for name, note, key in (("saved work", saved, ""), ("weakened test", weak, ""), ("an open question", "", "policy-stop:o/r#1")):
            with self.subTest(name):
                self.repo.pop("judgements", None)
                io = SettleIo([issue(1, status="Backlog")])
                io.notes[1] = said(note) if note else []
                if key:
                    cmd_owner.add("drain", "Story #1 waits on you.", extra={"key": key})
                self.replies["story-1"] = RETRY
                self.stop(1)
                self.assertEqual([], self.settle(io))
                self.assertEqual([], getattr(io, "cards", []))
                self.assertIn("The card stays where it is", io.comments[0][1])

    def test_a_label_a_blocker_or_a_claim_that_appears_during_the_review_writes_nothing(self):
        changes = {"an owner label": lambda io: io.issues[0].update(labels=[{"name": "owner-action"}]),
                   "a Blocked by line": lambda io: io.deps.update({1: [2]}), "a claim": lambda io: io.claims.add(1)}
        for name, change in changes.items():
            with self.subTest(name):
                self.repo.pop("judgements", None)
                io = SettleIo([issue(1, status="Backlog"), issue(2)])
                self.replies["story-1"] = lambda io=io, change=change: change(io) or RETRY
                self.stop(1)
                self.assertEqual([], self.settle(io))
                self.assertUntouched(io)

    def test_a_comment_github_refuses_moves_no_card(self):
        io = SettleIo([issue(1, status="Backlog")])
        io.comment = lambda n, body: False
        self.replies["story-1"] = RETRY
        self.stop(1)
        self.assertEqual([], self.settle(io))
        self.assertUntouched(io)

    def test_a_judgement_comment_that_quotes_parking_or_refusal_words_moves_no_card(self):
        quoted = (f"{cmd_drain.JUDGED}, after a stop.\n\n> Reason: it shares a.py in its Files area, {cmd_drain.RETURNED} "
                  f"{cmd_drain.REFUSED} no commit for (#7) on main.")
        parking = "It shares a.py in its Files area with #2."
        reader = lambda *bodies: cmd_drain.Io(Path("/repo"), "o/r", runner=reads(said(*bodies)))
        self.assertEqual("", reader(quoted).parked_for(7))
        self.assertEqual("overlap", reader(parking, quoted).parked_for(7))
        io = reader(quoted)
        landed = subprocess.CompletedProcess([], 0, "COMMIT\tabc\tOther work (#8)\n\nscripts/story_7.py\n", "")
        with mock.patch.object(io, "branch", return_value="main"), mock.patch.object(cmd_drain.subprocess, "run", return_value=landed):
            self.assertIsNone(io.landed_lead({**issue(7), "comments": 1}))

    def test_a_comment_says_whether_it_was_posted_or_queued(self):
        for code, stderr, posted in ((0, "", True), (1, "HTTP 422", False), (1, "API rate limit exceeded", True)):
            io = cmd_drain.Io(Path("/repo"), "o/r", runner=lambda args: subprocess.CompletedProcess(args, code, "", stderr))
            with mock.patch.object(cmd_drain.gh_budget, "enqueue"):
                self.assertEqual(posted, io.comment(1, "x"), stderr)

    def test_a_repo_oliver_code_may_not_write_in_gets_no_reviewer_and_no_write_and_one_line_says_why(self):  # #1744
        io = SettleIo([issue(1)])
        io.write_refusal = lambda: "this account cannot push to o/r"
        self.stop(1)
        self.assertEqual([], self.settle(io))
        self.assertEqual(([], 0, {}), (self.asked, io.sent, self.repo["seen"]))
        self.assertEqual(["No stopped story of o/r is judged: this account cannot push to o/r."], self.said)
        self.assertUntouched(io)

    def test_a_fault_in_the_judging_never_ends_the_run(self):
        with mock.patch.object(settle_stopped, "settle", side_effect=ValueError("boom")), mock.patch.object(sys, "stderr") as err:
            self.assertEqual([], cmd_headsdown.Io().settle(self.record, {**self.repo, "path": "/repo"}, lambda: True))
        self.assertIn("boom", "".join(c.args[0] for c in err.write.call_args_list))


class StaleCode(unittest.TestCase):
    """#1480: a drain runs the code on staging, and stops when its validation calls a command that is gone."""

    def setUp(self):
        self.home = temp_dir(self)
        mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(self.home)}).start()
        mock.patch("lib.cmd_status.write_digest").start()
        mock.patch.object(cmd_drain, "resolve_repo", return_value=Path("/x/r")).start()
        mock.patch.object(cmd_drain, "slug_of", return_value="o/r").start()
        self.notify = mock.patch.object(cmd_drain, "notify").start()
        self.addCleanup(mock.patch.stopall)

    def command(self, io, argv):
        spawned = []
        code, out = quiet(cmd_drain.command_drain, argv, lambda repo, slug, parallel=None: io, spawn=lambda cmd, **kw: spawned.append((cmd, run_lock.path("o/r").exists())))
        rows = [json.loads(l) for l in (self.home / "run-log.jsonl").read_text().splitlines()]
        return code, spawned, [r for r in rows if r["stage"] == "restarting"]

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

    def test_the_stories_being_built_finish_before_the_restart(self):
        io = Held([issue(1), issue(2), issue(3)], cap=2)
        claimed = []
        io.claim = lambda n, size="": claimed.append(n)
        io.code_head = lambda: f"head{int(len(claimed) >= 2)}"  # the head moves while both builders still run
        with mock.patch.object(cmd_drain, "wait", lambda *a, **k: io.gate.set() or wait(*a, **k)):
            _, spawned, _ = self.command(io, ["r", "--foreground"])
        self.assertEqual(([1, 2], [1, 2], 1), (sorted(io.started), sorted(io.closed), len(spawned)))

    def test_a_restarted_drain_leaves_a_stopped_story_until_its_text_changes_and_a_new_run_takes_it(self):  # #1783
        envs = []

        def run(*stories):
            io = FakeIo(stories, cap=1, builds={1: [{"done": False, "fatal": True, "reason": "x"}]})
            io.moves_on_land = True
            build = io.build

            def base_fails_on_2(i, wt, note):
                if i["number"] == 2:
                    raise cmd_drain.BaseFails("FAIL: x")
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

    def test_an_unmoved_head_restarts_nothing(self):
        _, spawned, rows = self.command(FakeIo([issue(1)]), ["r", "--foreground"])
        self.assertEqual(([], []), (spawned, rows))

    def test_a_gone_command_in_a_build_stops_new_stories_and_counts_nothing_against_the_story(self):
        io = FakeIo([issue(1), issue(2)], cap=1)
        io.build = mock.Mock(side_effect=cmd_drain.CommandGone(GONE_LINE))
        st = state()
        code, _ = quiet(cmd_drain.drain, io, st, sleep=lambda s: None)
        self.assertEqual((0, 1, [], 0), (code, io.build.call_count, st["blocked"], st["restarts"][1]))
        self.assertEqual(([1], [1]), (io.kept, io.released))
        self.notify.assert_called_once()
        self.assertIn("no longer exists", self.notify.call_args.args[0])
        self.assertEqual(1, len(io.comments))
        self.assertIn(GONE_LINE, io.comments[0][1])

    def test_a_gone_command_in_a_landing_starts_no_fix_round_and_notifies_once(self):
        io = FakeIo([issue(1, SHARED), issue(2), issue(3, SHARED)], cap=2)
        io.land = mock.Mock(side_effect=cmd_drain.CommandGone(GONE_LINE))
        st = state()
        quiet(cmd_drain.drain, io, st, sleep=lambda s: None)
        quiet(cmd_drain.drain, io, st, sleep=lambda s: None)  # the pass a queued story earns neither builds nor notifies again
        self.assertEqual(([1, 2], [], [1, 2]), (sorted(io.started), st["blocked"], sorted(io.kept)))
        self.assertEqual([1, 2], sorted(io.released))
        self.notify.assert_called_once()

    def real_io(self):
        repo = temp_dir(self)
        scratch_repo(repo, branch="main")
        return cmd_drain.Io(repo, "o/r", runner=reads([])), repo

    def test_a_gone_command_in_the_builders_validation_ends_the_loop_after_one_session(self):
        io, repo = self.real_io()
        sessions = []
        reply = {"code": 0, "text": "done", "tokens": 1, "session_id": "s"}
        with mock.patch.object(cmd_drain.agent_loop.model, "run_cli", lambda *a, **k: sessions.append(k["model"]) or reply), \
                mock.patch.object(cmd_drain.agent_loop, "validation_command", return_value=["true"]), \
                mock.patch.object(cmd_drain.agent_loop, "validate_code", return_value=(1, f"gate\n{GONE_LINE}")):
            with self.assertRaisesRegex(cmd_drain.CommandGone, "'queue' is not a valid command"):
                quiet(io.build, issue(5), repo, "")
        self.assertEqual(1, len(sessions))

    def test_a_failed_landing_reads_the_gone_command_from_the_land_log(self):
        io, _ = self.real_io()
        log = self.home / "land-r-5.log"
        for text, gone in ((f"{GONE_LINE}\nRESULT validate-failed", True), ("FAIL: test_x\nRESULT validate-failed", False)):
            log.write_text(text)
            ran = subprocess.CompletedProcess([], 1, f"RESULT validate-failed (log: {log})\n", "")
            with mock.patch.object(cmd_drain.agent_loop, "log_stage"), mock.patch.object(cmd_drain.subprocess, "run", return_value=ran):
                if gone:
                    self.assertRaises(cmd_drain.CommandGone, io.land, Path("/wt/5"), 5)
                else:
                    self.assertFalse(io.land(Path("/wt/5"), 5)[0])

    def test_the_code_head_is_olivercodes_own_commit(self):
        io, repo = self.real_io()
        git(repo, "commit", "--allow-empty", "-qm", "base")
        with mock.patch.object(cmd_drain, "OC_ROOT", repo):
            self.assertEqual(git(repo, "rev-parse", "HEAD").stdout.strip(), io.code_head())


GB = 1024 ** 3


class DiskAndLeftovers(unittest.TestCase):
    """#1712: a drain starts no builder while the disk is nearly full, and clears what runs leave when it ends. The disk and the removals are faked."""

    def setUp(self):
        self.home = temp_dir(self)
        mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(self.home)}).start()
        mock.patch("lib.cmd_status.write_digest").start()
        mock.patch.object(cmd_drain, "resolve_repo", return_value=Path("/x/r")).start()
        mock.patch.object(cmd_drain, "slug_of", return_value="o/r").start()
        mock.patch.object(cmd_drain.run_scope, "_stopped", False).start()
        self.notify = mock.patch.object(cmd_drain, "notify").start()
        self.addCleanup(mock.patch.stopall)
        self.naps, self.spawned = [], []

    def command(self, io):
        code, out = quiet(cmd_drain.command_drain, ["r", "--foreground"], lambda repo, slug, parallel=None: io, self.naps.append,
                          exit_now=lambda code: None, spawn=lambda cmd, **kw: self.spawned.append(cmd))
        rows = [json.loads(l) for l in (self.home / "run-log.jsonl").read_text().splitlines()]
        return code, out, rows[-1]

    def test_a_drain_that_ends_runs_the_removals_once_and_says_how_many_went(self):
        io = FakeIo([issue(1), issue(2)])
        io.leftovers = [maintain.Problem("run leftovers", "x", fixed=True, removed="2 old land log(s): a, b"),
                        maintain.Problem("run folders", "x", fixed=True, removed="1 run folder(s) left by a crashed run: c")]
        _, out, _ = self.command(io)
        self.assertEqual((1, 1), (io.cleared, io.intakes))
        self.assertIn("Cleanup removed 2 old land log(s): a, b; 1 run folder(s) left by a crashed run: c.\n", out)
        self.assertNotIn("Cleanup failed", out)

    def test_a_restart_reads_no_bugs_and_removes_nothing_and_the_drain_that_ends_does_both(self):
        first = FakeIo([issue(1)])
        first.moves_on_land = True
        self.command(first)
        self.assertEqual((1, 0, 0), (len(self.spawned), first.intakes, getattr(first, "cleared", 0)))
        last = FakeIo([])
        self.command(last)
        self.assertEqual((1, 1, 1), (len(self.spawned), last.intakes, last.cleared))

    def test_a_failed_removal_says_why_in_one_line_and_changes_no_result_or_exit_status(self):
        for leftovers, line in ((OSError("no lsof\nhere"), "Cleanup failed: OSError: no lsof here"),
                                ([maintain.Problem("temp sweep", "1 old test leftover(s) could not be removed: x")],
                                 "Cleanup failed: 1 old test leftover(s) could not be removed: x")):
            with self.subTest(line):
                io = FakeIo([issue(1)])
                io.leftovers = leftovers
                code, out, row = self.command(io)
                self.assertEqual((0, 1, 0, None), (code, row["landed"], row["stopped"], row.get("reason")))
                self.assertEqual([line], [l for l in out.splitlines() if l.startswith("Cleanup failed")])
                self.assertEqual("Done: 1 story landed. 0 will try again.", self.notify.call_args.args[0])

    def test_a_stopped_or_crashed_drain_removes_nothing(self):
        for stop, code in ((KeyboardInterrupt, 130), (RuntimeError, None)):
            io = FakeIo([])
            with self.subTest(stop.__name__), mock.patch.object(cmd_drain, "drain", side_effect=stop):
                if code:
                    self.assertEqual(code, self.command(io)[0])
                else:
                    self.assertRaises(stop, self.command, io)
                self.assertFalse(hasattr(io, "cleared"))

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

    def test_a_disk_that_fills_during_a_build_stops_nothing_and_builders_start_again_once_space_returns(self):
        io = FakeIo([issue(1)], cap=4)
        free, short_reads, seen, build = [20 * GB], [], {}, io.build

        def read():
            if free[0] < cmd_drain.DISK_FLOOR:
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

    def test_a_free_space_read_that_fails_counts_as_room(self):
        io = FakeIo([issue(1)])
        io.free_space = cmd_drain.Io(Path("/nonexistent"), "o/r").free_space
        with mock.patch.object(cmd_drain.shutil, "disk_usage", side_effect=OSError("gone")):
            DrainCase.run_drain(self, io)
        self.assertEqual(([1], False), (io.started, hasattr(io, "cleared")))

    def test_the_real_read_asks_for_the_disk_that_holds_the_worktrees_before_that_folder_exists(self):
        asked, folder = [], self.home / "repos" / "_worktrees"
        usage = lambda path: asked.append(path) or mock.Mock(free=7)
        with mock.patch.object(cmd_drain, "placement_config", return_value=mock.Mock(worktrees=folder)), mock.patch.object(cmd_drain.shutil, "disk_usage", usage):
            io = cmd_drain.Io(Path("/nonexistent"), "o/r")
            self.assertEqual(7, io.free_space())
            folder.mkdir(parents=True)
            io.free_space()
        self.assertEqual([self.home, folder], asked)

    def test_the_real_removals_are_the_daily_ones_and_clear_no_tool_cache(self):
        calls = []

        def removal(name):
            return lambda *args: calls.append((name, *args)) or [name]

        trees = self.home / "_worktrees"
        with mock.patch.object(maintain, "sweep_test_leftovers", removal("tests")), mock.patch.object(maintain, "sweep_bare_run_folders", removal("bare")), \
                mock.patch.object(maintain, "check_run_folders", removal("runs")), mock.patch.object(storage, "prune", removal("prune")), \
                mock.patch.object(storage.placement, "config", return_value=mock.Mock(worktrees=trees)), \
                mock.patch.object(storage.run_scope, "user_temp", return_value="/user-temp"), mock.patch.object(storage, "clear_tool_caches") as caches:
            self.assertEqual(["tests", "bare", "runs", "prune"], cmd_drain.Io(Path("/nonexistent"), "o/r").clear_leftovers())
        base = storage.run_scope.BASE
        self.assertEqual([("tests", True, ["/user-temp", base]), ("bare", True, [base]), ("runs", True), ("prune", True, self.home / "land", trees)], calls)
        caches.assert_not_called()


BROKEN = "FAIL: tests/test_machine.py"


class NotTheStorysFailure(unittest.TestCase):
    """#1481: a failure the base shares costs the story nothing, and its backstop covers what earlier drains spent."""

    def setUp(self):
        self.home = temp_dir(self)
        mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(self.home)}).start()
        self.notify = mock.patch.object(cmd_drain, "notify").start()
        self.addCleanup(mock.patch.stopall)
        for table in (cmd_drain.agent_loop.STORY_SIZE, cmd_drain.agent_loop.STORY_SLUG, cmd_drain.agent_loop.SPEND):
            mock.patch.dict(table).start()
        self.repo = temp_dir(self)
        scratch_repo(self.repo, branch="main")
        (self.repo / "scripts").mkdir(exist_ok=True)
        (self.repo / "scripts" / "validate.sh").write_text("exit 1\n")
        mock.patch.object(cmd_drain.agent_loop, "changes_risky", return_value=False).start()  # no landing branch to diff against
        self.io = cmd_drain.Io(self.repo, "o/r", runner=reads([]))

    def build(self, base):
        """Story 5's real build with each validation failing on BROKEN and the base check answering `base`. The output changes for three rounds and then repeats.
        Returns (outcome or error, models, base calls)."""
        models, calls, gates = [], [], iter("abcc")
        reply = {"code": 0, "text": "done", "tokens": 1, "session_id": ""}
        with mock.patch.object(cmd_drain.agent_loop.model, "run_cli", lambda *a, **k: models.append(k["model"]) or reply), \
                mock.patch.object(cmd_drain.agent_loop, "validate_code", lambda cwd: (1, f"gate {next(gates)}\n{BROKEN}\n")), \
                mock.patch.object(self.io, "base_failure", lambda fresh=False, story=0: calls.append(fresh) or base):
            try:
                out, _ = quiet(self.io.build, issue(5, "Size: S"), self.repo, "")
            except cmd_drain.BaseFails as exc:
                out = exc
        return out, models, calls

    def test_a_base_that_fails_the_same_way_stops_the_build_before_any_failure_counts(self):
        out, models, calls = self.build(BROKEN)
        self.assertIsInstance(out, cmd_drain.BaseFails)
        self.assertEqual((BROKEN, 1, [True]), (str(out), len(models), calls))  # one session, and the base was validated afresh

    def filing(self, line, output, issues=(), post=(0, '{"number": 9}', ""), cfg={"errorEpic": 3}):
        """Io.fix_story for a base failing on `line` with `output`. Returns (its result, what it printed, the title and body it posted, the queued cards)."""
        self.io.fixes, posted, self.io.base_output = {}, [], output
        (self.repo / "docs").mkdir(exist_ok=True)
        (self.repo / "docs" / "backlog-config.json").write_text(json.dumps({"repoOwner": "o", "repoName": "r", **cfg}))

        def gh(args):
            if "POST" in args:
                posted.extend(a.partition("=")[2] for a in args if a.startswith(("title=", "body=")))
                return subprocess.CompletedProcess(args, *post)
            return subprocess.CompletedProcess(args, 0, json.dumps({"permissions": {"push": True}, "state": "open"}), "")

        self.io.runner = gh
        queued = []
        with mock.patch.object(cmd_drain.cmd_dispatch.batch_project, "with_queue", lambda change: queued.extend(change([])[1])), \
                mock.patch.object(self.io, "send_cards"), mock.patch("log_action.backlog_setup.origin_owner_name", return_value=("o", "r")):
            number, out = quiet(self.io.fix_story, line, list(issues))
        return number, out, posted, [i["fields"] for job in queued for i in job["issues"]]

    def test_a_failing_base_files_one_ready_p0_story_with_the_line_and_the_fix_command(self):  # #1787
        number, _, (title, body), cards = self.filing(BROKEN, f"gate\nDocs are stale. Run `make docs`\n{BROKEN}\n")
        self.assertEqual((9, [{"status": "Ready", "priority": "P0", "size": "S"}], {9: BROKEN}), (number, cards, self.io.fixes))
        self.assertIn(BROKEN, title)
        for part in (BROKEN, "Run `make docs`", "Priority: P0. Size: S.", "Epic: #3"):
            self.assertIn(part, body)
        sys.path.insert(0, str(REPO_ROOT / "skills" / "backlog" / "scripts"))
        from check_story_format import check_body
        self.assertEqual([], check_body(body, files=False, blocker=True, fit=True, title=title, new=True))
        for carried in (issue(4, body), issue(4, f"seen: {BROKEN}")):
            self.assertEqual((None, "", [], []), self.filing(BROKEN, "", [carried]))
            self.assertEqual({4: BROKEN}, self.io.fixes)
        self.assertEqual(9, self.filing(BROKEN, "", [{**issue(4, BROKEN), "author_association": "NONE"}])[0])  # an outsider's story covers nothing
        with mock.patch.object(self.io, "base_failure", return_value=BROKEN) as base:
            self.io.blame(BROKEN, 9)  # the fix story's own failure counts, so it gets its fix rounds
            base.assert_not_called()
            self.assertRaises(cmd_drain.BaseFails, self.io.blame, BROKEN, 5)

    def test_the_filed_story_holds_no_home_folder_email_or_secret(self):  # #1787
        home, mail, key = "/Users/someone", "someone" + "@" + "mail.org", "gh" + "p_" + "a1" * 18
        line = f"FAIL: {home}/repo/check.py for {mail}"
        _, _, posted, _ = self.filing(line, f"Fix: python3 {Path.home()}/tool.py\nRun `login {key}`\n{line}\n")
        for private in (home, str(Path.home()), mail, key):
            self.assertNotIn(private, "\n".join(posted))
        self.assertIn("FAIL: ~/repo/check.py", posted[0])
        self.assertIn("Fix: python3 ~/tool.py", posted[1])

    def test_a_fix_story_that_cannot_be_filed_says_why(self):  # #1787
        for kwargs, why in (({"cfg": {}}, "names no errorEpic"), ({"post": (1, "", "HTTP 403")}, "GitHub did not create the issue: HTTP 403")):
            number, out, _, cards = self.filing(BROKEN, "", **kwargs)
            self.assertEqual((None, [], {}), (number, cards, self.io.fixes))
            self.assertIn("No fix story was filed for the failing base: ", out)
            self.assertIn(why, out)
        with mock.patch.object(cmd_drain.gh_budget, "refusal", lambda resource="": "GitHub is held"):
            _, out, posted, _ = self.filing(BROKEN, "")
        self.assertEqual(([], "No fix story was filed for the failing base: GitHub is held.\n"), (posted, out))

    def test_a_base_that_passes_or_fails_differently_counts_the_failure_and_steps_up(self):
        for base in ("", "FAIL: another gate"):
            out, models, calls = self.build(base)
            self.assertEqual((False, 4, 4), (out["done"], out["rounds"], len(calls)), base)
            self.assertNotEqual(models[0], models[-1], base)

    def timed(self, results, base=""):
        """Story 5's real build with its validations answering `results` in turn and the base check answering `base`.
        Returns (outcome or error, prompts, base calls, rerun lines)."""
        queue, prompts, calls = list(results), [], []
        reply = {"code": 0, "text": "done", "tokens": 1, "session_id": ""}
        with mock.patch.object(cmd_drain.agent_loop.model, "run_cli", lambda prompt, *a, **k: prompts.append(prompt) or reply), \
                mock.patch.object(cmd_drain.agent_loop, "validate_code", lambda cwd: queue.pop(0)), \
                mock.patch.object(self.io, "base_failure", lambda fresh=False, story=0: calls.append(fresh) or base), \
                mock.patch("builtins.print") as printed:
            try:
                out = self.io.build(issue(5, "Size: S"), self.repo, "")
            except cmd_drain.BaseFails as exc:
                out = exc
        self.assertEqual([], queue)
        said = [str(c.args[0]) for c in printed.call_args_list if c.args and "runs again" in str(c.args[0])]
        return out, prompts, calls, said

    RERUN = "#5: validation ran out of time and runs again."

    def test_a_timed_out_validation_that_passes_the_second_time_is_a_pass(self):  # #1708
        out, prompts, calls, said = self.timed([(124, "slow"), (0, "ok")])
        self.assertEqual((True, 1, [], [self.RERUN]), (out["done"], len(prompts), calls, said))

    def test_two_timeouts_compare_the_second_output_with_the_base(self):  # #1708
        out, prompts, calls, said = self.timed([(124, "first slow"), (124, "second slow")], base="second slow")
        self.assertIsInstance(out, cmd_drain.BaseFails)
        self.assertEqual(("second slow", 1, [True], [self.RERUN]), (str(out), len(prompts), calls, said))

    def test_a_failure_after_a_timeout_is_what_the_base_check_and_the_fix_session_read(self):  # #1708
        out, _, _, _ = self.timed([(124, "slow"), (1, BROKEN)], base=BROKEN)
        self.assertEqual(BROKEN, str(out))
        out, prompts, calls, said = self.timed([(124, "ran out"), (1, BROKEN), (0, "ok")])
        self.assertEqual((True, 2, [True], [self.RERUN]), (out["done"], len(prompts), calls, said))
        self.assertIn(BROKEN, prompts[1])
        self.assertNotIn("ran out", prompts[1])

    def test_any_other_failure_does_not_run_again(self):  # #1708
        for code in (1, 2):
            out, prompts, calls, said = self.timed([(code, BROKEN), (0, "ok")])  # one run for each of the two rounds
            self.assertEqual((True, 2, [True], []), (out["done"], len(prompts), calls, said), code)

    def test_the_story_is_held_with_the_reason_and_is_neither_restarted_nor_blocked(self):
        io = FakeIo([issue(1), issue(2)], cap=1)
        real = io.build
        def build(i, wt, note):
            if i["number"] == 1:
                io.started.append(1)
                raise cmd_drain.BaseFails(BROKEN)
            return real(i, wt, note)
        io.build = build
        st = state()
        quiet(cmd_drain.drain, io, st, sleep=lambda s: None)
        quiet(cmd_drain.drain, io, st, sleep=lambda s: None)  # a second pass of the same run does not take the held story again
        self.assertEqual(([1, 2], [2], [], [1], 0), (io.started, io.closed, st["blocked"], io.kept, st["restarts"][1]))
        self.assertEqual([1], [n for n, _ in io.comments])
        self.notify.assert_not_called()
        self.assertEqual([False, True], io.fresh_checks[:2])  # the held story has the base validated again before the next pick
        self.assertIn("base branch fails validation with the same failing line", io.comments[0][1])
        self.assertIn(BROKEN, io.comments[0][1])

    def test_a_landing_that_fails_like_the_base_holds_the_story_with_no_fix_round(self):
        io = FakeIo([issue(1)], cap=1)
        io.land = mock.Mock(side_effect=cmd_drain.BaseFails(BROKEN))
        st = state()
        quiet(cmd_drain.drain, io, st, sleep=lambda s: None)
        self.assertEqual(([1], [], [1], [1]), (io.started, st["blocked"], io.kept, io.released))
        self.assertIn(BROKEN, io.comments[0][1])
        self.notify.assert_not_called()

    def test_the_runs_last_message_counts_a_story_the_base_held_as_one_that_tries_again(self):
        io = FakeIo([issue(1)], cap=1)
        io.land = mock.Mock(side_effect=cmd_drain.BaseFails(BROKEN))
        io.red = ["", BROKEN]  # the base passes at the pick and fails once the story is held
        with mock.patch.object(cmd_drain, "resolve_repo", return_value=self.repo), mock.patch.object(cmd_drain, "slug_of", return_value="o/r"), \
                mock.patch.object(cmd_drain.cmd_dispatch, "is_engine", return_value=False):
            quiet(cmd_drain.command_drain, ["r", "--foreground"], io_factory=lambda *a, **k: io, sleep=lambda s: None)
        self.assertEqual(mock.call("Done: 0 stories landed. 1 will try again."), self.notify.call_args)
        self.assertEqual([BROKEN], io.asked_fix)  # with no other story to pick, the base is still checked and its fix story asked for (#1787)

    def test_a_failed_landing_compares_the_validations_last_line_and_not_lands_own(self):
        log = self.home / "land-r-5.log"
        log.write_text(f"gate\n{BROKEN}\n--- validate failed, rerun\ngate\n{BROKEN}\n--- validate failed, rerun\nRESULT validate-failed\n")
        ran = subprocess.CompletedProcess([], 1, f"RESULT validate-failed (log: {log})\n", "")
        with mock.patch.object(cmd_drain.agent_loop, "log_stage"), mock.patch.object(cmd_drain.subprocess, "run", return_value=ran):
            with mock.patch.object(self.io, "base_failure", return_value=BROKEN), self.assertRaises(cmd_drain.BaseFails):
                self.io.land(Path("/wt/5"), 5)
            with mock.patch.object(self.io, "base_failure", return_value=""):
                self.assertFalse(self.io.land(Path("/wt/5"), 5)[0])

    def real(self, script):
        """A worktree whose validation is `script`, committed on main, with the repo as its own origin."""
        repo = temp_dir(self)
        scratch_repo(repo, branch="main")
        (repo / "scripts").mkdir(exist_ok=True)
        (repo / "scripts" / "validate.sh").write_text(script)
        git(repo, "add", "-A")
        git(repo, "commit", "-qm", "validation", "--no-verify")
        git(repo, "remote", "add", "origin", str(repo))
        return repo

    def gates(self, failed, nap=0, ran=10):
        """A validation on the real gate runner: a smoke gate naming `failed`, then a slower or faster gate that passes and prints after it."""
        summary = f"  Ran {ran} tests across 2 modules, 1 failed: {failed}"
        smoke = f"sleep {nap}; echo '{summary}'; echo '=== validate: python smoke tests FAILED ==='; exit 1"
        runner = REPO_ROOT / "scripts" / "lib" / "validate_gates.py"
        return f'exec "{sys.executable}" -B "{runner}" "smoke={smoke}" "limits=echo limits ok"\n'

    def verdicts(self, base, story):
        """Whether the build's check and a failed landing each blame the base, with both validations really run."""
        self.io = cmd_drain.Io(self.real(base), "o/r")
        wt, log = self.real(story), self.home / "land-r-5.log"
        with mock.patch.object(cmd_drain, "placement_config", return_value=mock.Mock(worktrees=temp_dir(self))):
            passed, tail = cmd_drain.agent_loop.validate(wt)
            with open(log, "w", encoding="utf-8") as fh:
                self.assertEqual((False, False), (passed, cmd_drain.cmd_land._validates(wt, fh)))
                fh.write("RESULT validate-failed\n")
            found = []
            ran = subprocess.CompletedProcess([], 1, f"RESULT validate-failed (log: {log})\n", "")
            real_run = subprocess.run
            def run(command, *a, **k):
                return ran if "land" in command else real_run(command, *a, **k)
            with mock.patch.object(cmd_drain.agent_loop, "log_stage"), mock.patch.object(cmd_drain.subprocess, "run", run):
                for check in (lambda: self.io.blame(tail), lambda: self.io.land(wt, 5)):
                    try:
                        check()
                        found.append(False)
                    except cmd_drain.BaseFails:
                        found.append(True)
        return found

    def test_two_real_gate_runs_of_one_failure_match_whatever_their_timings_and_test_counts(self):
        self.assertEqual([True, True], self.verdicts(self.gates("test_machine"), self.gates("test_machine#2", nap=0.2, ran=12)))

    def test_two_real_gate_runs_that_fail_different_modules_do_not_match(self):
        self.assertEqual([False, False], self.verdicts(self.gates("test_machine"), self.gates("test_story")))

    def test_a_validation_that_writes_to_both_streams_matches_on_the_build_and_the_landing(self):
        script = "echo 'FAIL: tests/test_machine.py' >&2\necho gate done\nexit 1\n"
        self.assertEqual([True, True], self.verdicts(script, script + "# the story's copy\n"))

    def test_a_fresh_base_check_validates_a_tree_that_has_a_recorded_pass(self):
        with mock.patch.object(cmd_drain.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "", "")), \
                mock.patch.object(cmd_drain, "placement_config", return_value=mock.Mock(worktrees=temp_dir(self))), \
                mock.patch.object(cmd_drain.cmd_land, "prepare_worktree"), \
                mock.patch.object(cmd_drain.validated, "is_validated", return_value=True), mock.patch.object(cmd_drain.validated, "working_tree", return_value="t"), \
                mock.patch.object(cmd_drain.agent_loop, "validation_command", return_value=["true"]), \
                mock.patch.object(cmd_drain.agent_loop, "validate_code", return_value=(1, f"gate\n{BROKEN}")):
            self.assertEqual(("", BROKEN), (self.io.base_failure(), self.io.base_failure(fresh=True)))

    def checked(self, script, tests=""):
        """(the base check's line, what it printed) for a real validation `script` beside a test module holding `tests`."""
        repo = self.real(script)
        (repo / "test_x.py").write_text("import unittest\n\n\nclass T(unittest.TestCase):\n" + (tests or "    pass\n"))
        git(repo, "add", "-A")
        git(repo, "commit", "-qm", "tests", "--no-verify")
        self.io = cmd_drain.Io(repo, "o/r")
        with mock.patch.object(cmd_drain, "placement_config", return_value=mock.Mock(worktrees=temp_dir(self))):
            return quiet(self.io.base_failure)

    PRINTS = "    def test_passes(self):\n        print('FAIL: printed on purpose')\n"
    UNITTEST = f'"{sys.executable}" -B -m unittest test_x\n'

    def test_an_errored_or_failed_test_is_named_and_a_passing_tests_printed_fail_line_is_not(self):
        """#1602: stdout is flushed after unittest's summary, so the printed line is the output's last one that says FAIL."""
        tests = self.PRINTS + "    def test_errors(self):\n        raise ValueError\n    def test_wrong(self):\n        self.fail()\n"
        line, _ = self.checked(self.UNITTEST, tests)
        self.assertRegex(line, r"^ERROR: test_errors \(test_x\.T[\w.]*\), FAIL: test_wrong \(test_x\.T[\w.]*\)$")

    def test_a_named_test_is_found_when_the_kept_tail_has_lost_its_heading(self):
        script = self.UNITTEST.strip() + "; seq 200; echo 'FAIL: printed on purpose'; exit 1\n"
        line, _ = self.checked(script, "    def test_errors(self):\n        raise ValueError\n")
        self.assertIn("ERROR: test_errors", line)

    def test_a_landing_log_is_compared_by_the_tests_its_last_run_names(self):
        heading = "=" * 70 + "\nERROR: {} (test_x.T)\n"
        log = f"{heading.format('test_first')}--- validate failed, rerun\n{heading.format('test_last')}--- validate failed, rerun\nRESULT validate-failed\n"
        self.assertEqual("ERROR: test_last (test_x.T)", cmd_drain.failing_line(cmd_drain.agent_loop.gate_tail(log)))

    def test_a_step_that_fails_without_unittest_is_named_by_its_failure_line(self):
        script = self.UNITTEST + "echo 'docs check FAILED'\nexit 1\n"
        line, _ = self.checked(script, self.PRINTS)
        self.assertEqual("docs check FAILED", line)

    def test_a_failed_base_check_saves_the_whole_output_to_the_file_its_line_names(self):
        line, said = self.checked("echo first line; seq 200; echo 'gate FAILED'; exit 1\n")
        saved = Path(re.search(r"Base validation failed in \d+s: gate FAILED \(whole output: (.+)\)", said)[1])
        self.assertEqual(self.home / "logs", saved.parent)
        self.assertEqual(["first line", *map(str, range(1, 201)), "gate FAILED"], saved.read_text().splitlines())

    def test_a_new_drain_starts_a_storys_backstop_from_what_the_run_log_says_it_spent(self):
        rows = [{"story": "story-5", "round": 1, "cost_usd": 11.50, "slug": "o/r"}, {"story": "story-5-review", "round": 1, "cost_usd": 0.20, "slug": "o/r"},
                {"story": "story-5", "round": 2, "cost_usd": 0.10},  # a row from before rows named their repo
                {"story": "story-5", "round": 3, "cost_usd": None, "slug": "o/r"}, {"story": "story-5-review", "round": 1, "cost_usd": 9.0, "slug": "o/r", "reader_failed": True},
                {"story": "story-5", "round": 1, "cost_usd": 9.0, "slug": "o/other"},
                {"story": "story-51", "round": 1, "cost_usd": 9.0, "slug": "o/r"}]
        (self.home / "run-log.jsonl.1").write_text(json.dumps(rows[0]) + "\n")
        (self.home / "run-log.jsonl").write_text("not json\n" + "".join(json.dumps(r) + "\n" for r in rows[1:]))
        self.io.claim(5, "S")
        self.assertAlmostEqual(11.80, cmd_drain.agent_loop.SPEND["story-5"])
        sessions = []
        reply = {"code": 0, "text": "done", "tokens": 1, "session_id": "", "cost_usd": 0.25}
        with mock.patch.object(cmd_drain.agent_loop.model, "run_cli", lambda *a, **k: sessions.append(1) or reply), \
                mock.patch.object(cmd_drain.agent_loop, "validate_code", return_value=(1, "own failure")), mock.patch.object(self.io, "base_failure", return_value=""):
            out, _ = quiet(self.io.build, issue(5, "Size: S", size="S"), self.repo, "")
        self.assertEqual((True, 1), (out["capped"], len(sessions)))  # $11.80 is under $12.00, and one round takes it past
        self.assertIn("$12.05 (API-price equivalent, not billed) reached the backstop of $12.00", out["reason"])
        self.io.claim(5, "S")  # the next drain reads the row that round wrote
        self.assertAlmostEqual(12.05, cmd_drain.agent_loop.SPEND["story-5"])


class CurrentBase(unittest.TestCase):
    """#1689: the runner validates a story on the landing branch as it is now, so the landing reuses the pass."""

    def setUp(self):
        patcher = mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(temp_dir(self))})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.origin = scratch_repo(temp_dir(self), bare=True, branch="main")
        self.repo = scratch_repo(temp_dir(self), branch="main")
        git(self.repo, "remote", "add", "origin", str(self.origin))
        self.commit(self.repo, "scripts/validate.sh", "exit 0\n", "base")
        git(self.repo, "push", "-q", "origin", "main")
        self.wt = temp_dir(self) / "wt"
        git(self.repo, "worktree", "add", "-q", "-b", "story/7", str(self.wt), "origin/main")
        self.commit(self.wt, "story.txt", "story\n", "work (#7)")
        self.io = cmd_drain.Io(self.repo, "o/r", runner=reads([]))

    def commit(self, repo, path, text, subject):
        (repo / path).parent.mkdir(parents=True, exist_ok=True)
        (repo / path).write_text(text)
        git(repo, "add", path)
        git(repo, "commit", "-qm", subject)

    def move_base(self, path="other.txt", text="other\n"):
        """Another story lands on origin's main, and no checkout here has fetched it."""
        other = temp_dir(self) / "other"
        git(self.repo, "clone", "-q", str(self.origin), str(other))
        git(other, "config", "user.email", "test@example.invalid")
        git(other, "config", "user.name", "Test")
        self.commit(other, path, text, "another (#8)")
        git(other, "push", "-q", "origin", "main")
        return self.head(other)

    def head(self, repo=None):
        return git(repo or self.wt, "rev-parse", "HEAD").stdout.strip()

    def check(self):
        """What the check that `build` hands the loop returns for the worktree, with the real validation."""
        with mock.patch.object(cmd_drain.agent_loop, "run_loop", return_value={"done": True}) as loop:
            self.io.build(issue(7, "Size: S"), self.wt, "")
        return quiet(loop.call_args.kwargs["check"], str(self.wt))[0]

    def land(self):
        """(result word, validations run, log) of the real landing of the worktree."""
        log = temp_dir(self) / "land.log"
        with open(log, "w", encoding="utf-8") as fh, mock.patch.object(cmd_drain.cmd_land, "story_body", return_value="Files area: story.txt"), \
                mock.patch.object(cmd_drain.cmd_land, "_validates", wraps=cmd_drain.cmd_land._validates) as runs:
            word, _ = cmd_drain.cmd_land.land(self.wt, "7", fh)
        return word, runs.call_count, log.read_text()

    def test_a_base_that_moved_during_the_build_is_fetched_and_validated_and_the_landing_reuses_the_pass(self):
        moved = self.move_base()
        self.commit(self.wt, "more.txt", "more\n", "more (#7)")
        (self.wt / "scripts" / "validate.sh").write_text("test -f other.txt && test -f story.txt\n")
        git(self.wt, "commit", "-qam", "gate (#7)")
        self.assertTrue(self.check()[0])
        self.assertEqual(moved, git(self.wt, "rev-parse", "HEAD~3").stdout.strip())  # the three commits sit on the fetched base
        word, runs, log = self.land()
        self.assertEqual(("pushed", 0), (word, runs))
        self.assertIn("land reuses that record", log)

    def test_a_base_that_moves_after_the_validation_began_is_validated_again_by_the_landing(self):
        self.assertTrue(self.check()[0])
        self.move_base()
        self.assertEqual(("pushed", 1), self.land()[:2])

    def test_a_merge_commit_keeps_its_resolution_through_the_rebase(self):
        self.move_base("story.txt", "theirs\n")
        git(self.wt, "fetch", "-q", "origin")
        git(self.wt, "merge", "-q", "origin/main", check=False)
        (self.wt / "story.txt").write_text("resolved\n")
        git(self.wt, "commit", "-qam", "merge")
        moved = self.move_base()
        self.assertTrue(self.check()[0])
        self.assertEqual((moved, "resolved\n"), (git(self.wt, "rev-parse", "HEAD~1").stdout.strip(), (self.wt / "story.txt").read_text()))
        self.assertEqual(("pushed", 0), self.land()[:2])

    def conflicts(self):
        """The check fails with no validation run, names story.txt and says to merge, and changes neither the branch nor the files."""
        before = self.head(), git(self.wt, "status", "--porcelain").stdout
        with mock.patch.object(cmd_drain.agent_loop, "validate_code") as validations, mock.patch.object(self.io, "blame") as blamed:
            passed, tail = self.check()
        self.assertEqual((False, 0, 0), (passed, validations.call_count, blamed.call_count))
        self.assertIn("story.txt", tail.splitlines())
        self.assertIn("git merge origin/main", tail)
        self.assertIn("(#7)", tail)
        self.assertEqual(before, (self.head(), git(self.wt, "status", "--porcelain").stdout))

    def build(self, fix, cost=0.0):
        """(outcome, builder prompts, reader prompts, validations run before each builder round) of a real build whose first round meets a base that
        conflicts and whose later rounds run `fix`."""
        self.move_base("story.txt", "theirs\n")
        prompts, reads_, before = [], [], []

        def run(prompt, cwd, **kw):
            if kw["session"].endswith("-review"):
                reads_.append(prompt)
            else:
                before.append(validations.call_count)
                prompts.append(prompt)
                if len(prompts) > 1:
                    fix()
                else:
                    self.commit(self.wt, "more.txt", "more\n", "more (#7)")
            return {"code": 0, "text": "PASS", "tokens": 1, "session_id": "c1", "cost_usd": cost}

        story = issue(7, "Size: M\nFiles area: story.txt, more.txt")
        with mock.patch.object(cmd_drain.agent_loop.model, "run_cli", run), mock.patch.object(cmd_drain.agent_loop, "start_size", return_value=None), \
                mock.patch.object(cmd_drain.agent_loop, "validate_code", wraps=cmd_drain.agent_loop.validate_code) as validations, \
                mock.patch.dict(cmd_drain.agent_loop.SPEND, clear=True), mock.patch.object(cmd_drain.cmd_land, "story_body", return_value=story["body"]):
            out, _ = quiet(self.io.build, story, self.wt, "")
        return out, prompts, reads_, before

    def test_a_builder_that_brings_the_landing_branch_in_is_validated_and_read(self):  # #1715
        def merge():
            git(self.wt, "merge", "-q", "origin/main", check=False)
            self.commit(self.wt, "story.txt", "resolved\n", "merge (#7)")

        out, prompts, reads_, before = self.build(merge)
        self.assertEqual(([0, 0], 1), (before, len(reads_)))  # the conflicting round ran no validation and no reader
        self.assertIn("story.txt\nMerge the landing branch in with `git merge origin/main`", prompts[1])
        self.assertEqual((True, set()), (out["done"], self.io.saved))
        self.assertEqual(("pushed", 0), self.land()[:2])

    def test_a_story_that_still_conflicts_after_a_fix_round_waits_in_backlog_and_names_the_files(self):  # #1715
        out, prompts, reads_, _ = self.build(lambda: self.commit(self.wt, "more.txt", "again\n", "again (#7)"))
        self.assertEqual((True, 2, [], {7}), (out["stuck"], len(prompts), reads_, self.io.saved))
        self.assertTrue(out["reason"].startswith(f"{cmd_drain.CONFLICTED} origin/main in: story.txt. Stuck:"), out["reason"])
        said = ("Parked.\n\nSize XL is too large for one builder session.", f"Drain stopped: {out['reason']}")
        self.assertEqual("", cmd_drain.Io(self.repo, "o/r", runner=reads([{"body": body, "author_association": "OWNER"} for body in said])).parked_for(7))

    def test_a_story_capped_on_a_conflict_waits_in_backlog_and_names_the_files(self):  # #1715
        with mock.patch.object(cmd_drain.agent_loop, "BACKSTOP", 1.0):
            out, prompts, _, _ = self.build(lambda: None, cost=2.0)
        self.assertEqual((True, 1, {7}), (out["capped"], len(prompts), self.io.saved))
        self.assertTrue(out["reason"].startswith(f"{cmd_drain.CONFLICTED} origin/main in: story.txt. Spend"), out["reason"])

    def left_as_it_was(self):
        """The check validates the branch and the files it found, and changes neither."""
        def found():
            return self.head(), git(self.wt, "status", "--porcelain", "--branch").stdout.splitlines()[1:], (self.wt / "story.txt").read_text()
        before = found()
        self.assertTrue(self.check()[0])
        self.assertEqual(before, found())
        self.assertIsNotNone(cmd_drain.validated.recorded_pass(cmd_drain.validated.working_tree(self.wt)))

    def test_a_failed_fetch_leaves_the_branch_as_it_was(self):
        self.move_base("story.txt", "theirs\n")
        git(self.repo, "fetch", "-q", "origin")  # the ref is ahead, so only the fetch's failure holds the rebase back
        git(self.repo, "remote", "set-url", "origin", str(self.origin / "gone"))
        self.left_as_it_was()

    def test_a_conflicting_rebase_is_aborted_and_the_landing_decides(self):
        self.move_base("story.txt", "theirs\n")
        self.conflicts()
        self.assertEqual("story/7", git(self.wt, "branch", "--show-current").stdout.strip())
        self.assertEqual("rebase-conflict", self.land()[0])
        _, note = quiet(cmd_drain.cmd_land.resume_worktree, self.repo, self.wt, "7", "origin/main")[0]
        self.assertIn("git merge origin/main", note)

    def test_a_rebase_that_fails_between_branches_that_merge_clean_is_validated(self):  # #1715
        self.move_base("passing.txt", "theirs\n")
        self.commit(self.wt, "passing.txt", "mine\n", "add (#7)")
        git(self.wt, "rm", "-q", "passing.txt")
        git(self.wt, "commit", "-qm", "drop (#7)")
        self.left_as_it_was()

    def test_a_squashed_merge_that_conflicts_gets_the_branchs_own_commits_back(self):
        self.move_base("side.txt", "side\n")
        git(self.wt, "fetch", "-q", "origin")
        git(self.wt, "merge", "-q", "--no-edit", "origin/main")
        self.move_base("story.txt", "theirs\n")
        self.conflicts()

    def test_uncommitted_changes_stay_and_are_validated(self):
        self.move_base("story.txt", "theirs\n")
        for path in ("story.txt", "new.txt"):  # an edited tracked file, then an untracked one
            (self.wt / path).write_text("uncommitted\n")
            self.left_as_it_was()
            self.assertEqual("uncommitted\n", (self.wt / path).read_text())
            git(self.wt, "checkout", "-q", "story.txt")

    def test_an_unfinished_rebase_is_not_aborted(self):
        self.move_base("story.txt", "theirs\n")
        git(self.wt, "checkout", "-q", "--detach")
        self.left_as_it_was()
        self.assertEqual("", git(self.wt, "branch", "--show-current").stdout.strip())

    def test_the_weakened_test_check_and_the_reader_judge_the_storys_own_diff(self):
        self.move_base("tests/test_a.py", TWO_TESTS)
        seen = {}

        def run(prompt, cwd, **kw):
            if kw["session"].endswith("-review"):
                seen["prompt"] = prompt
            else:
                self.commit(self.wt, "more.txt", "the story's line\n", "more (#7)")
            return {"code": 0, "text": "PASS", "tokens": 1, "session_id": "c1"}

        story = issue(7, "Size: M\nFiles area: story.txt, more.txt")
        with mock.patch.object(cmd_drain.agent_loop.model, "run_cli", run), mock.patch.object(cmd_drain.agent_loop, "start_size", return_value=None), \
                mock.patch.object(cmd_drain.cmd_land, "story_body", return_value=story["body"]):
            out, _ = quiet(self.io.build, story, self.wt, "")
        self.assertEqual((True, True), (out["done"], (self.wt / "tests" / "test_a.py").is_file()))
        self.assertIn("the story's line", seen["prompt"])
        self.assertNotIn("def test_two", seen["prompt"])

    def test_a_rebased_story_that_fails_as_the_base_does_is_held(self):
        self.move_base("scripts/validate.sh", "echo 'FAIL: tests/test_machine.py'; exit 1\n")
        with mock.patch.object(cmd_drain, "placement_config", return_value=mock.Mock(worktrees=temp_dir(self))), self.assertRaises(cmd_drain.BaseFails):
            self.check()


class BackstopReason(unittest.TestCase):
    """#1527: the story comment and watch show the backstop's reason with its API-price label."""

    def test_the_comment_and_the_watch_line_name_the_api_price_equivalent(self):
        mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(temp_dir(self))}).start()
        mock.patch.dict(cmd_drain.agent_loop.SPEND, {"story-1": 12.10}).start()
        self.addCleanup(mock.patch.stopall)
        capped, _ = quiet(cmd_drain.agent_loop.run_loop, "do it", temp_dir(self), "story-1", run=lambda *a, **k: self.fail("a capped story started a round"))
        io = FakeIo([issue(1)], builds={1: [capped]})
        quiet(cmd_drain.drain, io, state(), sleep=lambda s: None)
        reason = "Spend $12.10 (API-price equivalent, not billed) reached the backstop of $12.00, so no further round starts."
        self.assertEqual([(1, f"Drain stopped: {reason}")], io.comments)
        cmd_drain.Io(temp_dir(self), "o/r").stopped(1, io.comments[0][1])  # the drain logs the comment as the stopped row's reason (#1318)
        row = json.loads(cmd_drain.agent_loop.run_log_lines()[-1])
        self.assertIn(f"stopped (Drain stopped: {reason})", cmd_status.watch_line(row, [row]))


class Remembering(FakeIo):
    newly_gated = cmd_drain.Io.newly_gated


class UsageLimitStop(unittest.TestCase):
    """#1677: a drain that met a usage limit keeps the latest reset, logs it on its run-end row and tells the owner it stopped."""

    EARLY = "Claude AI usage limit reached|1796000000"
    LATE = "Claude AI usage limit reached|1796500000"

    def setUp(self):
        self.home = temp_dir(self)
        mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(self.home)}).start()
        os.environ.pop(cmd_drain.END_ENV, None)
        mock.patch("lib.cmd_status.write_digest").start()
        mock.patch.object(cmd_drain, "resolve_repo", return_value=Path("/x/r")).start()
        mock.patch.object(cmd_drain, "slug_of", return_value="o/r").start()
        mock.patch.object(cmd_drain.local_config, "zone", return_value=ZoneInfo("America/New_York")).start()
        self.notify = mock.patch.object(cmd_drain, "notify").start()
        self.addCleanup(mock.patch.stopall)

    def run_end(self, *messages):
        """One drain whose stories build side by side and each meet one of `messages`. Returns (its run-end row, its FakeIo)."""
        builds = {n: [{"done": False, "reason": "Claude usage limit reached: x", **agent_loop.usage_limit({"code": 1, "text": text})}]
                  for n, text in enumerate(messages, 1)}
        io = Held([issue(n) for n in builds], cap=len(builds), builds=builds)
        with mock.patch.object(cmd_drain, "wait", lambda *a, **k: io.gate.set() or wait(*a, **k)):
            quiet(cmd_drain.command_drain, ["r", "--foreground"], lambda repo, slug, parallel=None: io)
        rows = [json.loads(l) for l in (self.home / "run-log.jsonl").read_text().splitlines()]
        return rows[-1], io

    def texts(self):
        return [c.args[0] for c in self.notify.call_args_list]

    def test_the_later_of_two_resets_is_kept_in_either_order(self):
        for messages in ((self.EARLY, self.LATE), (self.LATE, self.EARLY)):
            with self.subTest(messages=messages):
                row, io = self.run_end(*messages)
                self.assertEqual(("run-end", True, 1796500000, 0), (row["stage"], row["usage_limit"], row["reset"], row["stopped"]))
                self.assertIn("usage limit", row["reason"])
                self.assertEqual(([1, 2], [1, 2]), (sorted(io.kept), sorted(io.released)))

    def test_the_state_holds_the_reset_and_no_new_builder_starts(self):
        limit = {"done": False, "reason": "limit", **agent_loop.usage_limit({"code": 1, "text": self.EARLY})}
        io, st = FakeIo([issue(1), issue(2)], cap=1, builds={1: [limit]}), state()
        quiet(cmd_drain.drain, io, st, sleep=lambda s: None)
        self.assertEqual((1796000000, [1], [], 1), (st["reset"], io.started, st["blocked"], st["sessions"]))

    def test_the_owner_is_told_the_drain_stopped_and_when_it_resets_with_no_restart_promised(self):
        self.run_end(self.EARLY)
        stamp = datetime.fromtimestamp(1796000000, ZoneInfo("America/New_York"))
        stopped = f"Drain stopped at the Claude usage limit, which resets {stamp:%b %-d at %-I:%M %p %Z}."
        self.assertEqual([stopped, f"{stopped} 0 stories landed."], self.texts())

    def test_a_limit_with_no_readable_reset_marks_the_row_and_names_none(self):
        row, _ = self.run_end("You've hit your session limit · resets 3pm")
        self.assertTrue(row["usage_limit"])
        self.assertNotIn("reset", row)
        self.assertEqual(["Drain stopped at the Claude usage limit.", "Drain stopped at the Claude usage limit. 0 stories landed."], self.texts())

    def test_a_run_that_met_no_limit_marks_none(self):
        io = FakeIo([issue(1)])
        quiet(cmd_drain.command_drain, ["r", "--foreground"], lambda repo, slug, parallel=None: io)
        row = json.loads((self.home / "run-log.jsonl").read_text().splitlines()[-1])
        self.assertEqual(set(), {"usage_limit", "reset"} & row.keys())

    def test_a_crash_after_another_session_met_the_limit_restarts_nothing_and_counts_no_failure(self):
        io, st = FakeIo([issue(1)], builds={1: [{"done": False, "reason": "claude exited 1"}]}), {**state(), "limited": [9]}
        io.save_work = lambda wt, n: self.fail("the story did not stop for itself")
        self.assertEqual((False, 10), cmd_drain.work_story(io, issue(1), st))
        self.assertEqual(([1], [1], [9, 1]), (io.started, io.kept, st["limited"]))
        self.assertIn("usage limit reached in another session, so the builder was not restarted", io.comments[0][1])
        self.assertEqual([], self.texts())


class OwnerNotice(unittest.TestCase):
    """#1496, #1950: one notification per owner-gated story, its title, across drain restarts."""

    def setUp(self):
        mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(temp_dir(self))}).start()
        self.notify = mock.patch.object(cmd_drain, "notify").start()
        self.addCleanup(mock.patch.stopall)

    def run_over(self, *issues):
        """One new drain over `issues`, as a restart makes. Returns (its needs-you texts, its log)."""
        self.notify.reset_mock()
        _, out, _ = DrainCase.run_drain(self, Remembering(issues))
        return [c.args[0] for c in self.notify.call_args_list], out

    def test_a_restarted_drain_logs_the_skip_and_sends_no_second_notification(self):
        gated = issue(1309, labels=["owner-action"])
        self.assertEqual(["Story 1309"], self.run_over(gated)[0])
        told, out = self.run_over(gated)
        self.assertEqual(([], 1), (told, out.count("Skipped #1309: it is owner-gated")))

    def test_a_story_that_newly_waits_on_the_owner_is_named_once(self):
        self.assertEqual([], self.run_over(issue(1))[0])
        self.assertEqual(["Story 1"], self.run_over(issue(1, labels=["owner-action"]))[0])

    def test_a_gate_that_is_cleared_and_returns_is_told_again(self):
        gated = issue(1, labels=["owner-action"])
        self.run_over(gated)
        self.assertEqual([], self.run_over(issue(1))[0])
        self.assertEqual(1, len(self.run_over(gated)[0]))

    def test_each_repo_remembers_its_own_stories(self):
        gated = [issue(1, labels=["owner-action"])]
        first, second = Remembering([]), Remembering([])
        second.slug = "o/other"
        self.assertEqual(([1], [1], [], []), tuple(io.newly_gated(gated) for io in (first, second, first, second)))


def closes_two_blocks_one(io, st, sleep=None):
    """A fake drain run: it closes stories 1 and 2 and blocks story 3."""
    st["closed"] += [1, 2]
    st["blocked"].append(3)
    return 0


class DetachedRun(unittest.TestCase):
    """#1276: a drain starts as its own process, logs how it ended and can be watched."""

    def setUp(self):
        home = temp_dir(self)
        patch = mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(home)})
        patch.start()
        self.addCleanup(patch.stop)
        self.home = home
        self.digest = mock.patch("lib.cmd_status.write_digest").start()
        self.addCleanup(mock.patch.stopall)
        for target, value in (("resolve_repo", Path("/x/r")), ("backlog_config", {"repoOwner": "o", "repoName": "r"})):
            p = mock.patch.object(cmd_drain, target, return_value=value)
            p.start()
            self.addCleanup(p.stop)
        p = mock.patch.object(cmd_drain.cmd_dispatch, "origin_slug", return_value="o/r")
        p.start()
        self.addCleanup(p.stop)

    def rows(self):
        return [json.loads(l) for l in (self.home / "run-log.jsonl").read_text().splitlines()]

    def test_a_drain_starts_in_its_own_session_with_a_log_and_returns(self):
        spawned = []
        code, out = quiet(cmd_drain.command_drain, ["r", "--parallel", "2"], spawn=lambda cmd, **kw: spawned.append((cmd, kw)))
        cmd, kw = spawned[0]
        self.assertEqual(0, code)
        self.assertTrue(kw["start_new_session"])
        self.assertEqual(["drain", "r", "--parallel", "2", "--foreground"], cmd[-5:])
        self.assertEqual("-u", cmd[1])  # unbuffered, so a skip line is in the log before the run ends (#1510)
        self.assertTrue((self.home / "logs" / "drain-r.log").is_file())
        self.assertIn("olivercode watch r", out)
        self.assertEqual(1, out.count("\n"))

    def test_the_run_end_row_counts_the_stories_landed_and_stopped_and_status_shows_it_with_its_time(self):
        with mock.patch.object(cmd_drain, "drain", side_effect=closes_two_blocks_one):
            quiet(cmd_drain.command_drain, ["r", "--foreground"], lambda repo, slug, parallel=None: FakeIo([]))
        end = self.rows()[-1]
        self.assertEqual(("run-end", 2, 1), (end["stage"], end["landed"], end["stopped"]))
        lines = cmd_status.activity(time.time(), {}, self.rows(), False, 0, "")
        self.assertRegex(lines[2], r"^Last run of o/r ended \d{4}-\d\d-\d\d \d\d:\d\d (EST|EDT): 2 stories landed, 1 stopped\.$")
        self.assertNotIn("reason", end)
        with mock.patch.object(cmd_drain.run_scope, "_stopped", False), mock.patch.object(cmd_drain, "drain", side_effect=lambda io, st, sleep=None: st["closed"].append(1) or (_ for _ in ()).throw(KeyboardInterrupt)):
            quiet(cmd_drain.command_drain, ["r", "--foreground"], lambda repo, slug, parallel=None: FakeIo([]), exit_now=lambda code: None)  # a stop after one landing (#1875)
        self.assertEqual((1, "The run was interrupted."), (self.rows()[-1]["landed"], self.rows()[-1]["reason"]))
        with mock.patch.object(cmd_drain, "drain", side_effect=RuntimeError("boom")), self.assertRaises(RuntimeError):
            quiet(cmd_drain.command_drain, ["r", "--foreground"], lambda repo, slug, parallel=None: FakeIo([]))
        self.assertEqual("The run crashed.", self.rows()[-1]["reason"])
        for held, why in (({"base": {4: "FAIL: x"}}, "Stories wait because the base branch fails validation: FAIL: x."),
                          ({"red": "CI run u failed"}, "Routine stories wait because staging fails validation: CI run u failed.")):
            with mock.patch.object(cmd_drain, "drain", side_effect=lambda io, st, sleep=None: st.update(held) or 0):
                quiet(cmd_drain.command_drain, ["r", "--foreground"], lambda repo, slug, parallel=None: FakeIo([]))
            self.assertEqual(why, self.rows()[-1]["reason"])

    def test_a_run_end_rewrites_the_status_digest_for_the_repo_and_a_failed_write_still_ends_the_run(self):
        with mock.patch.object(cmd_drain, "drain", return_value=0):
            quiet(cmd_drain.command_drain, ["r", "--foreground"], lambda repo, slug, parallel=None: FakeIo([]))
        self.assertEqual("o/r", self.digest.call_args.args[0])
        self.digest.side_effect = RuntimeError("no network")
        with mock.patch.object(cmd_drain, "drain", return_value=0):
            code, _ = quiet(cmd_drain.command_drain, ["r", "--foreground"], lambda repo, slug, parallel=None: FakeIo([]))
        self.assertEqual(0, code)
        self.assertEqual("run-end", self.rows()[-1]["stage"])

    def test_a_run_end_sends_one_notification_with_the_counts(self):
        with mock.patch.object(cmd_drain, "drain", side_effect=closes_two_blocks_one), mock.patch.object(cmd_drain.subprocess, "run") as run:
            quiet(cmd_drain.command_drain, ["r", "--foreground"], lambda repo, slug, parallel=None: FakeIo([]))
        calls = [c for c in run.call_args_list if c.args and c.args[0][0] == "osascript"]
        self.assertEqual(1, len(calls))
        self.assertIn("Done: 2 stories landed. 1 will try again.", calls[0].args[0][2])

    def test_a_run_end_notification_counts_each_reason_a_story_was_not_started(self):  # #1456
        def work(io, st, sleep=None):
            st["skipped"].update({4: "blocker", 5: "owner", 6: "size", 7: "size", 8: "size"})
            st["closed"].append(8)  # a story that landed was started, so it is not counted
            return 0
        with mock.patch.object(cmd_drain, "drain", work), mock.patch.object(cmd_drain.subprocess, "run") as run:
            quiet(cmd_drain.command_drain, ["r", "--foreground"], lambda repo, slug, parallel=None: FakeIo([]))
        calls = [c for c in run.call_args_list if c.args and c.args[0][0] == "osascript"]
        self.assertIn("Not started: 1 blocked by an open story, 1 owner-gated, 2 too large to build and not split.", calls[-1].args[0][2])

    def test_a_ready_story_with_a_live_claim_is_named_once_and_the_run_end_row_says_why(self):  # #1603
        io = FakeIo([issue(1), issue(2)], cap=1)
        io.claims = {1}
        with mock.patch.object(cmd_drain, "notify") as notify:
            _, out = quiet(cmd_drain.command_drain, ["r", "--foreground"], lambda repo, slug, parallel=None: io)
        why = "it is claimed by b1 at 2026-01-02T03:04:05Z"
        self.assertEqual([2], io.started)
        self.assertEqual(1, out.count(f"Skipped #1: {why}."), out)
        self.assertEqual({"1": why}, self.rows()[-1]["skipped"])
        self.assertIn("Not started: 1 already claimed.", notify.call_args.args[0])

    def test_a_run_that_skips_every_story_says_why_in_watch_and_the_notification(self):  # #1510
        io = FakeIo([issue(1, status="Backlog"), issue(2, status="Backlog"), issue(3)])
        io.deps = {3: [9]}
        with mock.patch.object(cmd_drain, "notify") as notify:
            quiet(cmd_drain.command_drain, ["r", "--foreground"], lambda repo, slug, parallel=None: io)
        self.assertEqual([], io.started)
        said = notify.call_args.args[0]
        self.assertIn("Not started: 1 blocked by an open story, 2 not ready to build. `olivercode watch r --until-exit` says why.", said)
        lines = []
        cmd_status.command_watch(["r", "--until-exit"], sleep=lambda s: None, out=lines.append, alive=lambda: False)
        streamed = cmd_status.watch_line(self.rows()[-1], self.rows())
        for line in (*lines, streamed):
            backlog = "it needs Status Ready (it is Backlog); set it on its card in the repo's Project."
            for skip in (f"#1: {backlog}", f"#2: {backlog}", "#3: it is blocked by open #9."):
                self.assertIn(f"Skipped {skip}", line)
        self.assertEqual(1, len(lines))

    def test_status_and_watch_name_the_ready_story_the_drain_can_start_and_none_once_it_can_start_none(self):  # #1570
        stories = [issue(1, "Priority: P0", status="Backlog"), issue(2, "Priority: P0", labels=("owner-action",)), issue(3, "Priority: P0", labels=("epic",)),
                   issue(4, "Priority: P2", title="Ready one")]
        waiting = FakeIo(stories, cap=0)  # no builder slot frees up, so the run ends with #4 still to start
        with mock.patch.object(cmd_drain, "notify"):
            quiet(cmd_drain.command_drain, ["r", "--foreground"], lambda repo, slug, parallel=None: waiting, sleep=lambda s: None)
        queued = [r for r in self.rows() if r["stage"] == "queue"]
        self.assertEqual(1, len(queued))  # an unchanged list is logged once
        self.assertEqual("P2 #4 Ready one", cmd_status.next_ready(self.rows(), "o/r"))
        with mock.patch.object(cmd_drain, "notify"):
            quiet(cmd_drain.command_drain, ["r", "--foreground"], lambda repo, slug, parallel=None: FakeIo(stories))
        self.assertEqual("", cmd_status.next_ready(self.rows(), "o/r"))
        self.assertEqual("o/r", self.rows()[-1]["slug"])

    def test_a_story_another_session_claims_is_not_one_the_drain_can_start(self):  # #1570
        io = FakeIo([issue(1)])
        io.claims = {1}
        quiet(cmd_drain.drain, io, cmd_drain.new_state(), sleep=lambda s: None)
        self.assertEqual("", cmd_status.next_ready(self.rows(), "o/r"))
        self.assertEqual([[]], [r["ready"] for r in self.rows() if r["stage"] == "queue"])

    def test_notify_sends_nothing_and_does_not_raise_without_osascript(self):
        with mock.patch.object(cmd_drain.subprocess, "run", side_effect=FileNotFoundError):
            cmd_drain.notify("anything")

    def test_watch_prints_each_new_stage_row_and_ends_with_the_run(self):
        from lib.agent_loop import log_stage
        log_stage("story-168", "r", "building")  # already in the log before watch starts: the opening block shows it, the rows after it stream
        steps = iter([lambda: (log_stage("story-169", "r", "claimed"), log_stage("story-169", "r", "validating")),
                      lambda: (log_stage("story-169", "r", "landed"), log_stage("run-r", "r", "run-end", landed=1, stopped=0))])
        lines = []
        code = cmd_status.command_watch(["r"], sleep=lambda s: next(steps)(), out=lines.append, alive=lambda: True)
        self.assertEqual(0, code)
        self.assertEqual("The runner is running and no story is building.", lines[0])
        self.assertEqual("Next Ready for o/r: unknown until a drain runs.", lines[2])  # no queue row was logged, so the next line says so (#1574)
        self.assertRegex(lines[3], r"^\d\d:\d\d (EST|EDT) #169 in r: claimed$")
        self.assertRegex(lines[4], r"^\d\d:\d\d (EST|EDT) #169 in r: validating$")
        self.assertRegex(lines[5], r"^\d\d:\d\d (EST|EDT) #169 in r: landed\. Building took under a minute, validation under a minute, landing under a minute, under a minute in all\.$")
        self.assertTrue(lines[6].endswith("1 story landed, 0 stopped."))

    def test_watch_keeps_reading_through_a_restart_and_ends_at_the_real_run_end(self):
        from lib.agent_loop import log_stage
        steps = iter([lambda: (log_stage("run-r", "r", "restarting"), log_stage("run-r", "r", "run-end", landed=0, stopped=0)),
                      lambda: (log_stage("story-170", "r", "claimed"), log_stage("story-170", "r", "landed"), log_stage("run-r", "r", "run-end", landed=1, stopped=0))])
        lines = []
        code = cmd_status.command_watch(["r"], sleep=lambda s: next(steps)(), out=lines.append, alive=lambda: True)
        self.assertEqual(0, code)
        self.assertEqual("Next Ready for o/r: unknown until a drain runs.", lines[2])  # no queue row was logged (#1574)
        self.assertRegex(lines[3], r"^\d\d:\d\d (EST|EDT) #r in r: restarting$")  # the restarting row, then the old run's run-end line, both printed
        self.assertTrue(lines[4].startswith("Last run of r ended"))  # the fixture's run-end row has no slug, so its repo names it
        self.assertRegex(lines[5], r"^\d\d:\d\d (EST|EDT) #170 in r: claimed$")  # the restarted run's rows stream on
        self.assertRegex(lines[6], r"^\d\d:\d\d (EST|EDT) #170 in r: landed")
        self.assertTrue(lines[7].startswith("Last run of r ended") and lines[7].endswith("1 story landed, 0 stopped."))
        self.assertEqual(8, len(lines))

    def test_watch_exits_when_no_drain_holds_the_run_lock_and_leaves_the_drain_alone(self):
        lines = []
        with mock.patch.object(cmd_status.run_lock, "active", return_value={}):
            code = cmd_status.command_watch(["r"], sleep=lambda s: None, out=lines.append)
        self.assertEqual(0, code)
        self.assertEqual(["No drain is running for r."], lines[-1:])
        self.assertTrue(lines[0].startswith("Runner idle: no story is building."))


class CloseByScript(unittest.TestCase):
    def test_a_refused_close_leaves_the_story_open_with_one_comment_naming_the_gate(self):
        io = FakeIo([issue(1)])
        io.refuse_close = "complete_story: #1 not completed: the evidence holds no run output."
        closed, _ = cmd_drain.work_story(io, issue(1), {"sessions": 0, "restarts": {}, "tokens": 0})
        self.assertFalse(closed)
        self.assertEqual([], io.closed)
        comments = [body for n, body in io.comments if n == 1]
        self.assertEqual(1, len(comments))
        self.assertIn("no run output", comments[0])
        self.assertEqual([(1, f"Close refused: {io.refuse_close}")], io.stops_logged)  # #1291: the refusal is the stopped row's reason, #1297: only one row, #1371: bug intake reads the prefix
        self.assertEqual([], io.kept)  # keep_open would log a second stopped row

    def test_drain_start_closes_qa_stories_on_staging_and_names_the_rest(self):
        a, b, c, d = dict(issue(1), status="QA"), dict(issue(2), status="QA"), dict(issue(3), status="Backlog"), dict(issue(4), status="Ready")
        io = FakeIo([a, b, c, d])
        io.staged = lambda: True
        io.on_main = {1, 4}
        io.blocker = "the installed checkout is edited (a.py)"  # #2094: a blocked checkout closes nothing and the next read closes once it is clear
        lines, counted = [], []
        cmd_drain.close_waiting_in_qa(io, lines.append, counted)
        self.assertEqual(([], []), (io.closed, counted))
        io.blocker = ""
        lines.clear()
        cmd_drain.close_waiting_in_qa(io, lines.append, counted)
        self.assertEqual(([1, 4], [1, 4]), (io.closed, counted))  # the Ready story counts as landed
        self.assertEqual(1, len(lines))
        self.assertIn("#2", lines[0])

    def test_a_qa_close_logs_stage_closed_and_a_landing_logs_landed(self):  # #1377
        a = dict(issue(1), status="QA")
        io = FakeIo([a])
        io.staged = lambda: True
        io.on_main = {1}
        stages = []
        io.close_by_script = lambda wt, n, why, stage="landed": stages.append(stage) or (True, "")
        cmd_drain.close_waiting_in_qa(io, lambda _: None)
        cmd_drain.finish(io, io.repo, 1, "pushed")
        self.assertEqual(["closed", "landed"], stages)

    def test_a_failed_board_read_puts_the_qa_close_off_and_the_next_read_closes_before_a_claim(self):  # #1345
        qa, new = dict(issue(1), status="QA"), issue(2)
        io = FakeIo([qa, new])
        io.staged = lambda: True
        io.on_main = {1}
        real, reads = io.list_open, []
        def flaky():
            reads.append(1)
            return None if len(reads) == 1 else real()
        io.list_open = flaky
        lines = []
        cmd_drain.close_waiting_in_qa(io, lines.append)
        self.assertEqual(([], 1), (io.closed, len(lines)))
        self.assertIn("Put off", lines[0])
        cmd_drain.drain(io, state(), sleep=lambda s: None, say=lambda t: None)
        self.assertEqual(1, io.closed[0])  # the QA story closes before the new story is built
        self.assertEqual([2], io.started)

    def test_the_drain_runs_the_qa_close_after_the_hold_wait(self):  # #1345
        io = FakeIo([dict(issue(1), status="QA")])
        io.staged = lambda: True
        io.on_main = {1}
        naps, offsets = [], [600, 0]
        blocked = lambda resource="": time.time() + offsets.pop(0) if len(offsets) > 1 else 0.0
        seen = []
        io.list_open = lambda: seen.append(naps[:]) or []
        with mock.patch.object(cmd_drain.gh_budget, "blocked_until", blocked), mock.patch.object(cmd_drain.agent_loop, "log_stage", lambda *a, **k: None):
            quiet(cmd_drain.drain, io, state(), sleep=naps.append)
        self.assertTrue(seen and seen[0])  # the first board read came after the sleep

    def test_drain_start_leaves_qa_stories_alone_in_a_repo_with_no_engine_branch(self):
        io = FakeIo([dict(issue(1), status="QA")])
        io.on_main = {1}
        cmd_drain.close_waiting_in_qa(io, lambda _: None)
        self.assertEqual([], io.closed)

if __name__ == "__main__":
    unittest.main()
