"""The owner queue refuses a step with no attempt behind it and summarizes the open steps (#629). A chat starts a heads down run, is asked its questions and
records the answers (#1659)."""

import contextlib
import functools
import io
import os
import sys
import time
import types
import unittest
from unittest import mock

from _maintain_case import EveryStepDecides
from _support import HomeCase, quiet, scratch_repo, started, temp_dir
from _headsdown_case import FakeDrains, HeadsDownCase, ask, answer  # the fake heads down run and the questions it queues
from lib import board_api, cmd_headsdown, cmd_owner, failure_log, maintain, owner_queue, settle_stopped
from lib import health_standards, story_state
from lib.health_standards import stale_hook_text


class Terminal(io.StringIO):
    """Standard input that reads like a terminal, so the owner's confirmation can be typed in a test."""

    def isatty(self):
        return True


class TestOwnerQueue(unittest.TestCase):
    def test_queue_keeps_real_attempts_and_reports_the_week(self):
        home = temp_dir(self)
        with mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(home)}):
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(0, cmd_owner.command_owner(["summary"]))
                self.assertEqual(1, cmd_owner.command_owner(["add", "--session", "s1", "--step", "Install"]))
                self.assertEqual(1, cmd_owner.command_owner(["add", "--session", "s1", "--step", "x", "--command", "ls", "--decision", "permission"]))
                self.assertEqual(0, cmd_owner.command_owner(
                    ["add", "--session", "s1", "--step", "Enter the key", "--command", "gh auth login", "--error", "refused", "--decision", "permission"]))
                self.assertEqual(0, cmd_owner.command_owner(["add", "--session", "s2", "--step", "Pick a price", "--decision", "spending"]))
                self.assertEqual(0, cmd_owner.command_owner(["done", "2"]))
                self.assertEqual(1, cmd_owner.command_owner(["done", "2"]))
            text = cmd_owner.summary()
            self.assertIn("1 open, 2 added and 1 done", text)
            self.assertIn("gh auth login", text)
            self.assertNotIn("Pick a price", text)
            self.assertEqual(2, len(owner_queue.items()))
            owner_queue._append({"id": 99, "status": "done"})  # a row with no created line no longer breaks summary (#1901)
            self.assertIn("1 open, 2 added and 1 done", cmd_owner.summary())
            self.assertEqual(0, quiet(cmd_owner.command_owner, ["done", "1"])[0])  # closes the open command step by id
            queue = owner_queue.path()
            with queue.open("a", encoding="utf-8") as fh:
                fh.write("not json\n")  # a line no reader takes stays through a cut
            owner_queue._append({"id": 50, "status": "done", "closed": "2020-01-01T00:00:00"})
            self.assertTrue(owner_queue.compact())
            self.assertIn("not json", queue.read_text())
            self.assertEqual((0o600, True), (queue.stat().st_mode & 0o777, '"v": 1' in queue.read_text()))

    def test_a_repeated_key_is_queued_once_and_a_block_closes_on_one_answer(self):
        started(self, mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(temp_dir(self))}))
        first =owner_queue.add("s1", "Allow it", "ls", "denied", extra={"resolve": {}}, key="k", decision="permission")
        self.assertIsNone(owner_queue.add("s1", "Allow it", "ls", "denied", extra={"resolve": {}}, key="k", decision="permission"))
        self.assertEqual(1, sum(i.get("key") == "k" for i in owner_queue.items()))
        for n in range(3):  # three lines of one kind are one block, and one answer closes all of them (#2009)
            quiet(cmd_owner.command_owner, ["add", "--session", "s3", "--step", f"maintain branches: branch {n} is behind", "--decision", "deleting"])
        self.assertIn("maintain-branches: 3 open. One answer closes them all: olivercode owner done maintain-branches", cmd_owner.summary())
        self.assertEqual(0, quiet(cmd_owner.command_owner, ["done", "maintain-branches", "--answer", "Backlog"])[0])
        self.assertEqual(["Backlog"] * 3, [i["answer"] for i in owner_queue.items() if i.get("step", "").startswith("maintain branches:")])
        self.assertEqual("After-landing-step-pending-for-story-#N", cmd_owner.kind({"step": "After-landing step pending for story #7: read it"}))  # #2593
        self.assertEqual(1, quiet(cmd_owner.command_owner, ["done", "maintain-branches", "--answer", "Backlog"])[0])
        self.assertEqual(0, quiet(cmd_owner.command_owner, ["done", str(first["id"])])[0])
        self.assertEqual("Owner queue: 0 open, 4 added and 4 done in the last seven days. Nothing waits on you.", cmd_owner.summary())  # an empty queue is one line


    def test_a_keyed_line_closes_once_its_cause_clears_and_a_new_block_queues_again(self):  # #2589
        started(self, mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(temp_dir(self))}))
        owner_queue.add("a", "Drain waits on you: the installed checkout is edited", key="checkout-blocked", decision="permission")
        owner_queue.close_key("checkout-blocked", "the installed checkout can take a landing again")
        self.assertEqual([], owner_queue.open_items())
        self.assertEqual(["the installed checkout can take a landing again"], [i["reason"] for i in owner_queue.items() if i["status"] == "done"])
        self.assertIsNotNone(owner_queue.add("a", "Drain waits on you: the installed checkout is edited", key="checkout-blocked", decision="permission"))  # a new block queues again


