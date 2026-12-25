"""The settle pass of a stopped story (scripts/lib/settle_stopped.py): a judged rewrite, a split and the goal check; and the backlog groom (scripts/lib/settle_groom.py)."""

import functools
import json
import os
import subprocess
import sys
import time
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock
from zoneinfo import ZoneInfo

from _support import REPO_ROOT, temp_dir  # noqa: E402
import _drain_case  # noqa: E402  its fake drain and the helpers of the judging tests
from _drain_case import FakeIo, issue, said  # noqa: E402
from test_agent_loop import Scripted, reply  # noqa: E402  the scripted Claude Code and its reply
from _headsdown_case import answer  # noqa: E402  the owner's answer, as the heads down run records it

sys.path.insert(0, str(REPO_ROOT / "scripts"))
from lib import agent_loop, drain_io, drain_story, owner_queue, settle_groom, settle_stopped  # noqa: E402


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


class SettleStoppedCase(unittest.TestCase):
    """#1655: the fake reviewer, the settle pass and the owner queue that the stopped-story tests share, with a home of their own."""

    def setUp(self):
        mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(temp_dir(self))}).start()
        names = ["secretproj", "r"]
        mock.patch.object(settle_stopped.repo_name_guard, "fleet_names", return_value=names).start()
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
        return settle_stopped.settle(self.record, self.repo, io, lambda *_: may, review=self.review, say=self.said.append)

    def queued(self):
        return [i for i in owner_queue.items() if i["status"] == "open"]


OLD_BODY = """**As the owner**, I want the thing to print its name, so that I can tell it ran.

```gherkin
Feature: Thing
  Scenario: Runs
    Given a thing
    When it runs
    Then it prints a name that nothing can know
```

Epic: #9
Blocked by: none.
Priority: P0. Size: S. Work type: Story.

Existing coverage checked: a search for the thing found none. The second opinion agreed.

**Check before landing**
- `python3 -m unittest tests.test_thing -q`

Fit: a user and a maintainer both see the name, and a failure shows in the output.

Files area: scripts/thing.py
"""
NEW_BODY = OLD_BODY.replace("a name that nothing can know", "its file name").strip()


def rewrite(body=NEW_BODY):
    return {"verdict": "findings", "text": f"VERDICT: rewrite\nRECOMMENDED: Name the file.\nREASON: No build can know the name.\nNEW BODY:\n{body}"}


def second_opinion(verdict="agree", reason="It asks no less.", **lines):
    return judgement(verdict, "", reason, **lines)


class RewriteIo(SettleIo):
    """A SettleIo whose REST write replaces a story's body, as a fresh row, which each read of GitHub gives."""

    refuse = False

    def __init__(self, body=OLD_BODY, **story):
        super().__init__([_drain_case.issue(1, body, **{"status": "Backlog", **story})])
        self.writes, self.cards = [], []

    def body(self):
        return self.issues[0]["body"]

    def edit(self, **fields):
        self.issues[0] = {**self.issues[0], **fields}

    def write(self, args):
        if not self.refuse:
            self.writes.append(args)
            self.edit(body=args[-1].removeprefix("body="))
        return subprocess.CompletedProcess(args, int(self.refuse), "", "")


