"""The settle pass of a stopped story (scripts/lib/settle_stopped.py): a judged rewrite, a split, the goal check and the backlog groom."""

import functools
import json
import os
import subprocess
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))  # so `-m unittest tests.test_settle_stopped` finds _support
from _support import REPO_ROOT, temp_dir  # noqa: E402
import test_drain  # noqa: E402  its fake drain and the helpers of the judging tests
from test_agent_loop import Scripted, reply  # noqa: E402  the scripted Claude Code and its reply
from _headsdown_case import answer  # noqa: E402  the owner's answer, as the heads down run records it

sys.path.insert(0, str(REPO_ROOT / "scripts"))
from lib import agent_loop, cmd_drain, cmd_owner, settle_stopped  # noqa: E402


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
    return test_drain.judgement(verdict, "", reason, **lines)


class RewriteIo(test_drain.SettleIo):
    """A SettleIo whose REST write replaces a story's body, as a fresh row, which each read of GitHub gives."""

    refuse = False

    def __init__(self, body=OLD_BODY, **story):
        super().__init__([test_drain.issue(1, body, **{"status": "Backlog", **story})])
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


class TestRewrite(unittest.TestCase):
    """#1657: a rewrite is checked by a second fake reviewer and applied."""

    setUp, stop, review, settle, queued = (vars(test_drain.SettleStopped)[name] for name in ("setUp", "stop", "review", "settle", "queued"))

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
                for part in (cmd_drain.JUDGED, "Reason: No build can know the name.", "Second reviewer: It asks no less."):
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
                 (after_epic("Removes tests: tests/test_thing.py::test_name"), "changes Removes tests"),
                 (after_epic("Renames: thing -> item"), "changes Renames"),
                 (after_epic("Creates:\nscripts/other.py"), "changes Creates"),
                 (put("tests.test_thing -q", "tests.test_other -q"), "changes the Check before landing section"),
                 (put("Scenario: Runs", "Scenario: Starts"), "drops the scenario Runs"),
                 (put("Files area: scripts/thing.py", "Files area: scripts/other.py"), "drops scripts/thing.py from the Files area"),
                 (put("scripts/thing.py", "scripts/thing.py, a.py, b.py, c.py, d.py, e.py"), "Files area names 6 code files"),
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
        for added in ("release", "permission", "spending", "deleting", "public change", "account change", "write outside the repos in scope"):
            self.assertIn(added, settle_stopped.CHECK_BRIEF)
        self.assertIn("names five code files at most", settle_stopped.JUDGE_BRIEF)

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
        for name, note, row in (("saved work", f"{cmd_drain.SAVED} story/1.", {}), ("a policy ask", "", {"reason": f"{cmd_drain.POLICY}: it asked."})):
            with self.subTest(name):
                io = RewriteIo()
                io.notes[1] = test_drain.said(note) if note else []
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


class TestSplit(unittest.TestCase):
    """#2042: a stop that reports items done keeps its finished part and files the rest as stories of at most 20 scenarios, and no reviewer starts for it."""

    setUp, stop, review, settle = (vars(test_drain.SettleStopped)[name] for name in ("setUp", "stop", "review", "settle"))

    def test_a_stop_reporting_items_done_is_split_and_a_stop_with_none_done_is_judged_as_before(self):
        scenarios = "".join(f"  Scenario: Runs {i}\n    Given a thing\n    When it runs\n    Then it prints {i}\n" for i in range(50))
        body = OLD_BODY.replace("  Scenario: Runs\n    Given a thing\n    When it runs\n    Then it prints a name that nothing can know\n", scenarios)
        io = test_drain.SettleIo([test_drain.issue(1, body, status="Backlog"), test_drain.issue(2, status="Backlog"), test_drain.issue(3, OLD_BODY, status="Backlog")])
        self.stop(1, reason="Drain blocked: the builder stopped.\n\nThe builder's report:\n5 of 50 items done, then it ran out of turns.")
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