class TestHooksOwnerLine(unittest.TestCase):
    """#1798: one owner line asks about every worktree whose commit hooks differ, and the earlier per-worktree lines close."""

    def setUp(self):
        self.home = temp_dir(self)
        started(self, mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(self.home)}))
        self.cfg = mock.Mock(root=temp_dir(self))
        started(self, mock.patch.object(maintain, "DECISION", EveryStepDecides()))

    def run_daily(self, problems):
        """One daily run's owner work: close what it no longer reports, then queue its one hooks line. Returns the report it prints."""
        maintain._close_gone(self.cfg, {"hooks"}, problems)
        return quiet(maintain.report, problems, True)[1]

    def open_steps(self):
        return [i["step"] for i in owner_queue.open_items()]

    def test_one_line_names_every_differing_worktree_and_replaces_the_per_worktree_lines(self):
        paths = ["/w/app", "/w/api", "/w/tool"]
        texts = [stale_hook_text(path, "hooks.py changed on origin/main") for path in paths]
        for text in texts:
            owner_queue.add("maintain", f"maintain hooks: {text}", decision="permission")
        report = self.run_daily([maintain.Problem("hooks", text) for text in texts])
        [step] = self.open_steps()
        self.assertTrue(all(path in step for path in paths))
        self.assertIn("`olivercode worktree fix", step)
        self.assertEqual(1, report.count("Recommend:"))  # one printed decision for all worktrees
        self.assertEqual({maintain.GONE_REASON}, {i["reason"] for i in owner_queue.items() if i["status"] == "done"})

        answered = owner_queue.open_items()[0]["id"]
        owner_queue.close(answered, answer="Rebase them")
        count = len(owner_queue.items())
        self.run_daily([maintain.Problem("hooks", text) for text in texts])  # the same places still differ
        self.assertEqual([], self.open_steps())
        self.assertEqual(count, len(owner_queue.items()))  # nothing new is queued

        new = stale_hook_text("/w/new", "hooks.py changed on origin/main")
        self.run_daily([*(maintain.Problem("hooks", text) for text in texts), maintain.Problem("hooks", new)])
        [step] = self.open_steps()
        self.assertIn("/w/new", step)
        self.assertTrue(any(i.get("gone") for i in owner_queue.items() if i["id"] == answered))

        self.run_daily([])  # nothing differs any more
        self.assertEqual([], self.open_steps())

    def test_a_failed_hooks_read_keeps_the_line_open(self):
        step = "maintain hooks: /w/app runs commit hooks older than origin/main (hooks.py changed on origin/main)."
        owner_queue.add("maintain", step, decision="permission")
        with mock.patch.object(maintain.placement, "worktrees", side_effect=OSError("git is gone")):
            problems = maintain.check_worktree_hooks(self.cfg)
        self.assertTrue(problems[0].unread)
        self.run_daily(problems)
        self.assertEqual([step], self.open_steps())

    def test_a_missing_base_ref_is_one_hooks_problem(self):
        bare = scratch_repo(temp_dir(self, resolve=True), branch="main")
        with mock.patch.object(maintain.placement, "worktrees", return_value=[]), mock.patch.object(health_standards, "OC_ROOT", bare):
            [problem] = maintain.check_worktree_hooks(self.cfg)
            self.assertEqual(("hooks", health_standards.hooks_not_compared_text()), (problem.step, problem.text))
            self.assertIn("not compared", problem.text)