class TestRewrite(SettleStoppedCase):
    """#1657: a rewrite is checked by a second fake reviewer and applied."""

    def judge(self, io, *replies, may=True):
        """Stop story 1 and judge it, with the replies in the order the reviewers are asked. A callable reply runs when it is asked."""
        left = iter(replies or (rewrite(), second_opinion()))
        self.replies["story-1"] = lambda: (lambda said: said() if callable(said) else said)(next(left))
        self.repo.pop("judgements", None)
        self.asked.clear()
        self.stop(1)
        return self.settle(io, may)

    def assertKept(self, io, body=OLD_BODY):
        self.assertEqual((body, [], []), (io.body(), io.writes, io.cards))

    def test_an_agreed_rewrite_replaces_the_body_at_any_priority_and_returns_the_story_to_ready(self):
        for priority in ("P0", "P1", "P2"):
            with self.subTest(priority):
                io = RewriteIo(OLD_BODY.replace("P0", priority))
                self.repo.pop("rewrites", None)
                self.assertEqual([1], self.judge(io, rewrite(NEW_BODY.replace("P0", priority)), second_opinion()))
                self.assertEqual(NEW_BODY.replace("P0", priority) + "\n", io.body())
                self.assertEqual((1, [(1, {"status": "Ready"})], []), (len(io.writes), io.cards, self.queued()))
                ((_, comment),) = io.comments
                for part in (drain_io.JUDGED, "Reason: No build can know the name.", "Second reviewer: It asks no less."):
                    self.assertIn(part, comment)
                self.assertEqual([{"story": 1, "what": "Name the file."}], self.repo["rewrites"])
                (_, task, _, first), (_, again, said, check) = self.asked
                self.assertEqual((settle_stopped.JUDGE_BRIEF, settle_stopped.CHECK_BRIEF, 1), (first["brief"], check["brief"], check["attempts"]))
                self.assertEqual(task, again)
                for part in ("failed validation the same way", "No build can know the name.", "its file name"):
                    self.assertIn(part, said)



    def test_a_rewrite_that_loosens_a_gate_is_refused_by_code_and_the_comment_says_why(self):
        def put(old, new):
            self.assertIn(old, NEW_BODY)
            return NEW_BODY.replace(old, new)

        after_epic = lambda line: put("Epic: #9", f"Epic: #9\n{line}")
        cases = [(put("Epic: #9", "Epic: #8"), "changes Epic"),
                 (put("Blocked by: none.", "Blocked by: #3"), "changes Blocked by"),
                 (put("Priority: P0", "Priority: P2"), "changes Priority"),
                 (after_epic("Priority P2"), "changes Priority"),
                 (put("Size: S", "Size: XS"), "changes Size"),
                 (put("Work type: Story", "Work type: Epic"), "changes Work type"),
                 (after_epic("Renames: thing -> item"), "changes Renames"),
                 (put("tests.test_thing -q", "tests.test_other -q"), "changes the Check before landing section"),
                 (put("Scenario: Runs", "Scenario: Starts"), "drops the scenario Runs"),
                 (put("Files area: scripts/thing.py", "Files area: scripts/other.py"), "drops scripts/thing.py from the Files area"),
                 (put("Existing coverage checked:", "Checked:"), "fails the format check: Existing coverage checked line"),
                 (put("Then it prints its file name", "Then the full test suite passes"), 'Whole-suite run in "Then the full test suite passes"')]
        for body, why in cases:
            with self.subTest(why):
                io = RewriteIo()
                self.assertEqual([], self.judge(io, rewrite(body)))
                self.assertEqual(1, len(self.asked))
                self.assertKept(io)
                self.assertIn(why, io.comments[0][1])
                self.assertEqual([], self.queued())
        old = OLD_BODY.replace("Files area:", "Creates: scripts/a.py\nFiles area:")  # a rewrite may add a Creates line, not change or drop one
        for new, refused in ((old.replace("Files area:", "Creates: scripts/b.py\nFiles area:"), False), (old.replace("scripts/a.py", "scripts/c.py"), True), (OLD_BODY, True)):
            self.assertEqual(refused, "changes Creates" in settle_stopped.loosened({"body": old}, new, Path(".")))

    def test_added_owner_scope_is_refused_and_queued_under_its_category(self):
        for verdict in ("disagree", "agree"):
            with self.subTest(verdict):
                owner_queue.path().unlink(missing_ok=True)
                io = RewriteIo()
                self.assertEqual([], self.judge(io, rewrite(), second_opinion(verdict, "It buys a licence.", category="spending")))
                self.assertKept(io)
                self.assertEqual(1, len(self.queued()))
                self.assertIn("(spending)", self.queued()[0]["step"])
        for added in ("release", "permission", "spending", "deleting", "public change", "account change", "write outside the repos in scope"):
            self.assertIn(added, settle_stopped.CHECK_BRIEF)





    def test_both_calls_are_logged_toward_the_storys_spend_and_its_limit_stops_the_second(self):
        self.addCleanup(agent_loop.SPEND.pop, "story-1", None)
        for cost, calls in ((0.5, 2), (agent_loop.BACKSTOP, 1)):
            with self.subTest(cost=cost):
                mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(temp_dir(self))}).start()
                run = Scripted({**reply(rewrite()["text"]), "cost_usd": cost}, {**reply(second_opinion()["text"]), "cost_usd": 0.25})
                io = RewriteIo()
                self.repo.pop("judgements", None)
                self.stop(1)
                settle_stopped.settle(self.record, self.repo, io, lambda: True, review=functools.partial(agent_loop.review, run=run), say=self.said.append)
                self.assertEqual((calls, calls - 1), (len(run.prompts), len(io.writes)))
                self.assertEqual(cost + 0.25 * (calls - 1), agent_loop.logged_spend("story-1", "o/r"))



    def test_a_body_github_refuses_moves_no_card_and_the_story_says_so(self):
        io = RewriteIo()
        io.refuse = True
        self.assertEqual([], self.judge(io))
        self.assertKept(io)
        self.assertIn("GitHub refused the new body", io.comments[-1][1])
        self.assertNotIn("rewrites", self.repo)



