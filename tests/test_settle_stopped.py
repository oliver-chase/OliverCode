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
from lib import agent_loop, cmd_owner, drain_io, drain_story, settle_groom, settle_stopped  # noqa: E402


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
        return [i for i in cmd_owner.items() if i["status"] == "open"]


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

    def test_a_security_storys_body_is_unchanged_and_the_owner_gets_the_question(self):
        io = RewriteIo(labels=["security"])
        self.assertEqual([], self.judge(io))
        self.assertEqual(1, len(self.asked))
        self.assertKept(io)
        (item,) = self.queued()
        self.assertEqual(("settle:o/r#1", "Name the file."), (item["key"], item["recommend"]))
        self.assertIn("labelled security", item["step"])
        self.assertIn("The body is unchanged, since the story is labelled security.", io.comments[0][1])

    def test_a_second_reviewer_that_disagrees_or_gives_no_verdict_leaves_the_body_and_asks_the_owner(self):
        replies = {"disagrees": second_opinion("disagree", "It asks less."), "no reply": {"verdict": "none", "text": "claude exited 1."},
                   "no verdict": {"verdict": "findings", "text": "Looks fine."}, "no reason": second_opinion(reason=""), "a disagreement with no category": second_opinion("disagree", category="none"),
                   "a condition": second_opinion("agree if the limit stays"), "a secret": second_opinion(reason="password: hunter2")}
        for name, reply in replies.items():
            with self.subTest(name):
                cmd_owner.path().unlink(missing_ok=True)
                io = RewriteIo()
                self.assertEqual([], self.judge(io, rewrite(), reply))
                self.assertKept(io)
                self.assertEqual(["settle:o/r#1"], [i["key"] for i in self.queued()])
                self.assertNotIn("hunter2", json.dumps([io.comments, self.queued(), self.repo]))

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
                 (after_epic("Creates:\nscripts/other.py"), "changes Creates"),
                 (put("tests.test_thing -q", "tests.test_other -q"), "changes the Check before landing section"),
                 (put("Scenario: Runs", "Scenario: Starts"), "drops the scenario Runs"),
                 (put("Files area: scripts/thing.py", "Files area: scripts/other.py"), "drops scripts/thing.py from the Files area"),
                 (put("Existing coverage checked:", "Checked:"), "fails the format check: Existing coverage checked line")]
        for body, why in cases:
            with self.subTest(why):
                io = RewriteIo()
                self.assertEqual([], self.judge(io, rewrite(body)))
                self.assertEqual(1, len(self.asked))
                self.assertKept(io)
                self.assertIn(why, io.comments[0][1])
                self.assertEqual([], self.queued())

    def test_a_check_section_that_runs_into_the_files_area_still_lets_a_path_be_added(self):
        body = OLD_BODY.replace("Fit: a user and a maintainer both see the name, and a failure shows in the output.\n\n", "") + "Fit: both see it.\n"
        io = RewriteIo(body)
        self.assertEqual([1], self.judge(io, rewrite(body.replace("scripts/thing.py", "scripts/thing.py, scripts/name.py")), second_opinion()))

    def test_added_owner_scope_is_refused_and_queued_under_its_category(self):
        for verdict in ("disagree", "agree"):
            with self.subTest(verdict):
                cmd_owner.path().unlink(missing_ok=True)
                io = RewriteIo()
                self.assertEqual([], self.judge(io, rewrite(), second_opinion(verdict, "It buys a licence.", category="spending")))
                self.assertKept(io)
                self.assertEqual(1, len(self.queued()))
                self.assertIn("(spending)", self.queued()[0]["step"])
        for added in ("release", "permission", "spending", "deleting", "public change", "account change", "write outside the repos in scope"):
            self.assertIn(added, settle_stopped.CHECK_BRIEF)

    def test_a_body_that_changed_during_the_reviews_gets_no_write(self):
        for verdict in ("agree", "disagree"):
            with self.subTest(verdict):
                io = RewriteIo()
                self.assertEqual([], self.judge(io, rewrite(), lambda: io.edit(body="Edited.") or second_opinion(verdict)))
                self.assertEqual(("Edited.", [], [], [], []), (io.body(), io.writes, io.cards, io.comments, self.queued()))
                self.assertIn("body changed", self.repo["judgements"]["1"]["outcome"])

    def test_a_security_label_added_during_the_second_review_stops_the_rewrite(self):
        io = RewriteIo()
        self.assertEqual([], self.judge(io, rewrite(), lambda: io.edit(labels=[{"name": "security"}]) or second_opinion()))
        self.assertKept(io)
        self.assertEqual(1, len(self.queued()))

    def test_a_rewritten_story_that_stops_again_is_not_rewritten_twice(self):
        io = RewriteIo()
        self.judge(io)
        for new_run in (False, True):
            if new_run:
                self.repo = {"name": "r", "slug": "o/r"}
                self.record["repos"] = [self.repo]
            self.stop(1)
            self.assertEqual([], self.settle(io))
        self.assertEqual((2, 1, 1), (len(self.asked), len(io.writes), len(io.cards)))
        self.assertEqual(["settle-again:o/r#1"], [i["key"] for i in self.queued()])

    def test_a_spent_run_starts_no_second_reviewer_and_leaves_the_body(self):
        io, room = RewriteIo(), iter([True, False])
        self.replies["story-1"] = rewrite()
        self.stop(1)
        self.assertEqual([], settle_stopped.settle(self.record, self.repo, io, lambda: next(room), review=self.review, say=self.said.append))
        self.assertEqual(1, len(self.asked))
        self.assertKept(io)
        self.assertIn("no second reviewer started", io.comments[0][1])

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

    def test_a_stop_only_the_owner_may_lift_gets_no_rewrite(self):
        for name, note, row in (("saved work", f"{drain_story.SAVED} story/1.", {}), ("a policy ask", "", {"reason": f"{drain_story.POLICY}: it asked."})):
            with self.subTest(name):
                io = RewriteIo()
                io.notes[1] = _drain_case.said(note) if note else []
                self.repo.pop("judgements", None)
                self.replies["story-1"] = rewrite()
                self.asked.clear()
                self.stop(1, **row)
                self.assertEqual([], self.settle(io))
                self.assertEqual(1, len(self.asked))
                self.assertKept(io)

    def test_a_body_github_refuses_moves_no_card_and_the_story_says_so(self):
        io = RewriteIo()
        io.refuse = True
        self.assertEqual([], self.judge(io))
        self.assertKept(io)
        self.assertIn("GitHub refused the new body", io.comments[-1][1])
        self.assertNotIn("rewrites", self.repo)

    def test_a_rewrite_needs_its_new_body_and_no_line_of_it_is_read_as_the_replys(self):
        self.assertIsNone(settle_stopped.parse("VERDICT: rewrite\nRECOMMENDED: x\nREASON: y"))
        self.assertIsNone(settle_stopped.parse("VERDICT: rewrite\nRECOMMENDED: x\n**NEW BODY:**\nREASON: the body's own"))
        found = settle_stopped.parse("VERDICT: rewrite\nRECOMMENDED: x\nREASON: y\nNEW BODY:\nCATEGORY: kept\n")
        self.assertEqual(("CATEGORY: kept", False), (found["body"], "category" in found))