class TestPreparedOwnerSteps(unittest.TestCase):
    def setUp(self):
        started(self, mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(temp_dir(self))}))

    def run_cmd(self, *argv):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = cmd_owner.command_owner(list(argv))
        return code, buf.getvalue()

    def test_an_allowed_skip_is_kept_for_its_story_and_a_headless_session_cannot_approve_it(self):
        owner_queue.add("s1", "Answer the question about story #7", extra={"story": 7, "repo": "a"}, decision="permission")
        owner_queue.add("s1", "Answer the question about story #8", extra={"story": 8, "repo": "a"}, decision="permission")
        with mock.patch.dict(os.environ, {"OLIVERCODE_HEADLESS": "1"}):
            self.assertEqual(1, self.run_cmd("done", "1", "--answer", "yes", "--allow-skip", "tests/test_a.py")[0])
        self.assertEqual(set(), owner_queue.skip_allowed(7, "a"))
        self.assertEqual(1, len(owner_queue.open_items()) - 1)
        with mock.patch.dict(os.environ, {"OLIVERCODE_HEADLESS": "0"}), mock.patch.object(sys, "stdin", io.StringIO("1\n")):
            self.assertEqual(1, self.run_cmd("done", "1", "--answer", "yes", "--allow-skip", "tests/test_a.py")[0])  # no terminal to confirm at
        with mock.patch.dict(os.environ, {"OLIVERCODE_HEADLESS": "0"}), mock.patch.object(sys, "stdin", Terminal("2\n")):
            self.assertEqual(1, self.run_cmd("done", "1", "--answer", "yes", "--allow-skip", "tests/test_a.py")[0])  # a wrong number is refused
        with mock.patch.dict(os.environ, {"OLIVERCODE_HEADLESS": "0"}), mock.patch.object(sys, "stdin", Terminal("1\n")):
            self.assertEqual(0, self.run_cmd("done", "1", "--answer", "yes", "--allow-skip", "tests/test_a.py")[0])
        self.assertEqual(({"tests/test_a.py"}, set()), (owner_queue.skip_allowed(7, "a"), owner_queue.skip_allowed(8, "a") | owner_queue.skip_allowed(7, "b")))

    def test_a_prepared_step_names_its_tab_and_what_happens_after_submit(self):
        code, _ = self.run_cmd("add", "--session", "s1", "--step", "Create the Kit account",
                               "--tab", "https://app.kit.com/signup", "--after", "queues the first newsletter",
                               "--check", "the Kit API account endpoint", "--decision", "account change")
        self.assertEqual(0, code)
        _, listed = self.run_cmd("list")
        self.assertIn("https://app.kit.com/signup", listed)
        self.assertIn("queues the first newsletter", listed)
        code, closed = self.run_cmd("done", "1")
        self.assertEqual(0, code)
        self.assertIn("Resume: check the result in the Kit API account endpoint", closed)
        self.assertIn("queues the first newsletter", closed)

    def test_a_secret_or_a_half_prepared_step_is_refused_and_nothing_is_written(self):
        for argv in (["--step", "Sign up", "--tab", "https://x.test", "--after", "go on", "--check", "password=hunter2"],
                     ["--step", "Pay with 4242 4242 4242 4242", "--tab", "https://x.test", "--after", "go on"],
                     ["--step", "Sign up", "--tab", "https://x.test"],
                     ["--step", "Sign up", "--after", "go on"],
                     ["--step", "Pick a price", "--check", "the price page"],
                     ["--step", "Sign up", "--tab", "https://x.test", "--after", "go on", "--command", "ls", "--error", "no"],
                     ["--step", "Pick a price", "--decision", "status"],  # not one of the owner decisions
                     ["--step", " ".join(["word"] * 41), "--decision", "permission"],  # a question of more than 40 words (#2358)
                     ["--step", "ghp_" + "a" * 36, "--decision", "permission"],  # a bare vendor token, with no label, is refused as a labelled one is
                     ["--step", "sk-ant-api03-" + "b" * 20, "--decision", "permission"],
                     ["--step", "AKIA" + "Q" * 16, "--decision", "permission"],
                     ["--step", "xoxb-" + "1" * 12 + "-abcdef", "--decision", "permission"],
                     ["--step", "AIza" + "c" * 35, "--decision", "permission"],
                     ["--step", "github_pat_" + "d" * 22, "--decision", "permission"]):
            code, out = self.run_cmd("add", "--session", "s1", *argv, *([] if "--decision" in argv else ["--decision", "permission"]))
            self.assertEqual(1, code, argv)
            self.assertIn("Refused", out)
        self.assertEqual(1, self.run_cmd("add", "--session", "s1", "--step", "Pick a price")[0])  # no decision named
        self.assertEqual([], owner_queue.items())
        item = owner_queue.add("s1", "Cut the release", decision="release")  # the three decision scenarios
        self.assertEqual([item["id"]], [i["id"] for i in owner_queue.open_items()])
        self.assertIsNone(owner_queue.add("s1", "Story #4 waits on you: a status", command="ls", error="denied", decision=None))
        self.assertTrue(any("Story #4 waits on you" in reason for *_, reason in failure_log.entries()))
        with self.assertRaisesRegex(ValueError, "release, permission, spending, deleting, public change, account change, outside write"):
            owner_queue.add("s1", "Story #4 status", decision="status")
        self.assertEqual(1, len(owner_queue.items()))

    def test_a_keyword_secret_is_refused_whatever_its_case_or_prefix(self):
        for step in ("verification code: 123456", "OTP code: 4411", "passcode: 99182", "api_key=abc123", "my_password: hunter2", "card 4111 1111 1111 1111"):
            with self.assertRaisesRegex(ValueError, "a step never holds a password, card number, key or code"):
                owner_queue.add("s1", step, decision="permission")
        self.assertEqual([], owner_queue.items())
        for step in ("exit code: 1, code=128, at 1795752229000",
                     "branches: OliverCode: 1 unmerged branch(es) older than 24 hours with no worktree: story/594"):
            self.assertEqual("open", owner_queue.add("s2", step, decision="permission")["status"])
        self.assertEqual(2, len(owner_queue.items()))