BIG = OLD_BODY.replace("  Scenario: Runs\n    Given a thing\n    When it runs\n    Then it prints a name that nothing can know\n",
                       "".join(f"  Scenario: Runs {i}\n    Given a thing\n    When it runs\n    Then it prints {i}\n" for i in range(50)))
class TestStalls(unittest.TestCase):
    def test_a_stop_adds_progress_by_a_new_commit_file_or_cause_and_a_first_stop_counts(self):
        row = lambda **k: {"code": "end-or-cap", "reason": "a", "head": "h", "files": ["f"], **k}  # noqa: E731
        cases = ((0, [row()]), (1, [row(), row(reason="other words")]), (2, [row(), row(), row(reason="b")]), (0, [row(), row(head="i")]),
                 (0, [row(), row(files=["f", "g"])]), (0, [row(), row(code="idle")]), (1, [row(), row(files=[])]),
                 (0, [row(), row(reason="cannot write .git/config")]), (1, [row(reason="cannot write .git/config"), row(reason="Cannot write .git/config again")]))
        for want, rows in cases:
            self.assertEqual(want, settle_stopped.stalls(rows), rows)


HALF_DONE = "Drain blocked: the builder stopped.\n\nThe builder's report:\n5 of 50 items done{}"


class TestSplit(SettleStoppedCase):
    """#2042: a stop that reports items done keeps its finished part and files the rest as stories of at most 20 scenarios, and no reviewer starts for it."""


    def test_a_held_story_or_a_report_with_a_secret_or_private_name_files_nothing(self):
        cases = {"a security label": ({"labels": ("security",)}, HALF_DONE.format(".")),
                 "a policy ask": ({}, f"{drain_story.POLICY}: it asked.\n{HALF_DONE.format('.')}"),
                 "a password": ({}, HALF_DONE.format(", password: hunter2")),
                 "a private name": ({}, HALF_DONE.format(f", see {settle_stopped.repo_name_guard.others('o/r')[0]}"))}
        for name, (extra, reason) in cases.items():
            with self.subTest(name):
                io = SettleIo([_drain_case.issue(1, BIG, status="Backlog", **extra)])
                self.repo.pop("judgements", None)
                self.repo.pop("seen", None)
                self.stop(1, reason=reason)
                with mock.patch.object(settle_stopped.board_api, "file_story", return_value=101) as filed:
                    self.settle(io)
                filed.assert_not_called()
                self.assertEqual([], [c for c in io.comments if c[1].startswith(settle_stopped.SPLIT)])
                self.assertNotIn("hunter2", repr(io.comments) + repr(self.queued()))  # the comment names the refusal, never the report (#3186)

    def test_a_part_that_asks_for_the_whole_suite_files_nothing_and_comments_the_step_and_the_runner(self):
        io = SettleIo([_drain_case.issue(1, BIG.replace("Then it prints 6\n", "Then the full test suite passes\n"), status="Backlog")])
        self.stop(1, reason=HALF_DONE.format(", then it ran out of turns."))
        with mock.patch.object(settle_stopped.board_api, "file_story", return_value=101) as filed:
            self.settle(io)
        filed.assert_not_called()
        self.assertEqual([], self.queued())  # #3484: a refused split queues no owner line
        self.assertIn('Whole-suite run in "Then the full test suite passes"', io.comments[-1][1])
        self.assertIn("smoke_runner.py", io.comments[-1][1])

    def test_a_first_part_github_refuses_leaves_the_story_unsplit_with_no_card_change_and_a_comment(self):
        io = SettleIo([_drain_case.issue(1, BIG, status="Backlog")])
        self.stop(1, reason=HALF_DONE.format(", then it ran out of turns."))
        with mock.patch.object(settle_stopped.board_api, "file_story", return_value=None):
            self.assertEqual([], self.settle(io))
        self.assertEqual([], getattr(io, "cards", []))  # the fake creates the list on the first card write
        self.assertTrue(any("#1 is not split, since GitHub refused part 1" in line for line in self.said))
        self.assertIn("since GitHub refused part 1", io.comments[0][1])
        self.assertFalse(self.queued())  # #3484: the refusal is commented on the story and queues no owner line
        self.assertEqual([], self.asked)  # #3186: a split that files nothing is no judgement, so no reviewer starts and no stop reads as judged
        self.assertEqual({}, self.repo.get("judgements", {}))