BIG = OLD_BODY.replace("  Scenario: Runs\n    Given a thing\n    When it runs\n    Then it prints a name that nothing can know\n",
                       "".join(f"  Scenario: Runs {i}\n    Given a thing\n    When it runs\n    Then it prints {i}\n" for i in range(50)))
HALF_DONE = "Drain blocked: the builder stopped.\n\nThe builder's report:\n5 of 50 items done{}"


class TestSplit(SettleStoppedCase):
    """#2042: a stop that reports items done keeps its finished part and files the rest as stories of at most 20 scenarios, and no reviewer starts for it."""

    def test_a_stop_reporting_items_done_is_split_and_a_stop_with_none_done_is_judged_as_before(self):
        io = SettleIo([_drain_case.issue(1, BIG, status="Backlog"), _drain_case.issue(2, status="Backlog"), _drain_case.issue(3, OLD_BODY, status="Backlog")])
        self.stop(1, reason=HALF_DONE.format(", then it ran out of turns."))
        self.stop(2, reason="Drain stopped: 0 of 50 items done, and the rounds failed.")
        self.stop(3, reason="Drain stopped: 1 of 1 items done, and nothing is left.")
        filed = []

        def file_story(slug, root, title, text, gh, **kw):
            filed.append((title, text))
            return 100 + len(filed)

        with mock.patch.object(settle_stopped.intake, "file_story", side_effect=file_story):
            self.assertEqual([], self.settle(io))
        self.assertEqual(["Story 1 (part 1 of 3)", "Story 1 (part 2 of 3)", "Story 1 (part 3 of 3)"], [title for title, _ in filed])
        self.assertEqual([20, 20, 5], [text.count("  Scenario:") for _, text in filed])  # each names at most 20 items
        for _, text in filed:
            self.assertIn("Blocked by: none.", text)  # the parts inherit the story's Blocked by line and add none
        self.assertFalse(any(f"Scenario: Runs {i}\n" in text for _, text in filed for i in range(5)))  # the finished items are not filed again
        self.assertIn("Scenario: Runs 5\n", filed[0][1])
        ((_, comment),) = [c for c in io.comments if c[0] == 1]
        self.assertTrue(comment.startswith(settle_stopped.SPLIT))
        self.assertIn("finished 5 of 50 items", comment)
        self.assertIn("#101, #102, #103", comment)
        self.assertIn((1, {"status": "Backlog"}), io.cards)
        self.assertEqual(["story-2", "story-3"], [a[0] for a in self.asked])  # a stop with none done, or with nothing left, is judged as before
        self.assertEqual([("Split into", "nothing", "#101, #102, #103")],
                         [(c["field"], c["old"], c["new"]) for c in self.repo["changes"] if c["story"] == 1])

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
                with mock.patch.object(settle_stopped.intake, "file_story", return_value=101) as filed:
                    self.settle(io)
                filed.assert_not_called()
                self.assertEqual([], [c for c in io.comments if c[1].startswith(settle_stopped.SPLIT)])

    def test_a_first_part_github_refuses_leaves_the_story_unsplit_with_no_card_or_comment_change(self):
        io = SettleIo([_drain_case.issue(1, BIG, status="Backlog")])
        self.stop(1, reason=HALF_DONE.format(", then it ran out of turns."))
        with mock.patch.object(settle_stopped.intake, "file_story", return_value=None):
            self.assertEqual([], self.settle(io))
        self.assertEqual([], io.comments)
        self.assertEqual([], getattr(io, "cards", []))  # the fake creates the list on the first card write
        self.assertTrue(any("#1 is not split, since GitHub refused part 1" in line for line in self.said))