class TestGoalCheck(unittest.TestCase):
    """#1658: a stub reviewer judges a run's stated goal once it ends, with the owner queue in a home of its own."""

    def setUp(self):
        mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(temp_dir(self))}).start()
        self.refusal = mock.patch.object(settle_stopped.gh_budget, "refusal", return_value="").start()
        mock.patch.object(settle_stopped, "landed_subjects", return_value=["Fix the P1 crash (#5)"]).start()
        mock.patch.object(agent_loop, "default_branch", return_value="main").start()
        self.git = mock.patch.object(settle_stopped, "gitfiles").start()
        self.git.run.return_value = subprocess.CompletedProcess([], 0, "", "")
        self.addCleanup(mock.patch.stopall)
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

    def queued(self):
        return [i for i in cmd_owner.items() if i["status"] == "open"]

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
        self.git.run.assert_any_call(Path("/x/r"), "worktree", "remove", "--force", mock.ANY, timeout=120)

    def test_not_met_queues_one_owner_line_and_changes_nothing_else(self):
        self.reply = {"verdict": "findings", "text": "VERDICT: not met\nEVIDENCE: No commit names a P1."}
        self.assertEqual({"verdict": "not met", "evidence": "No commit names a P1."}, self.check())
        self.assertEqual(1, len(self.queued()))
        self.assertIn("clear the P1s", self.queued()[0]["step"])
        self.assertEqual(f"goal:{int(self.record['start'])}", self.queued()[0]["key"])

    def test_no_goal_no_reviewer(self):
        self.assertEqual({"verdict": "", "evidence": "No goal was stated."}, self.check({**self.record, "goal": ""}))
        self.assertEqual([], self.asked)

    def test_the_spending_cap_or_a_hold_stops_the_reviewer(self):
        for record in ({**self.record, "cap_reached": True}, {**self.record, "limit": {"reset": None}}):
            with self.subTest(record=record):
                self.assertEqual("unknown", self.check(record)["verdict"])
        self.refusal.return_value = "GitHub's rate limit was hit."
        self.assertEqual("unknown", self.check()["verdict"])
        self.assertEqual([], self.asked)

    def test_a_reply_with_no_verdict_or_no_evidence_is_unknown(self):
        for text in ("I could not tell.", "VERDICT: met"):
            with self.subTest(text=text):
                self.reply = {"verdict": "findings", "text": text}
                self.assertEqual("unknown", self.check()["verdict"])
        self.reply = {"verdict": "none", "text": "usage limit"}
        self.assertEqual("unknown", self.check()["verdict"])