class TestOwnerAnswer(HeadsDownCase):
    def test_the_line_closes_with_the_answer_and_a_secret_is_refused(self):  # #1659
        item = owner_queue.add("s1", "Pick a price", decision="permission")
        for bad in ("password: hunter2", " "):
            self.assertEqual(1, answer(item, bad)[0], bad)
        self.assertEqual("open", owner_queue.items()[0]["status"])
        with mock.patch.object(settle_stopped, "settle", side_effect=AssertionError("no story to judge")):
            self.assertEqual(0, answer(item, "Nine\ndollars.")[0])
        self.assertEqual(("done", "Nine dollars."), (owner_queue.items()[0]["status"], owner_queue.items()[0]["answer"]))

    def test_a_step_whose_fix_is_a_command_reads_it_as_its_recommendation_unless_it_has_one(self):
        owner_queue.add("maintain", "maintain branches: a setting is off. Fix: `git config a b`", decision="permission")
        owner_queue.add("s1", "Pick a price. Fix: `later`", extra={"recommend": "Ten."}, decision="permission")
        owner_queue.add("s1", "Pick a colour", decision="permission")
        recs = [i.get("recommend") for i in owner_queue.items()]
        self.assertEqual(["git config a b", "Ten.", None], recs)

    def test_the_run_judges_an_answered_story_between_drains_and_starts_its_repo_again(self):
        def answered(io_):
            answer(ask())
            io_.back = {"a": [7]}
            return False

        class Judging(FakeDrains):
            def settle(self, record, repo, may_review):
                return self.back.pop(repo["name"], []) if settle_stopped.answers(repo, record["start"]) else []

        io_ = Judging(ticks=[lambda io_: False, lambda io_: False, answered])  # `a` is done by the time the answer comes, during `b`'s third drain
        io_.plan = {"b": [(1, 0), (0, 0)]}
        out = []
        with mock.patch.object(settle_stopped, "judge_answer", functools.partial(settle_stopped.judge_answer, say=out.append)):
            self.run_it(io_)
        self.assertEqual(["a", "b", "a", "b", "b", "a"], io_.started())
        self.assertEqual(["The heads down run judges #7 once more between its drains."], out)

    def test_an_answer_given_during_the_runs_last_pass_is_judged_before_it_ends(self):  # #1659
        said, judged = [], []

        class Judging(FakeDrains):
            def settle(self, record, repo, may_review):
                found = settle_stopped.answers(repo, record["start"]).values()
                if repo["name"] == "b" and not owner_queue.items():
                    answer(ask(7, "o/b"))  # after `b`'s drain was taken in, so the look between drains judges it
                for item in found:
                    repo.setdefault("answers", []).append(item["id"])
                    judged.append(item["story"])
                    if item["story"] == 7:
                        answer(ask(8, "o/a"))  # `a` was already passed in this look
                return []

        io_ = Judging()
        with mock.patch.object(settle_stopped, "judge_answer", functools.partial(settle_stopped.judge_answer, say=said.append)):
            record = self.run_it(io_)
        self.assertEqual([7, 8], judged)
        self.assertEqual([f"The heads down run judges #{n} once more between its drains." for n in (7, 8)], said)
        self.assertTrue(record["answers_closed"])

    def test_owner_done_judges_for_a_run_closed_to_answers_and_never_for_one_at_its_cap(self):  # #1659
        self.start(FakeDrains())
        for state, judges, part in (({"cap_reached": True}, 0, "spending cap is reached"), ({"cap_reached": True, "answers_closed": True}, 0, "spending cap"),
                                    ({"answers_closed": True}, 1, "was not judged")):
            cmd_headsdown.write({**cmd_headsdown.read(), "cap_reached": False, "pid": os.getpid(), "beat": time.time(), **state})
            said = []
            with mock.patch.object(settle_stopped, "settle") as settle:
                settle_stopped.judge_answer({**ask(), "answer": "Yes."}, say=said.append)
            self.assertEqual((judges, True), (settle.call_count, part in said[0]), state)

    def test_an_ending_run_still_judges_an_answer_but_never_past_its_cap(self):
        record = {"why": cmd_headsdown.TIME_REACHED, "cap_reached": False, "cap": 1.0, "spent": 0.0, "until": None, "repos": [], "start": 0, "beat": 0}
        io_ = FakeDrains()
        self.assertEqual((False, True), tuple(cmd_headsdown.may_review(io_, record, set(), "", answered) for answered in (False, True)))
        self.assertFalse(cmd_headsdown.may_review(io_, record, set(), "usage limit", True))
        record["cap_reached"] = True
        self.assertFalse(cmd_headsdown.may_review(io_, record, set(), "", True))