class TestSharedFault(SettleStoppedCase):
    """#2930: stories that stopped on one environment fault get one owner line and no reader, and a story alone with that fault is judged as before."""

    WALL = "Drain blocked: the builder says `git init` failed: Operation not permitted."

    def test_stories_stopped_on_one_fault_get_one_owner_line_and_no_reader_and_a_lone_fault_is_judged(self):
        io = SettleIo([_drain_case.issue(n, OLD_BODY, status="Backlog") for n in (1, 2, 3, 4)])
        for n in (1, 2):
            self.stop(n, reason=self.WALL)
        self.stop(3, reason="Drain stopped: Stuck: rounds 1 and 2 failed validation the same way.")
        self.stop(4, reason="Stopped by the policy: triggers.deleteFiles answered this builder's commit with ask.")
        self.settle(io)
        self.assertEqual(["story-3", "story-4"], [a[0] for a in self.asked])  # #1 and #2 share the wall and no reader reads them; #4's ask is alone
        (line,) = [i for i in self.queued() if "#1, #2" in i["step"]]
        self.assertIn("Operation not permitted", line["step"])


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

    def test_one_reviewer_on_sonnet_reads_the_goal_landed_commits_and_own_stories_only(self):
        self.assertEqual({"verdict": "met", "evidence": "#5 fixed the P1 crash."}, self.check())
        self.assertEqual(1, len(self.asked))
        task, tail, kw = self.asked[0]
        self.assertIn("clear the P1s", task)
        self.assertIn("Own story", task)
        self.assertNotIn("Outsider story", task)
        self.assertIn("Fix the P1 crash (#5)", tail)
        self.assertEqual((agent_loop.READER, 1), (kw["model_name"], kw["attempts"]))
        self.assertEqual([], self.queued())
        self.git.temp_worktree.assert_called_once_with(Path("/x/r"), mock.ANY, mock.ANY, timeout=120)

    def test_not_met_queues_one_owner_line_and_changes_nothing_else(self):
        for head in ("VERDICT: not met", "VERDICT: not met, the tests still fail"):
            with self.subTest(head=head):
                self.reply = {"verdict": "findings", "text": f"{head}\nEVIDENCE: No commit names a P1."}
                self.assertEqual({"verdict": "not met", "evidence": "No commit names a P1."}, self.check())
                self.assertEqual(1, len(self.queued()))
                self.assertIn("clear the P1s", self.queued()[0]["step"])
                self.assertEqual(f"goal:{int(self.record['start'])}", self.queued()[0]["key"])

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
    """#1667: one fresh reviewer grooms the backlog at a run's start and once it grows, with a fake reviewer and board."""

    def setUp(self):
        mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(temp_dir(self))}).start()
        names = ["secretproj", "r"]
        mock.patch.object(settle_stopped.repo_name_guard, "fleet_names", return_value=names).start()
        mock.patch.object(settle_stopped.gh_budget, "refusal", return_value="").start()
        mock.patch.dict(agent_loop.STORY_SLUG).start()
        self.history = []  # every issue, closed ones too, as the groom's plan read sees them
        mock.patch.object(settle_groom.outsiders, "rest_rows", side_effect=lambda *a, **k: self.history).start()
        self.addCleanup(mock.patch.stopall)
        self.repo = {"name": "r", "slug": "o/r", "path": "/repo"}
        self.record = {"start": time.time() - 60, "repos": [self.repo]}
        self.asked, self.reply, self.said = [], "VERDICT: nothing", []

    def review(self, task, cwd, session, tail, **kw):
        self.asked.append((task, tail))
        text = self.reply() if callable(self.reply) else self.reply
        return {"verdict": "none", "text": "usage limit", "usage_limit": True} if text is None else {"verdict": "findings", "text": text}

    def groom(self, io, may=True, findings=()):
        return settle_groom.groom(self.repo, io, lambda: may, review=self.review, sweep=lambda repo: list(findings), say=self.said.append)

    def forget(self):  # a groom of its own: nothing is read back from an earlier one, in this run or on disk (#2600)
        self.repo.pop("groom", None)
        settle_groom.record_path().unlink(missing_ok=True)

    def queued(self, n):
        return [i for i in cmd_owner.items() if i["status"] == "open" and i.get("key") == f"groom:o/r#{n}"]

    def test_the_start_grooms_once_with_the_own_stories_and_the_findings(self):
        io = GroomIo(_drain_case.issue(1, "Priority: P1."), _drain_case.issue(2, "Priority: P2."))
        self.assertTrue(self.groom(io, findings=["[fields] #2 has no Size"]))
        ((task, tail),) = self.asked
        self.assertIn("Story #1:", task)
        self.assertIn("Story #2:", task)
        self.assertIn("[fields] #2 has no Size", tail)
        self.assertEqual(2, self.repo["groom"]["count"])

    def test_a_repo_oliver_code_may_not_write_in_is_not_groomed_and_a_later_call_grooms_it(self):  # #1744
        io = GroomIo(_drain_case.issue(1, "Priority: P1."))
        io.write_refusal = lambda: "this account cannot push to o/r"
        self.reply = "VERDICT: groom\nASK: #1 | Keep it? | Keep"
        self.assertFalse(self.groom(io))
        self.assertEqual(([], [], [], {}), (self.asked, io.writes, self.queued(1), self.repo["groom"]))
        self.assertEqual(["The backlog of o/r is not groomed: this account cannot push to o/r."], self.said)
        io.write_refusal = lambda: ""
        self.assertTrue(self.groom(io))

    def test_a_first_groom_without_a_budget_is_not_spent(self):  # #1869
        io = GroomIo(_drain_case.issue(1, "Priority: P1."))
        self.assertEqual((False, True, 1), (self.groom(io, may=False), self.groom(io), len(self.asked)))

    def test_a_backlog_that_grows_by_a_quarter_is_groomed_once_more_and_no_more(self):
        io = GroomIo(*(_drain_case.issue(n, "Priority: P1.") for n in range(1, 5)))
        self.groom(io)
        self.assertFalse(self.groom(io), "no growth, so no groom")
        io.issues.append(_drain_case.issue(5, "Priority: P1."))
        self.assertTrue(self.groom(io), "4 grew to 5, a quarter")
        io.issues.extend(_drain_case.issue(n, "Priority: P1.") for n in range(6, 9))
        self.assertFalse(self.groom(io), "one growth groom only, in the run")
        self.assertEqual(2, len(self.asked))

    def test_a_restart_skips_a_groom_a_day_old_or_less_and_reads_only_the_changed_story(self):  # #2600
        io = GroomIo(_drain_case.issue(1, "Priority: P1."), _drain_case.issue(2, "Priority: P2."))
        self.assertTrue(self.groom(io))
        self.repo.pop("groom")  # a restart: the new run's record is empty, so the last groom is read back from disk
        self.assertFalse(self.groom(io), "groomed a moment ago and not grown")
        self.assertIn("groomed at", self.said[-1])
        io.by(2)["body"] += " edited"
        self.repo.pop("groom")
        self.assertFalse(self.groom(io), "a changed story waits for the day to pass or the backlog to grow")
        with mock.patch.object(settle_groom.time, "time", return_value=time.time() + settle_groom.DAY):
            self.assertTrue(self.groom(io), "a groom a day old reads the changed story")
        self.assertEqual((2, True, False), (len(self.asked), "Story #2:" in self.asked[-1][0], "Story #1:" in self.asked[-1][0]))

    def test_a_move_between_p1_and_p2_and_a_blocker_change_write_the_body_line_and_the_card_and_record_each(self):
        io = GroomIo(_drain_case.issue(1, "Priority: P2. Size: S. Work type: Story."), _drain_case.issue(2, "Blocked by: none.\nPriority: P1."),
                     _drain_case.issue(3, "Blocked by: #4.\nPriority: P2."))
        io.closed.append(4)
        io.completed[4] = "completed"
        # #2554: the private name is replaced and the move still applies
        self.reply = "VERDICT: groom\nMOVE: #1 to P1 | it is next, as secretproj wants\nBLOCK: #2 by #1 | it needs it\nUNBLOCK: #3 from #4 | it landed"
        self.groom(io)
        self.assertIn("Priority: P1.", io.body(1))
        self.assertEqual([(1, {"priority": "P1"})], io.cards)
        self.assertTrue(io.body(2).startswith("Blocked by: #1."))
        self.assertTrue(io.body(3).startswith("Blocked by: none."))
        self.assertEqual([{"story": 1, "field": "Priority", "old": "P2", "new": "P1"}, {"story": 2, "field": "Blocked by", "old": "none.", "new": "#1."},
                          {"story": 3, "field": "Blocked by", "old": "#4.", "new": "none."}], self.repo["changes"])

    def test_an_exact_duplicate_repoints_its_waiting_story_then_closes_as_not_planned_with_a_comment(self):
        shared = ("Scenario: a thing\n  Given x\n  When y\n  Then z\n"
                  "Removes tests: test_a\nCreates: scripts/a.py\nFiles area: scripts/a.py")
        io = GroomIo(_drain_case.issue(1, shared + "\nPriority: P2."), _drain_case.issue(2, shared + "\nScenario: more\n  Given q\nPriority: P1."),
                     _drain_case.issue(3, "Blocked by: #1.\nPriority: P1."))
        self.reply = "VERDICT: groom\nDUPLICATE: #1 of #2 | identical work"
        self.groom(io)
        self.assertTrue(io.body(3).startswith("Blocked by: #2."))
        self.assertIn(1, io.closed)
        self.assertEqual("not_planned", io.completed[1])
        ((n, text),) = io.comments
        self.assertEqual(1, n)
        self.assertIn("#2", text)
        self.assertIn((1, {"status": "Complete"}), io.cards)

    def test_a_duplicate_that_is_not_exact_labelled_or_higher_asks_the_owner_and_changes_nothing(self):
        shared = "Scenario: a thing\n  Given x\nCreates: scripts/a.py\nFiles area: scripts/a.py"
        cases = {
            "not exact": (shared + "\nScenario: other\n  Given w", shared, ()),
            "prefix": ("Scenario: a thing\n  Then it exits 1\nPriority: P2.\nFiles area: scripts/a.py", "Scenario: a thing\n  Then it exits 10\nPriority: P2.\nFiles area: scripts/a.py", ()),
            "security": (shared + "\nPriority: P2.", shared + "\nPriority: P1.", ("security",)),
            "higher": (shared + "\nPriority: P1.", shared + "\nPriority: P2.", ()),
        }
        for label, (dup, kept, labels) in cases.items():
            with self.subTest(label):
                self.forget()  # each case is a groom of its own, not a growth check
                io = GroomIo(_drain_case.issue(1, dup, labels=labels), _drain_case.issue(2, kept))
                self.reply = "VERDICT: groom\nDUPLICATE: #1 of #2 | same work"
                self.groom(io)
                self.assertEqual(([], []), (io.closed, io.writes))
                self.assertEqual(1, len(self.queued(1)))
                for item in self.queued(1):
                    cmd_owner.close(item["id"], "done")

    def test_an_oversized_story_in_a_repos_first_groom_gets_a_stage_0_and_is_blocked_behind_it(self):  # #2966
        self.assertEqual({}, settle_groom.recorded("o/r"))  # a repo adopted today, with no groom on record
        body = "Epic: #9\nBlocked by: none.\nPriority: P1. Size: L. Work type: Story.\nFiles area: scripts/a.py, scripts/b.py"
        io = GroomIo(_drain_case.issue(1, body))
        self.reply = "VERDICT: groom\nSTAGE: #1 | too big for one build"
        filed = []

        def file_story(slug, root, title, stage_body, gh, **kw):
            filed.append((slug, title, stage_body))
            return 50

        with mock.patch.object(settle_groom.intake, "file_story", side_effect=file_story):
            self.assertTrue(self.groom(io))
        ((slug, title, stage_body),) = filed
        self.assertEqual("o/r", slug)
        self.assertIn("Epic: #9", stage_body)
        self.assertIn("Size: S.", stage_body)
        self.assertIn("Change: edit scripts/a.py", stage_body)
        self.assertIn("Change: edit scripts/b.py", stage_body)
        self.assertEqual("Epic: #9\nBlocked by: #50.\nPriority: P1. Size: L. Work type: Story.\nFiles area: scripts/a.py, scripts/b.py", io.body(1))
        self.assertEqual([(1, {"status": "Backlog"})], io.cards)
        self.assertEqual([{"story": 1, "field": "Blocked by", "old": "none.", "new": "#50."},
                          {"story": 1, "field": "Status", "old": "Ready", "new": "Backlog"}], self.repo["changes"])
        self.assertEqual({1, 50}, {n for n, _ in io.comments})
        self.assertNotEqual({}, settle_groom.recorded("o/r"))

    def test_a_story_already_waiting_on_its_open_stage_0_is_not_staged_again(self):  # #2966
        body = "Epic: #9\nBlocked by: #50.\nPriority: P1. Size: L. Work type: Story.\nFiles area: scripts/a.py"
        io = GroomIo(_drain_case.issue(1, body), _drain_case.issue(50, "Epic: #9\nBlocked by: none.", title="Stage 0 of #1: Story 1"))
        self.reply = "VERDICT: groom\nSTAGE: #1 | too big for one build"
        with mock.patch.object(settle_groom.intake, "file_story") as filed:
            self.assertTrue(self.groom(io))
        filed.assert_not_called()
        self.assertEqual([], io.writes)
        self.assertEqual([], io.cards)
        self.assertEqual("Not staged: #1 already waits on an open stage 0.", self.said[-1])

    def test_a_story_that_fits_or_is_marked_unsplittable_gets_no_stage_0(self):  # #2966
        cases = {"XS": "Size: XS.", "S": "Size: S.", "M": "Size: M.",
                 "unsplittable": "Size: XL.\nUnsplittable: one builder must hold the whole migration."}
        for label, size_line in cases.items():
            with self.subTest(label):
                self.forget()
                io = GroomIo(_drain_case.issue(1, f"Epic: #9\nBlocked by: none.\nPriority: P1. {size_line} Work type: Story.\nFiles area: scripts/a.py"))
                self.reply = "VERDICT: groom\nSTAGE: #1 | too big"
                with mock.patch.object(settle_groom.intake, "file_story") as filed:
                    self.groom(io)
                filed.assert_not_called()
                self.assertEqual(([], []), (io.writes, io.cards))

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
        filed = []

        def file_story(slug, root, title, body, gh, **kw):
            filed.append((title, body, kw))
            return 60 + len(filed)

        with mock.patch.object(settle_groom.intake, "file_story", side_effect=file_story), \
                mock.patch.object(settle_groom, "check_body", return_value=[]):
            self.groom(io)
            self.assertEqual(["Stage 1 of #1: Big job", "Stage 2 of #1: Big job"], [t for t, _, _ in filed])
            self.assertEqual({"Backlog"}, {kw["status"] for _, _, kw in filed})
            self.assertIn("Epic: #9\nBlocked by: none.", filed[0][1])
            self.assertIn("Blocked by: #61.", filed[1][1])
            self.assertIn("#50", filed[1][1])
            self.history.append({**_drain_case.OWN, "number": 61, "state": "open", "title": "Stage 1", "body": "from stage 0 #50"})
            self.forget()
            self.groom(io)
        self.assertEqual(2, len(filed))

    def test_a_closed_plan_with_no_readable_table_queues_one_owner_line_and_files_nothing(self):  # #3079
        self.plan("No table here.")
        io = GroomIo(_drain_case.issue(7, "Priority: P1."))
        with mock.patch.object(settle_groom.intake, "file_story") as filed:
            self.groom(io)
            self.forget()
            self.groom(io)
        filed.assert_not_called()
        self.assertEqual(1, len(self.queued(50)))

    def test_anything_else_asks_the_owner_and_changes_nothing(self):
        io = GroomIo(_drain_case.issue(1, "Priority: P0."), _drain_case.issue(2, "Priority: P1."), _drain_case.issue(3, "Blocked by: #2.\nPriority: P2."))
        self.reply = "VERDICT: groom\nMOVE: #1 to P1 | cheaper\nUNBLOCK: #3 from #2 | done"
        self.groom(io)
        self.assertEqual([], io.writes)
        self.assertEqual(1, len(self.queued(1)))
        self.assertEqual(1, len(self.queued(3)))

    def test_left_alone_stories_and_one_changed_since_the_reviewer_read_it_get_no_write(self):
        io = GroomIo(_drain_case.issue(1, "Priority: P2.", labels=("epic",)), _drain_case.issue(2, "Priority: P2.", labels=("owner-action",)),
                     _drain_case.issue(3, "Priority: P2."), _drain_case.issue(4, "Priority: P2.", status="In Progress"),
                     {**_drain_case.issue(5, "Priority: P2."), "author_association": "NONE"}, _drain_case.issue(6, "Priority: P2."))
        io.claims.add(3)

        def edit():
            io.by(6)["body"] += " edited"
            return "VERDICT: groom\n" + "\n".join(f"MOVE: #{n} to P1 | x" for n in range(1, 7))
        self.reply = edit
        self.groom(io)
        self.assertEqual([], io.writes)
        self.assertEqual(6, sum("left alone" in s for s in self.said))
        self.assertTrue(any("changed since it was read" in s for s in self.said))

    def test_a_failed_groom_changes_nothing(self):
        io = GroomIo(_drain_case.issue(1, "Priority: P2."))
        for label, reply, may in (("no verdict", "I would move #1", True), ("usage limit", None, True),
                                  ("spending cap", "VERDICT: groom\nMOVE: #1 to P1 | x", False)):
            with self.subTest(label):
                self.forget()
                self.reply = reply
                self.groom(io, may=may)
                self.assertEqual(([], []), (io.writes, io.cards))
                self.assertEqual({}, settle_groom.recorded(io.slug))

    def test_a_sweep_that_fails_is_none_and_one_with_findings_lists_them(self):
        with mock.patch.object(settle_groom.subprocess, "run", return_value=subprocess.CompletedProcess([], 1, "", "gh failed")):
            self.assertIsNone(settle_groom.sweep_findings(self.repo))
        out = "dims: clean.\n\n1 finding(s) (advisory):\n  - [fields] #1 has no Size\n"
        with mock.patch.object(settle_groom.subprocess, "run", return_value=subprocess.CompletedProcess([], 1, out, "")):
            self.assertEqual(["[fields] #1 has no Size"], settle_groom.sweep_findings(self.repo))

    def test_the_reply_is_parsed_line_by_line_and_a_verdict_is_required(self):
        self.assertIsNone(settle_groom.groom_ops("MOVE: #1 to P1 | x"))
        self.assertEqual([], settle_groom.groom_ops("VERDICT: nothing"))
        ops = settle_groom.groom_ops("VERDICT: groom\nMOVE: #1 to P1 | a\nMOVE: nonsense\nASK: #2 | Keep it? | Keep")
        self.assertEqual([("MOVE", [1, "P1"]), ("ASK", [2])], [(o["op"], o["args"]) for o in ops])