class GroomIo(test_drain.SettleIo):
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
        mock.patch.object(settle_stopped, "fleet_names", return_value=["secretproj", "r"]).start()
        mock.patch.object(settle_stopped.gh_budget, "refusal", return_value="").start()
        mock.patch.dict(agent_loop.STORY_SLUG).start()
        self.addCleanup(mock.patch.stopall)
        self.repo = {"name": "r", "slug": "o/r", "path": "/repo"}
        self.record = {"start": time.time() - 60, "repos": [self.repo]}
        self.asked, self.reply, self.said = [], "VERDICT: nothing", []

    def review(self, task, cwd, session, tail, **kw):
        self.asked.append((task, tail))
        text = self.reply() if callable(self.reply) else self.reply
        return {"verdict": "none", "text": "usage limit", "usage_limit": True} if text is None else {"verdict": "findings", "text": text}

    def groom(self, io, may=True, findings=()):
        return settle_stopped.groom(self.repo, io, lambda: may, review=self.review, sweep=lambda repo: list(findings), say=self.said.append)

    def queued(self, n):
        return [i for i in cmd_owner.items() if i["status"] == "open" and i.get("key") == f"groom:o/r#{n}"]

    def test_the_start_grooms_once_with_the_own_stories_and_the_findings(self):
        io = GroomIo(test_drain.issue(1, "Priority: P1."), test_drain.issue(2, "Priority: P2."))
        self.assertTrue(self.groom(io, findings=["[fields] #2 has no Size"]))
        ((task, tail),) = self.asked
        self.assertIn("Story #1:", task)
        self.assertIn("Story #2:", task)
        self.assertIn("[fields] #2 has no Size", tail)
        self.assertEqual(2, self.repo["groom"]["count"])

    def test_a_repo_oliver_code_may_not_write_in_is_not_groomed_and_a_later_call_grooms_it(self):  # #1744
        io = GroomIo(test_drain.issue(1, "Priority: P1."))
        io.write_refusal = lambda: "this account cannot push to o/r"
        self.reply = "VERDICT: groom\nASK: #1 | Keep it? | Keep"
        self.assertFalse(self.groom(io))
        self.assertEqual(([], [], [], {}), (self.asked, io.writes, self.queued(1), self.repo["groom"]))
        self.assertEqual(["The backlog of o/r is not groomed: this account cannot push to o/r."], self.said)
        io.write_refusal = lambda: ""
        self.assertTrue(self.groom(io))

    def test_a_first_groom_without_a_budget_is_not_spent(self):  # #1869
        io = GroomIo(test_drain.issue(1, "Priority: P1."))
        self.assertEqual((False, True, 1), (self.groom(io, may=False), self.groom(io), len(self.asked)))

    def test_a_backlog_that_grows_by_a_quarter_is_groomed_once_more_and_no_more(self):
        io = GroomIo(*(test_drain.issue(n, "Priority: P1.") for n in range(1, 5)))
        self.groom(io)
        self.assertFalse(self.groom(io), "no growth, so no groom")
        io.issues.append(test_drain.issue(5, "Priority: P1."))
        self.assertTrue(self.groom(io), "4 grew to 5, a quarter")
        io.issues.extend(test_drain.issue(n, "Priority: P1.") for n in range(6, 9))
        self.assertFalse(self.groom(io), "one growth groom only, in the run")
        self.assertEqual(2, len(self.asked))

    def test_a_move_between_p1_and_p2_changes_the_body_line_and_the_card_together(self):
        io = GroomIo(test_drain.issue(1, "Priority: P2. Size: S. Work type: Story."))
        self.reply = "VERDICT: groom\nMOVE: #1 to P1 | it is next"
        self.groom(io)
        self.assertIn("Priority: P1.", io.body(1))
        self.assertEqual([(1, {"priority": "P1"})], io.cards)
        self.assertEqual([{"story": 1, "field": "Priority", "old": "P2", "new": "P1"}], self.repo["changes"])

    def test_a_blocker_is_added_and_a_completed_one_is_removed(self):
        io = GroomIo(test_drain.issue(1, "Blocked by: none.\nPriority: P1."), test_drain.issue(2, "Priority: P1."),
                     test_drain.issue(3, "Blocked by: #4.\nPriority: P2."))
        io.closed.append(4)
        io.completed[4] = "completed"
        self.reply = "VERDICT: groom\nBLOCK: #1 by #2 | it needs it\nUNBLOCK: #3 from #4 | it landed"
        self.groom(io)
        self.assertTrue(io.body(1).startswith("Blocked by: #2."))
        self.assertTrue(io.body(3).startswith("Blocked by: none."))
        self.assertEqual([{"story": 1, "field": "Blocked by", "old": "none.", "new": "#2."},
                          {"story": 3, "field": "Blocked by", "old": "#4.", "new": "none."}], self.repo["changes"])

    def test_an_exact_duplicate_repoints_its_waiting_story_then_closes_as_not_planned_with_a_comment(self):
        shared = ("Scenario: a thing\n  Given x\n  When y\n  Then z\n"
                  "Removes tests: test_a\nCreates: scripts/a.py\nFiles area: scripts/a.py")
        io = GroomIo(test_drain.issue(1, shared + "\nPriority: P2."), test_drain.issue(2, shared + "\nScenario: more\n  Given q\nPriority: P1."),
                     test_drain.issue(3, "Blocked by: #1.\nPriority: P1."))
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
            "security": (shared + "\nPriority: P2.", shared + "\nPriority: P1.", ("security",)),
            "higher": (shared + "\nPriority: P1.", shared + "\nPriority: P2.", ()),
        }
        for label, (dup, kept, labels) in cases.items():
            with self.subTest(label):
                self.repo.pop("groom", None)  # each case is a groom of its own, not a growth check
                io = GroomIo(test_drain.issue(1, dup, labels=labels), test_drain.issue(2, kept))
                self.reply = "VERDICT: groom\nDUPLICATE: #1 of #2 | same work"
                self.groom(io)
                self.assertEqual(([], []), (io.closed, io.writes))
                self.assertEqual(1, len(self.queued(1)))
                for item in self.queued(1):
                    cmd_owner.close(item["id"], "done")

    def test_anything_else_asks_the_owner_and_changes_nothing(self):
        io = GroomIo(test_drain.issue(1, "Priority: P0."), test_drain.issue(2, "Priority: P1."), test_drain.issue(3, "Blocked by: #2.\nPriority: P2."))
        self.reply = "VERDICT: groom\nMOVE: #1 to P1 | cheaper\nUNBLOCK: #3 from #2 | done"
        self.groom(io)
        self.assertEqual([], io.writes)
        self.assertEqual(1, len(self.queued(1)))
        self.assertEqual(1, len(self.queued(3)))

    def test_left_alone_stories_get_no_write(self):
        io = GroomIo(test_drain.issue(1, "Priority: P2.", labels=("epic",)), test_drain.issue(2, "Priority: P2.", labels=("owner-action",)),
                     test_drain.issue(3, "Priority: P2."), test_drain.issue(4, "Priority: P2.", status="In Progress"),
                     {**test_drain.issue(5, "Priority: P2."), "author_association": "NONE"}, test_drain.issue(6, "Priority: P2."))
        io.claims.add(3)
        self.reply = "VERDICT: groom\n" + "\n".join(f"MOVE: #{n} to P1 | x" for n in range(1, 6))
        self.groom(io)
        self.assertEqual([], io.writes)
        self.assertEqual(5, sum("left alone" in s for s in self.said))

    def test_a_story_changed_since_the_reviewer_read_it_is_left_alone(self):
        io = GroomIo(test_drain.issue(6, "Priority: P2."))

        def edit():
            io.by(6)["body"] += " edited"
            return "VERDICT: groom\nMOVE: #6 to P1 | x"
        self.reply = edit
        self.groom(io)
        self.assertEqual([], io.writes)
        self.assertTrue(any("changed since it was read" in s for s in self.said))

    def test_a_failed_groom_changes_nothing(self):
        io = GroomIo(test_drain.issue(1, "Priority: P2."))
        for label, reply, may in (("no verdict", "I would move #1", True), ("usage limit", None, True),
                                  ("spending cap", "VERDICT: groom\nMOVE: #1 to P1 | x", False),
                                  ("private repo", "VERDICT: groom\nMOVE: #1 to P1 | see secretproj", True)):
            with self.subTest(label):
                self.repo.pop("groom", None)
                self.reply = reply
                self.groom(io, may=may)
                self.assertEqual(([], []), (io.writes, io.cards))

    def test_a_sweep_that_fails_is_none_and_one_with_findings_lists_them(self):
        with mock.patch.object(settle_stopped.subprocess, "run", return_value=subprocess.CompletedProcess([], 1, "", "gh failed")):
            self.assertIsNone(settle_stopped.sweep_findings(self.repo))
        out = "dims: clean.\n\n1 finding(s) (advisory):\n  - [fields] #1 has no Size\n"
        with mock.patch.object(settle_stopped.subprocess, "run", return_value=subprocess.CompletedProcess([], 1, out, "")):
            self.assertEqual(["[fields] #1 has no Size"], settle_stopped.sweep_findings(self.repo))

    def test_the_reply_is_parsed_line_by_line_and_a_verdict_is_required(self):
        self.assertIsNone(settle_stopped.groom_ops("MOVE: #1 to P1 | x"))
        self.assertEqual([], settle_stopped.groom_ops("VERDICT: nothing"))
        ops = settle_stopped.groom_ops("VERDICT: groom\nMOVE: #1 to P1 | a\nMOVE: nonsense\nASK: #2 | Keep it? | Keep")
        self.assertEqual([("MOVE", [1, "P1"]), ("ASK", [2])], [(o["op"], o["args"]) for o in ops])