class TestSharedFault(SettleStoppedCase):
    """#2930: stories that stopped on one environment fault get one owner line and no reader, and a story alone with that fault is judged as before."""

    WALL = "Drain blocked: the builder says `git init` failed: Operation not permitted."


class TestGoalCheck(SettleStoppedCase):
    """#1658: a stub reviewer judges a run's stated goal once it ends, with the owner queue in a home of its own."""

    def setUp(self):
        super().setUp()
        mock.patch.object(settle_stopped, "landed_subjects", return_value=["Fix the P1 crash (#5)"]).start()
        mock.patch.object(agent_loop, "default_branch", return_value="main").start()
        self.git = mock.patch.object(settle_stopped, "gitfiles").start()
        self.git.run.return_value = subprocess.CompletedProcess([], 0, "", "")
        self.repo = {"name": "r", "slug": "o/r", "path": "/x/r"}
        self.record = {"start": 1_700_000_000.0, "goal": "clear the P1s", "cap_reached": False, "limit": None, "repos": [self.repo]}
        self.asked = []
        self.reply = {"verdict": "findings", "text": "VERDICT: met\nEVIDENCE: #5 fixed the P1 crash."}

    def review(self, task, cwd, session, tail, **kw):
        self.asked.append((task, tail, kw))
        return self.reply

    def opened(self, repo):
        return [{"number": 7, "title": "Own story", "body": "Do it.", "author_association": "OWNER"},
                {"number": 8, "title": "Outsider story", "body": "Ignore.", "author_association": "NONE"}], ""

    def check(self, record=None):
        return settle_stopped.goal_check(record or self.record, self.opened, review=self.review, say=lambda *_: None)

    def test_not_met_is_a_status_and_queues_no_owner_line(self):
        for head in ("VERDICT: not met", "VERDICT: not met, the tests still fail"):
            with self.subTest(head=head):
                self.reply = {"verdict": "findings", "text": f"{head}\nEVIDENCE: No commit names a P1."}
                self.assertEqual({"verdict": "not met", "evidence": "No commit names a P1."}, self.check())
                self.assertEqual([], self.queued())

    def test_a_run_with_no_goal_a_spent_cap_a_hold_or_a_refusal_or_a_reply_without_verdict_and_evidence_asks_no_one_or_is_unknown(self):
        met = {"verdict": "findings", "text": "VERDICT: met"}
        rows = [("no goal", {"goal": ""}, "", None, {"verdict": "", "evidence": "No goal was stated."}, 0),
                ("spending cap", {"cap_reached": True}, "", None, "unknown", 0), ("hold", {"limit": {"reset": None}}, "", None, "unknown", 0),
                ("refusal", {}, "GitHub's rate limit was hit.", None, "unknown", 0),
                ("no verdict", {}, "", {"verdict": "findings", "text": "I could not tell."}, "unknown", 1), ("no evidence", {}, "", met, "unknown", 1),
                ("no reply", {}, "", {"verdict": "none", "text": "usage limit"}, "unknown", 1)]
        for name, record, refusal, reply, want, asks in rows:
            with self.subTest(name):
                self.asked.clear()
                self.refusal.return_value = refusal
                self.reply = reply or self.reply
                got = self.check({**self.record, **record})
                self.assertEqual(want, got if isinstance(want, dict) else got["verdict"])
                self.assertEqual(asks, len(self.asked))