class TestOneMoreJudgement(SettleStoppedCase):
    """#1659: with no run in progress, the answer's own command has the stopped story judged once more."""

    def test_the_answered_story_is_judged_once_more_with_the_answer_and_goes_back_to_ready(self):
        io_ = SettleIo([_drain_case.issue(1, "Do it.", status="Backlog"), _drain_case.issue(2, status="Backlog")])
        self.stop(1, f"{drain_story.POLICY}: a gate.")
        self.stop(2)
        cmd_owner.add("drain", "Story #1 waits on you: a gate", extra={"key": "policy-stop:o/r#1", "story": 1})
        self.settle(io_)
        question = next(i for i in self.queued() if i["key"] == "settle:o/r#1")
        del self.asked[:]
        self.replies["story-1"] = RETRY
        said = []
        judge = functools.partial(settle_stopped.judge_answer, say=said.append)
        real = functools.partial(settle_stopped.settle, review=self.review)
        with mock.patch.object(settle_stopped, "judge_answer", judge), mock.patch.object(settle_stopped, "settle", real), \
                mock.patch.object(settle_stopped.cmd_drain, "Io", return_value=io_), \
                mock.patch.object(settle_stopped.cmd_drain, "resolve_repo", return_value=settle_stopped.Path("/x/r")):
            self.assertEqual(0, answer(question)[0])
        self.assertEqual(["story-1"], [a[0] for a in self.asked])
        self.assertIn("The owner answered: Yes, allow it.", self.asked[0][2])
        self.assertIn("> The owner answered: Yes, allow it.", io_.notes[1][-1]["body"])
        self.assertEqual([(1, {"status": "Ready"})], io_.cards)
        self.assertEqual([], [i for i in self.queued() if i["story"] == 1])  # the drain's line for the same ask closed too
        self.assertEqual(["Judged #1 in o/r: retry."], said)

    def test_an_answer_about_a_repo_oliver_code_may_not_write_in_is_not_judged_and_one_line_says_why(self):  # #1744
        io_ = SettleIo([_drain_case.issue(1, status="Backlog")])
        io_.write_refusal = lambda: "this account cannot push to o/r"
        said = []
        with mock.patch.object(settle_stopped.cmd_drain, "Io", return_value=io_), \
                mock.patch.object(settle_stopped.cmd_drain, "resolve_repo", return_value=settle_stopped.Path("/x/r")):
            settle_stopped.judge_answer({"id": 3, "key": "settle:o/r#1", "step": "Q", "answer": "Yes."}, say=said.append)
        self.assertEqual(["#1 was not judged: this account cannot push to o/r. The answer stays on owner step #3."], said)
        self.assertEqual(([], 0, []), (io_.comments, io_.sent, self.asked))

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

    def test_a_stopped_story_in_backlog_or_ready_gets_one_reviewers_recommendation_and_reason(self):
        io = SettleIo([issue(1, "Do it.", status="Backlog"), issue(2), issue(3, status="In Progress")])
        io.notes[1] = said("Drain blocked: it failed.") + said("Claim\n- Session: drain\n- Time: x")
        for n in (1, 2, 3, 4):  # 4 is closed
            self.stop(n)
        self.replies["story-2"] = judgement(reason="y" * 700)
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
        self.assertTrue(body.startswith(drain_io.JUDGED))
        for part in ("Recommended: Split the story.", "Reason: It is too wide."):
            self.assertIn(part, body)
        self.assertIn("Reason: " + "y" * 600, io.comments[1][1])  # a reason past FIELD_CHARS is posted cut at 600
        self.assertNotIn("y" * 601, io.comments[1][1])
        self.assertEqual(([], [], "Do it.\nFiles area: scripts/story_1.py"), (getattr(io, "cards", []), self.queued(), io.issues[0]["body"]))

    def test_a_row_of_a_chat_another_repo_or_before_the_run_is_not_judged(self):
        io = SettleIo([issue(1), issue(2), issue(3)])
        self.stop(1, runner="chat")
        self.stop(2, slug="o/other")
        self.stop(3, at="2000-01-01T00:00:00Z")
        self.assertEqual(([], [], 0), (self.settle(io), self.asked, io.sent))

    def test_a_judged_story_that_stops_again_queues_one_owner_line_and_starts_no_reviewer(self):
        io = SettleIo([issue(1), issue(2)])
        io.notes[2] = said(f"{drain_io.JUDGED}, earlier.")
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
            self.assertEqual(([1], ["story-1"]), (self.settle(io), [a[0] for a in self.asked]))
        with self.subTest("the cards were already moved and a story can build"):
            io = answer(2, "Ready")
            self.assertEqual(([2], ["story-2"]), (self.settle(io), [a[0] for a in self.asked][1:]))
        with self.subTest("nothing can build, so the repo stays done and says why"):
            io = answer(3, "Backlog")
            self.replies["story-3"] = judgement("leave")
            self.assertEqual(([], ["o/r stays done: no story is Ready and can build after the answer."]), (self.settle(io), self.said[-1:]))
        with self.subTest("a judged answer is not read again"):
            self.assertEqual(([], 3), (self.settle(SettleIo([issue(1)])), len(self.asked)))
        with self.subTest("a review with no verdict keeps the answer and the policy line for the next run"):
            cmd_owner.close(cmd_owner.add("headsdown", "Story #4 needs your decision: keep?", extra={"key": "settle:o/r#4", "story": 4})["id"], answer="Yes, keep it.")
            cmd_owner.add("drain", "Story #4 waits on you.", extra={"key": "policy-stop:o/r#4"})
            io = SettleIo([issue(4, status="Backlog")])
            self.replies["story-4"] = {"verdict": "none", "text": "no reply"}
            self.assertEqual(([], {4}), (self.settle(io), set(settle_stopped.answers(self.repo, self.record["start"]))))
            self.assertEqual(["policy-stop:o/r#4"], [i["key"] for i in cmd_owner.open_items() if i.get("key") == "policy-stop:o/r#4"])
            self.replies["story-4"] = RETRY
            self.assertEqual(([4], []), (self.settle(io), [i["key"] for i in cmd_owner.open_items() if i.get("key") == "policy-stop:o/r#4"]))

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

    def test_a_policy_ask_is_queued_for_the_owner_whatever_the_verdict(self):
        io = SettleIo([issue(1, status="Backlog")])
        self.replies["story-1"] = RETRY
        self.stop(1, drain_story.policy_stop_comment({"rule": "triggers.deleteFiles", "gate": "", "finding": "", "file": ""}))
        self.assertEqual([], self.settle(io))
        (item,) = self.queued()
        self.assertEqual(("settle:o/r#1", "Build it again."), (item["key"], item["recommend"]))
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

    def test_a_leave_that_names_an_open_story_it_waits_on_adds_it_to_the_blocked_by_line_and_puts_the_card_on_ready(self):  # #2568
        io = RewriteIo(body=OLD_BODY, status="Backlog")
        io.issues.append(_drain_case.issue(2))
        self.replies["story-1"] = judgement(**{"waits on": "#2"})
        self.stop(1)
        self.assertEqual([1], self.settle(io))
        self.assertIn("Blocked by: #2.", io.body())
        self.assertEqual([(1, {"status": "Ready"})], io.cards)
        self.assertEqual("waits", self.repo["judgements"]["1"]["outcome"])
        self.assertIn("Its Blocked by line now names #2", io.comments[0][1])
        self.assertEqual([{"story": 1, "field": "Blocked by", "old": "none.", "new": "#2."}, {"story": 1, "field": "Status", "old": "Backlog", "new": "Ready"}],
                         self.repo["changes"])

    def test_a_retry_never_lifts_a_stop_only_the_owner_may_lift(self):
        saved = f"{drain_story.SAVED} story/1, which no drain lands by itself."
        for name, note, key in (("saved work", saved, ""), ("an open question", "", "policy-stop:o/r#1")):
            with self.subTest(name):
                self.repo.pop("judgements", None)
                io = SettleIo([issue(1, status="Backlog")])
                io.notes[1] = said(note) if note else []
                if key:
                    cmd_owner.add("drain", "Story #1 waits on you.", key=key)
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

    def test_a_repo_oliver_code_may_not_write_in_gets_no_reviewer_and_no_write_and_one_line_says_why(self):  # #1744
        io = SettleIo([issue(1)])
        io.write_refusal = lambda: "this account cannot push to o/r"
        self.stop(1)
        self.assertEqual([], self.settle(io))
        self.assertEqual(([], 0, {}), (self.asked, io.sent, self.repo["seen"]))
        self.assertEqual(["No stopped story of o/r is judged: this account cannot push to o/r."], self.said)
        self.assertUntouched(io)


if __name__ == "__main__":
    unittest.main()