class TestClosedStoryLines(HomeCase):
    def test_a_question_closes_once_its_story_closed_and_stays_open_while_it_is_open_or_unreadable(self):
        for key in ("settle:o/r#2", "groom:o/r#2"): owner_queue.add("s1", "Answer the question about story #2", key=key, decision="permission")
        for state, closed in (("open", 0), ("unreadable", 0), ("closed", 2)):
            with self.subTest(state=state), mock.patch.object(board_api, "epic_state", return_value=state) as read:
                self.assertEqual(closed, maintain.close_resolved())
                read.assert_called_with("o/r", 2)
                _, listed = quiet(cmd_owner.command_owner, ["list"])  # owner list drops a closed story's question and keeps the others (#3717)
                self.assertEqual(state != "closed", "story #2" in listed)
        answers = [i["answer"] for i in owner_queue.items() if i["status"] == "done"]
        self.assertEqual(2, sum("Closed: the story it waits on is closed" in a for a in answers))
        self.assertEqual(["its story closed"] * 2, [i["reason"] for i in owner_queue.items() if i["status"] == "done"])
        self.assertEqual([], owner_queue.open_items())

    def test_an_answer_closes_only_the_policy_stop_line_of_its_story(self):
        for key in ("policy-stop:o/r#2", "groom:o/r#2"): owner_queue.add("s1", "Story #2 waits", key=key, decision="permission")
        story_state.move(story_state.Story(types.SimpleNamespace(slug="o/r"), 2, "owner-waits"), "settled", "test", reason="Answered.")
        self.assertEqual(["groom:o/r#2"], [i["key"] for i in owner_queue.open_items()])

    def test_a_closed_storys_policy_stop_leaves_the_list_and_another_storys_stays(self):
        for key in ("policy-stop:o/r#2", "policy-stop:o/r#3"): owner_queue.add("s1", "Story waits", key=key, decision="permission")
        io = types.SimpleNamespace(slug="o/r", repo=types.SimpleNamespace(name="r"), release=lambda *a: None)
        with mock.patch.object(story_state, "release", return_value=True):
            story_state.move(story_state.Story(io, 2, "landing"), "closed", "test")
        self.assertEqual(["policy-stop:o/r#3"], [i["key"] for i in owner_queue.open_items()])

    def test_a_held_close_closes_the_policy_stop_only_once_the_close_succeeded(self):
        owner_queue.add("s1", "Story waits", key="policy-stop:o/r#2", decision="permission")
        io = types.SimpleNamespace(slug="o/r", repo=types.SimpleNamespace(name="r"), release=lambda *a: None)
        held = ("/wt", "why", "stage")
        for closed, left in ((False, 1), (True, 0)):
            with mock.patch.object(story_state, "close", return_value=(closed, "refused")):
                story_state.move(story_state.Story(io, 2, "close-waits"), "closed", "test", held=held)
            self.assertEqual(left, len(owner_queue.open_items()))

    def test_an_after_landing_step_stays_open_when_its_story_closes(self):
        owner_queue.add("s1", "After-landing step pending for story #3: run check",
                      key="settle:o/r#3", decision="permission")
        with mock.patch.object(board_api, "epic_state", return_value="closed"):
            self.assertEqual(0, maintain.close_resolved())
        self.assertEqual(1, len(owner_queue.open_items()))