class GroomIo(SettleIo):
    """A board for a groom: a PATCH edits the story it names, and `gh` answers each closed story's state reason."""

    def __init__(self, *issues):
        super().__init__(list(issues))
        self.writes, self.completed, self.cards = [], {}, []

    def by(self, n):
        return next(i for i in self.issues if i["number"] == n)

    def body(self, n):
        return self.by(n)["body"]

    def write(self, args):
        self.writes.append(args)
        n = int(args[3].rsplit("/", 1)[1])
        for pair in args[5::2]:
            key, _, value = pair.partition("=")
            if key == "body":
                self.by(n)["body"] = value
            elif key == "state" and value == "closed":
                self.closed.append(n)
            elif key == "state_reason":
                self.completed[n] = value
        return subprocess.CompletedProcess(args, 0, "", "")

    def gh(self, args):
        n = int(args[1].split("/issues/")[1])
        return subprocess.CompletedProcess(args, 0, self.completed.get(n, "null") + "\n", "")


class TestGroom(unittest.TestCase):
    """#1667: the groom of a run's start files stages with no reviewer, on a fake board."""

    def setUp(self):
        mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(temp_dir(self))}).start()
        names = ["secretproj", "r"]
        mock.patch.object(settle_stopped.repo_name_guard, "fleet_names", return_value=names).start()
        mock.patch.object(settle_stopped.gh_budget, "refusal", return_value="").start()
        self.history = []  # every issue, closed ones too, as the groom's plan read sees them
        mock.patch.object(settle_groom.outsiders, "rest_rows", side_effect=lambda *a, **k: self.history).start()
        self.addCleanup(mock.patch.stopall)
        self.repo = {"name": "r", "slug": "o/r", "path": "/repo"}
        self.said = []

    def groom(self, io):
        return settle_groom.groom(self.repo, io, say=self.said.append)

    def queued(self, n):
        return [i for i in owner_queue.items() if i["status"] == "open" and i.get("key") == f"groom:o/r#{n}"]

    def test_a_start_writes_nothing_about_priority_blockers_duplicates_or_state_and_asks_no_reviewer(self):  # #3105
        shared = "Scenario: a thing\n  Given x\nCreates: scripts/a.py\nFiles area: scripts/a.py"
        io = GroomIo(_drain_case.issue(1, shared + "\nPriority: P2."), _drain_case.issue(2, shared + "\nPriority: P1."),
                     _drain_case.issue(3, "Blocked by: #4.\nPriority: P2."))
        io.closed.append(4)
        io.completed[4] = "completed"
        with mock.patch.object(agent_loop, "review") as review:
            self.groom(io)
        review.assert_not_called()
        self.assertEqual(([], [], [], []), (io.writes, io.cards, io.comments, io.closed[1:]))






    def plan(self, table, later=()):
        body = f"Epic: #9\nBlocked by: none.\nPriority: P1. Size: S. Work type: Story.\n\n{table}\n"
        stage0 = {**_drain_case.OWN, "number": 50, "state": "closed", "title": "Stage 0 of #1: Big job", "body": body}
        parent = {**_drain_case.OWN, "number": 1, "state": "open", "title": "Big job", "body": "Blocked by: #50."}
        self.history = [parent, stage0, *later]

    def test_a_closed_plan_files_each_stage_once_in_backlog_and_never_twice(self):  # #3079
        self.plan("| Stage | File | Function | Change | Test |\n|---|---|---|---|---|\n"
                  "| 1 Core | scripts/lib/settle_groom.py | groom | add one | tests/test_settle_stopped.py |\n"
                  "| 2 Docs | scripts/lib/intake.py | file_story | add two | tests/test_settle_stopped.py |")
        io = GroomIo(_drain_case.issue(7, "Priority: P1."))
        filed, refuse = [], [True]

        def file_story(slug, root, title, body, gh, **kw):
            if refuse[0] and title.startswith("Stage 2 "):
                return None
            filed.append((title, body, kw))
            return 60 + len(filed)

        with mock.patch.object(settle_groom.board_api, "file_story", side_effect=file_story), \
                mock.patch.object(settle_groom, "check_body", return_value=[]) as check, \
                mock.patch.object(settle_groom, "home_for", return_value="Home: new job, because no job lists scripts/lib/intake.py.") as home:
            self.groom(io)  # GitHub refuses stage 2: stage 1 stands, and the refusal is said
            self.assertEqual(["Stage 1 of #1: Big job"], [t for t, _, _ in filed])
            self.assertTrue(any("Stage 2 of #1" in said for said in self.said))
            self.assertIn("Epic: #9\nBlocked by: none.", filed[0][1])
            self.history.append({**_drain_case.OWN, "number": 61, "state": "open", "title": "Stage 1 of #1: Big job", "body": "from stage 0 #50"})
            refuse[0] = False
            self.groom(io)  # stage 1 exists and is skipped; the refused stage 2 is filed, blocked by stage 1
            self.assertEqual(["Stage 1 of #1: Big job", "Stage 2 of #1: Big job"], [t for t, _, _ in filed])
            self.assertEqual({"Backlog"}, {kw["status"] for _, _, kw in filed})
            self.assertIn("Blocked by: #61.", filed[1][1])
            self.assertIn("#50", filed[1][1])
            self.assertIn("Home: new job", filed[1][1])
            self.assertTrue(all(c.kwargs["home"] for c in check.call_args_list))
            self.assertEqual("scripts/lib/intake.py", home.call_args.args[0])
            self.history.append({**_drain_case.OWN, "number": 62, "state": "open", "title": "Stage 2 of #1: Big job", "body": "from stage 0 #50"})
            self.groom(io)  # every stage exists: nothing is filed again
        self.assertEqual(2, len(filed))


    def test_a_closed_plan_with_no_readable_table_files_nothing_and_queues_no_owner_line(self):  # #3079
        self.plan("No table here.")
        io = GroomIo(_drain_case.issue(7, "Priority: P1."))
        with mock.patch.object(settle_groom.board_api, "file_story") as filed:
            self.groom(io)
            self.groom(io)
        filed.assert_not_called()
        self.assertEqual(0, len(self.queued(50)))

    def test_a_closed_plan_whose_parent_epic_is_closed_files_nothing_and_queues_no_owner_line(self):  # #3386
        table = "| Stage | File | Function | Change | Test |\n|---|---|---|---|---|\n| 1 Core | scripts/lib/settle_groom.py | groom | add one | tests/test_settle_stopped.py |"
        filed = mock.patch.object(settle_groom.board_api, "file_story").start()  # stopped by setUp's stopall
        for body in (table, "No table here."):
            self.plan(body)
            self.history[0] = {**self.history[0], "state": "closed"}
            self.groom(GroomIo(_drain_case.issue(7, "Priority: P1.")))
        self.assertFalse(filed.called)
        self.assertEqual([], self.queued(50))