class TestOneMoreJudgement(unittest.TestCase):
    """#1659: with no run in progress, the answer's own command has the stopped story judged once more."""

    setUp, stop, review, queued = (vars(test_drain.SettleStopped)[name] for name in ("setUp", "stop", "review", "queued"))

    def settle(self, io_):
        return settle_stopped.settle(self.record, self.repo, io_, lambda *_: True, review=self.review, say=lambda _: None)

    def test_the_answered_story_is_judged_once_more_with_the_answer_and_goes_back_to_ready(self):
        io_ = test_drain.SettleIo([test_drain.issue(1, "Do it.", status="Backlog"), test_drain.issue(2, status="Backlog")])
        self.stop(1, f"{settle_stopped.cmd_drain.POLICY}: a gate.")
        self.stop(2)
        cmd_owner.add("drain", "Story #1 waits on you: a gate", extra={"key": "policy-stop:o/r#1", "story": 1})
        self.settle(io_)
        question = next(i for i in self.queued() if i["key"] == "settle:o/r#1")
        del self.asked[:]
        self.replies["story-1"] = test_drain.RETRY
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
        io_ = test_drain.SettleIo([test_drain.issue(1, status="Backlog")])
        io_.write_refusal = lambda: "this account cannot push to o/r"
        said = []
        with mock.patch.object(settle_stopped.cmd_drain, "Io", return_value=io_), \
                mock.patch.object(settle_stopped.cmd_drain, "resolve_repo", return_value=settle_stopped.Path("/x/r")):
            settle_stopped.judge_answer({"id": 3, "key": "settle:o/r#1", "step": "Q", "answer": "Yes."}, say=said.append)
        self.assertEqual(["#1 was not judged: this account cannot push to o/r. The answer stays on owner step #3."], said)
        self.assertEqual(([], 0, []), (io_.comments, io_.sent, self.asked))

    def test_a_run_judges_an_answer_once(self):
        io_ = test_drain.SettleIo([test_drain.issue(1, status="Backlog")])
        self.stop(1)
        self.replies["story-1"] = test_drain.OWNER_ASK
        self.settle(io_)
        with mock.patch.object(settle_stopped, "judge_answer"):
            answer(self.queued()[0])
        self.replies["story-1"] = test_drain.judgement()
        self.settle(io_)
        self.settle(io_)
        self.assertEqual(2, len(self.asked))
        self.assertEqual("leave", self.repo["judgements"]["1"]["outcome"])


if __name__ == "__main__":
    unittest.main()