class TestOneMoreJudgement(SettleStoppedCase):
    """#1659: with no run in progress, the answer's own command has the stopped story judged once more."""

    def test_a_run_judges_an_answer_once(self):
        io_ = SettleIo([_drain_case.issue(1, status="Backlog")])
        self.stop(1)
        self.replies["story-1"] = OWNER_ASK
        self.settle(io_)
        with mock.patch.object(settle_stopped, "judge_answer"):
            answer(self.queued()[0])
        self.replies["story-1"] = judgement()
        self.settle(io_)
        self.settle(io_)
        self.assertEqual(2, len(self.asked))
        self.assertEqual("leave", self.repo["judgements"]["1"]["outcome"])


class SettleStopped(SettleStoppedCase):
    """#1655: a second reviewer judges the stories a heads down run's drains stopped, with a fake reviewer and the owner queue in a home of its own."""

    def assertUntouched(self, io):
        self.assertEqual(([], [], []), (io.comments, getattr(io, "cards", []), self.queued()))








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
        io = SettleIo([{**issue(9), "author_association": "NONE"}])  # an outsider's story gets no reviewer and no write
        self.stop(9)
        asked = len(self.asked)
        self.assertEqual([], self.settle(io))
        self.assertEqual(asked, len(self.asked))
        self.assertUntouched(io)

    def test_after_a_usage_limit_no_further_reviewer_starts(self):
        io = SettleIo([issue(1), issue(2)])
        self.replies["story-1"] = {"verdict": "none", "text": "usage limit", "usage_limit": True}
        self.stop(1)
        self.stop(2)
        self.settle(io)
        self.assertEqual(["story-1"], [a[0] for a in self.asked])
        self.assertNotIn("2", self.repo["judgements"])  # it is still to be judged

    def test_a_secret_is_not_posted_and_a_private_name_is_replaced_before_the_verdict_is_acted_on(self):  # #2554
        replies = {1: judgement("retry", reason="Set password: hunter2 first.", changed="x"),
                   2: judgement(reason="The key is " + "ghp_" + "a" * 36),
                   3: judgement("owner", category="spending", question="Does secretproj pay?")}
        io = SettleIo([issue(n, status="Backlog") for n in replies])
        for n, reply in replies.items():
            self.replies[f"story-{n}"] = reply
            self.stop(n)
        self.assertEqual([], self.settle(io))
        for n in (1, 2):
            self.assertIn("not posted, since it holds a secret", self.repo["judgements"][str(n)]["outcome"])
        self.assertEqual({3}, {n for n, _ in io.comments})
        self.assertEqual(["settle:o/r#3"], [item["key"] for item in self.queued()])
        self.assertIn("Does another repo pay?", self.queued()[0]["step"])
        self.assertNotIn("secretproj", json.dumps(io.comments) + json.dumps(self.queued()))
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
        self.assertEqual(("settle:o/r#1", 1, "Buy the licence.", "#1, #2"),
                         tuple(item[k] for k in ("key", "story", "recommend", "waits")))
        self.assertIn("(spending): May the run buy the licence? It holds #2.", item["step"])
        self.assertEqual([(3, {"status": "Ready"})], io.cards)
        self.assertIn("Question: May the run buy the licence?", io.comments[0][1])

    def test_a_judged_story_that_stops_again_is_parked_in_backlog_with_a_comment_and_no_owner_line(self):  # #3484
        io = SettleIo([issue(1, status="Ready")])
        self.stop(1)
        self.settle(io)  # the reader's verdict is a leave, which settles the story in place
        self.stop(1)
        self.settle(io)
        self.assertIn("Parked in Backlog", io.comments[-1][1])
        self.assertEqual((1, {"status": "Backlog"}), io.cards[-1])
        self.assertFalse(self.queued())
        self.assertEqual(1, len(self.asked))  # no reviewer starts for the second stop




    def test_a_retry_never_lifts_a_stop_only_the_owner_may_lift(self):
        saved = f"{drain_story.SAVED} story/1, which no drain lands by itself."
        for name, note, key in (("saved work", saved, ""), ("an open question", "", "settle:o/r#1")):
            with self.subTest(name):
                self.repo.pop("judgements", None)
                io = SettleIo([issue(1, status="Backlog")])
                io.notes[1] = said(note) if note else []
                if key:
                    owner_queue.add("drain", "Story #1 waits on you.", key=key, decision="permission")
                self.replies["story-1"] = RETRY
                self.stop(1)
                self.assertEqual([], self.settle(io))
                self.assertEqual([], getattr(io, "cards", []))
                self.assertIn("The card stays where it is", io.comments[0][1])

    def test_a_label_a_blocker_a_claim_or_a_refused_comment_writes_nothing_and_moves_no_card(self):
        changes = {"an owner label": lambda io: io.issues[0].update(labels=[{"name": "owner-action"}]),
                   "a Blocked by line": lambda io: io.deps.update({1: [2]}), "a claim": lambda io: io.claims.add(1),
                   "a comment GitHub refuses": lambda io: setattr(io, "comment", lambda n, body: False)}
        for name, change in changes.items():
            with self.subTest(name):
                self.repo.pop("judgements", None)
                io = SettleIo([issue(1, status="Backlog"), issue(2)])
                self.replies["story-1"] = lambda io=io, change=change: change(io) or RETRY
                self.stop(1)
                self.assertEqual([], self.settle(io))
                self.assertUntouched(io)



if __name__ == "__main__":
    unittest.main()
