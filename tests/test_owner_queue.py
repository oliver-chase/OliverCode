"""The owner queue refuses a step with no attempt behind it and summarizes the open steps (#629). A chat starts a heads down run, is asked its questions and
records the answers (#1659)."""

import contextlib
import functools
import io
import json
import os
import sys
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))  # so `-m unittest tests.test_owner_queue` finds _support
from _support import REPO_ROOT, quiet, temp_dir  # noqa: E402
import test_drain  # noqa: E402  its fake drain and the helpers of the judging tests
import test_headsdown  # noqa: E402  its fake heads down run

sys.path.insert(0, str(REPO_ROOT / "scripts"))
from lib import cmd_headsdown, cmd_owner, cmd_status, maintain, policy, settle_stopped  # noqa: E402
from lib.health_checks import stale_hook_text  # noqa: E402


class TestOwnerQueue(unittest.TestCase):
    def test_queue_keeps_real_attempts_and_reports_the_week(self):
        home = temp_dir(self)
        with mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(home)}):
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(0, cmd_owner.command_owner(["summary"]))
                self.assertEqual(1, cmd_owner.command_owner(["add", "--session", "s1", "--step", "Install"]))
                self.assertEqual(1, cmd_owner.command_owner(["add", "--session", "s1", "--step", "x", "--command", "ls"]))
                self.assertEqual(0, cmd_owner.command_owner(
                    ["add", "--session", "s1", "--step", "Enter the key", "--command", "gh auth login", "--error", "refused"]))
                self.assertEqual(0, cmd_owner.command_owner(["add", "--session", "s2", "--step", "Pick a price", "--decision"]))
                self.assertEqual(0, cmd_owner.command_owner(["done", "2"]))
                self.assertEqual(1, cmd_owner.command_owner(["done", "2"]))
            text = cmd_owner.summary()
            self.assertIn("1 open, 2 added and 1 done", text)
            self.assertIn("gh auth login", text)
            self.assertNotIn("Pick a price", text)
            self.assertEqual(2, len(cmd_owner.items()))
            cmd_owner._append({"id": 99, "status": "done"})  # a row with no created line no longer breaks summary (#1901)
            self.assertIn("1 open, 2 added and 1 done", cmd_owner.summary())
            first = cmd_owner.queue_denied("s1", "k", "Allow it", "ls", "denied", {})
            self.assertIsNone(cmd_owner.queue_denied("s1", "k", "Allow it", "ls", "denied", {}))
            self.assertEqual(1, sum(i.get("key") == "k" for i in cmd_owner.items()))
            for n in range(3):  # three lines of one kind are one block, and one answer closes all of them (#2009)
                quiet(cmd_owner.command_owner, ["add", "--session", "s3", "--step", f"maintain branches: branch {n} is behind", "--decision"])
            self.assertIn("maintain-branches: 3 open. One answer closes them all: olivercode owner done maintain-branches", cmd_owner.summary())
            self.assertEqual(0, quiet(cmd_owner.command_owner, ["done", "maintain-branches", "--answer", "Backlog"])[0])
            self.assertEqual(["Backlog"] * 3, [i["answer"] for i in cmd_owner.items() if i.get("step", "").startswith("maintain branches:")])
            self.assertEqual(1, quiet(cmd_owner.command_owner, ["done", "maintain-branches", "--answer", "Backlog"])[0])
            self.assertEqual(0, quiet(cmd_owner.command_owner, ["done", "1"])[0])
            self.assertEqual(0, quiet(cmd_owner.command_owner, ["done", str(first["id"])])[0])
            self.assertEqual("Owner queue: 0 open, 6 added and 6 done in the last seven days. Nothing waits on you.", cmd_owner.summary())  # an empty queue is one line

    def test_queueing_and_answering_a_step_prints_no_title_or_pin_call(self):  # #1781
        home = temp_dir(self)
        with mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(home)}):
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                self.assertEqual(0, cmd_owner.command_owner(["add", "--session", "b1", "--step", "Pick a price", "--decision"]))
                self.assertEqual(0, cmd_owner.command_owner(["add", "--session", "b1", "--step", "Create the account",
                                                             "--tab", "https://x.test", "--after", "go on"]))
                self.assertEqual(0, cmd_owner.command_owner(["done", "1"]))
                self.assertEqual(0, cmd_owner.command_owner(["done", "2"]))
            out = buf.getvalue()
        self.assertIn("Queued owner step #1", out)
        self.assertIn("Resume: check the result", out)  # the prepared step still prints its resume line


class TestRepeatBlockerItems(unittest.TestCase):
    def test_old_blocker_lines_close_once_with_the_reason_and_no_other_step_is_touched(self):
        """#1569: the open "maintain blocker:" lines from before the fix are retired, and listed no more."""
        home = temp_dir(self)
        with mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(home)}):
            cmd_owner.add("maintain", "maintain blocker: gate 4: land interrupted blocked 3 times, latest 2026-11-20T06:00:00Z")
            cmd_owner.add("maintain", "maintain blocker: gate 4: land interrupted blocked 4 times, latest 2026-11-21T06:00:00Z")
            cmd_owner.add("s1", "Pick a price")
            self.assertEqual(["Pick a price"], [i["step"] for i in cmd_owner.open_items()])
            self.assertEqual(2, cmd_owner.retire_removed())
            self.assertEqual(0, cmd_owner.retire_removed())
            closed = [i for i in cmd_owner.items() if i["status"] == "done"]
            self.assertEqual({"a repeat gate block stays in the maintenance report (#1569)"}, {i["reason"] for i in closed})
            self.assertEqual(["Pick a price"], [i["step"] for i in cmd_owner.open_items()])


class TestHooksOwnerLine(unittest.TestCase):
    """#1798: one owner line asks about every worktree whose commit hooks differ, and the earlier per-worktree lines close."""

    def setUp(self):
        self.home = temp_dir(self)
        patch = mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(self.home)})
        patch.start()
        self.addCleanup(patch.stop)
        self.cfg = mock.Mock(root=temp_dir(self))

    def run_daily(self, problems):
        """One daily run's owner work: close what it no longer reports, then queue its one hooks line. Returns the report it prints."""
        maintain._close_gone(self.cfg, {"hooks"}, problems)
        return quiet(maintain.report, problems, True)[1]

    def open_steps(self):
        return [i["step"] for i in cmd_owner.open_items()]

    def test_one_line_names_every_differing_worktree_and_replaces_the_per_worktree_lines(self):
        paths = ["/w/app", "/w/api", "/w/tool"]
        texts = [stale_hook_text(path, "hooks.py changed on origin/main") for path in paths]
        for text in texts:
            cmd_owner.add("maintain", f"maintain hooks: {text}")
        report = self.run_daily([maintain.Problem("hooks", text) for text in texts])
        [step] = self.open_steps()
        self.assertTrue(all(path in step for path in paths))
        self.assertIn("`olivercode worktree fix", step)
        self.assertEqual(3, report.count("[NEEDS A DECISION] hooks:"))  # the report still lists each difference
        self.assertEqual({maintain.GONE_REASON}, {i["reason"] for i in cmd_owner.items() if i["status"] == "done"})

        answered = cmd_owner.open_items()[0]["id"]
        cmd_owner.close(answered, answer="Rebase them")
        count = len(cmd_owner.items())
        self.run_daily([maintain.Problem("hooks", text) for text in texts])  # the same places still differ
        self.assertEqual([], self.open_steps())
        self.assertEqual(count, len(cmd_owner.items()))  # nothing new is queued

        new = stale_hook_text("/w/new", "hooks.py changed on origin/main")
        self.run_daily([*(maintain.Problem("hooks", text) for text in texts), maintain.Problem("hooks", new)])
        [step] = self.open_steps()
        self.assertIn("/w/new", step)
        self.assertTrue(any(i.get("gone") for i in cmd_owner.items() if i["id"] == answered))

        self.run_daily([])  # nothing differs any more
        self.assertEqual([], self.open_steps())

    def test_a_failed_hooks_read_keeps_the_line_open(self):
        step = "maintain hooks: /w/app runs commit hooks older than origin/main (hooks.py changed on origin/main)."
        cmd_owner.add("maintain", step)
        with mock.patch.object(maintain.placement, "worktrees", side_effect=OSError("git is gone")):
            problems = maintain.check_worktree_hooks(self.cfg)
        self.assertTrue(problems[0].unread)
        self.run_daily(problems)
        self.assertEqual([step], self.open_steps())


class TestPreparedOwnerSteps(unittest.TestCase):
    def run_cmd(self, *argv):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = cmd_owner.command_owner(list(argv))
        return code, buf.getvalue()

    def test_a_prepared_step_names_its_tab_and_what_happens_after_submit(self):
        home = temp_dir(self)
        with mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(home)}):
            code, _ = self.run_cmd("add", "--session", "s1", "--step", "Create the Kit account",
                                   "--tab", "https://app.kit.com/signup", "--after", "queues the first newsletter",
                                   "--check", "the Kit API account endpoint")
            self.assertEqual(0, code)
            _, listed = self.run_cmd("list")
            self.assertIn("https://app.kit.com/signup", listed)
            self.assertIn("queues the first newsletter", listed)
            code, closed = self.run_cmd("done", "1")
            self.assertEqual(0, code)
            self.assertIn("Resume: check the result in the Kit API account endpoint", closed)
            self.assertIn("queues the first newsletter", closed)

    def test_a_secret_or_a_half_prepared_step_is_refused_and_nothing_is_written(self):
        home = temp_dir(self)
        with mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(home)}):
            for argv in (["--step", "Sign up", "--tab", "https://x.test", "--after", "go on", "--check", "password=hunter2"],
                         ["--step", "Pay with 4242 4242 4242 4242", "--tab", "https://x.test", "--after", "go on"],
                         ["--step", "Sign up", "--tab", "https://x.test"],
                         ["--step", "Sign up", "--after", "go on"],
                         ["--step", "Sign up", "--tab", "https://x.test", "--after", "go on", "--decision"],
                         ["--step", "Sign up", "--tab", "https://x.test", "--after", "go on", "--command", "ls", "--error", "no"]):
                code, out = self.run_cmd("add", "--session", "s1", *argv)
                self.assertEqual(1, code, argv)
                self.assertIn("Refused", out)
            self.assertEqual([], cmd_owner.items())

    def test_a_step_naming_a_repo_that_ends_in_code_is_queued(self):
        home = temp_dir(self)
        with mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(home)}):
            item = cmd_owner.add("maintain", "branches: OliverCode: 1 unmerged branch(es) older than 24 hours with no worktree: story/594")
            self.assertEqual("open", item["status"])
            self.assertEqual(1, len(cmd_owner.items()))

    def test_a_keyword_secret_is_refused_whatever_its_case_or_prefix(self):
        home = temp_dir(self)
        with mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(home)}):
            for step in ("verification code: 123456", "OTP code: 4411", "passcode: 99182", "api_key=abc123", "my_password: hunter2", "card 4111 1111 1111 1111"):
                with self.assertRaisesRegex(ValueError, "a step never holds a password, card number, key or code"):
                    cmd_owner.add("s1", step)
            self.assertEqual([], cmd_owner.items())
            self.assertEqual("open", cmd_owner.add("s2", "exit code: 1, code=128, at 1795752229000")["status"])

    def test_a_command_step_still_resumes_with_no_tab_line(self):
        home = temp_dir(self)
        with mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(home)}):
            self.run_cmd("add", "--session", "s1", "--step", "Key", "--command", "gh auth login", "--error", "refused")
            _, closed = self.run_cmd("done", "1")
            self.assertNotIn("Resume:", closed)
            saved = temp_dir(self) / "local.json"  # --always saves the answer as a standing rule of the line's kind in the local settings, not the checkout (#2008, #2156)
            with mock.patch.dict(os.environ, {"OLIVERCODE_LOCAL_CONFIG": str(saved)}):
                self.run_cmd("add", "--session", "s1", "--step", "maintain branches: 2 old", "--decision")
                code, out = self.run_cmd("done", "2", "--always", "delete-everything")
                self.assertEqual((1, "open"), (code, cmd_owner.open_items()[0]["status"]))
                self.assertIn("Refused", out)
                self.assertFalse(saved.exists())
                self.assertEqual(0, self.run_cmd("done", "2", "--always", "discard-after-snapshot")[0])
                self.assertEqual("discard-after-snapshot", policy.standing("maintain-branches")["action"])
            rules = json.loads(saved.read_text())["standing"]
            self.assertNotIn("standing", policy.DEFAULT)
            self.assertEqual([{"kind": "maintain-branches", "action": "discard-after-snapshot", "date": rules[0]["date"]}], rules)
            self.assertRegex(rules[0]["date"], r"^\d{4}-\d{2}-\d{2}$")


def ask(n=7, slug="o/a", **extra):
    """A question as a run queues it."""
    return cmd_owner.add("headsdown", f"Story #{n} waits on your answer (permission): May it?",
                         extra={"key": f"settle:{slug}#{n}", "story": n, **extra})


def answer(item, text="Yes, allow it."):
    return test_headsdown.quiet(cmd_owner.command_owner, ["done", str(item["id"]), "--answer", text])


class TestHeadsDownPhrase(test_headsdown.HeadsDownCase):
    def test_a_start_takes_a_time_a_cap_both_or_neither(self):  # #1659
        for said, hours, cap in (([], None, 100.0), (["--hours", "2"], 2, 100.0), (["--cap", "5"], None, 5.0), (["--cap", "5", "--hours", "2"], 2, 5.0)):
            cmd_headsdown.record_path().unlink(missing_ok=True)
            io_ = test_headsdown.FakeDrains()
            self.assertEqual(0, test_headsdown.quiet(cmd_headsdown.main, ["start", *self.repos, *said], io_)[0], said)
            record = cmd_headsdown.read()
            self.assertEqual((hours and record["start"] + hours * 3600, cap), (record["until"], record["cap"]), said)
            self.assertEqual(["-m", "lib.cmd_headsdown"], io_.runs[0][0][-2:])

    def test_a_wrong_call_prints_the_use_and_starts_nothing(self):
        for argv in (["stop"], ["start", self.repos[0], "--hours", "0"], ["start", self.repos[0], "--cap", "nan"], ["start", self.repos[0], "--hours"],
                     ["follow", self.repos[0]], ["follow", "--after", "x"], ["follow", "--hours", "1"]):
            code, out = test_headsdown.quiet(cmd_headsdown.main, argv, test_headsdown.FakeDrains())
            self.assertEqual((2, True), (code, "Usage:" in out), argv)
        self.assertEqual({}, cmd_headsdown.read())


class Following(cmd_headsdown.Io):
    """A fake clock for `follow`: one of `ticks` runs at each sleep, and the run's process lives until `gone`."""

    def __init__(self, *ticks):
        self.clock, self.ticks, self.gone, self.slept = cmd_headsdown.read()["start"], list(ticks), False, 0

    def now(self):
        return self.clock

    def alive(self, pid):
        return not self.gone

    def sleep(self, seconds):
        self.slept += 1
        self.ticks.pop(0)(self)


class TestFollow(test_headsdown.HeadsDownCase):
    def setUp(self):
        super().setUp()
        self.start(test_headsdown.FakeDrains())

    def follow(self, io_, after=0):
        return test_headsdown.quiet(cmd_headsdown.follow, after, io_)[1]

    def test_it_prints_nothing_until_the_run_queues_a_question_and_the_run_carries_on(self):  # #1659
        def others(io_):
            cmd_owner.add("drain", "Story #5 waits on you: a gate", extra={"key": "policy-stop:o/a#5"})
            cmd_owner.add("s1", "Pick a price")

        quiet_so_far = []

        def question(io_):
            quiet_so_far.append(sys.stdout.getvalue())
            ask(recommend="Allow it once.", waits="#7, #8")

        io_ = Following(others, question)
        out = self.follow(io_)
        self.assertEqual([""], quiet_so_far)
        for part in ("Question 3: Story #7 waits on your answer", "Recommendation: Allow it once.", "Waits on it: #7, #8 in o/a", "follow --after 3"):
            self.assertIn(part, out)
        self.assertNotIn("Pick a price", out)
        self.assertNotIn("Story #5", out)
        self.assertIsNone(cmd_headsdown.read()["ended"])

    def test_an_asked_question_wakes_no_one_again_and_the_end_is_said_once_the_process_is_gone(self):
        first = ask()

        def ended(io_):
            cmd_headsdown.write({**cmd_headsdown.read(), "ended": io_.clock, "why": cmd_headsdown.ALL_DONE})
            cmd_status.report_path().write_text("report")

        io_ = Following(ended, lambda io_: setattr(io_, "gone", True))
        out = self.follow(io_, after=first["id"])
        self.assertEqual(2, io_.slept)
        self.assertEqual(f"The heads down run ended. {cmd_headsdown.ALL_DONE} Report: {cmd_status.report_path()}\n", out)

    def test_a_run_that_died_is_said(self):
        io_ = Following()
        io_.gone = True
        self.assertIn("stopped without ending: its process", self.follow(io_))
        code, out = test_headsdown.quiet(cmd_headsdown.main, ["follow", "--after", "0"], io_)  # #2075: an id of 0 is accepted, not refused
        self.assertEqual((0, "stopped without ending: its process" in out), (code, True), out)


class TestOwnerAnswer(test_headsdown.HeadsDownCase):
    def test_the_line_closes_with_the_answer_and_a_secret_is_refused(self):  # #1659
        item = cmd_owner.add("s1", "Pick a price")
        for bad in ("password: hunter2", " "):
            self.assertEqual(1, answer(item, bad)[0], bad)
        self.assertEqual("open", cmd_owner.items()[0]["status"])
        with mock.patch.object(settle_stopped, "settle", side_effect=AssertionError("no story to judge")):
            self.assertEqual(0, answer(item, "Nine\ndollars.")[0])
        self.assertEqual(("done", "Nine dollars."), (cmd_owner.items()[0]["status"], cmd_owner.items()[0]["answer"]))

    def test_the_run_judges_an_answered_story_between_drains_and_starts_its_repo_again(self):
        def answered(io_):
            answer(ask())
            io_.back = {"a": [7]}
            return False

        class Judging(test_headsdown.FakeDrains):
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

        class Judging(test_headsdown.FakeDrains):
            def settle(self, record, repo, may_review):
                found = settle_stopped.answers(repo, record["start"]).values()
                if repo["name"] == "b" and not cmd_owner.items():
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
        self.start(test_headsdown.FakeDrains())
        for state, judges, part in (({"cap_reached": True}, 0, "spending cap is reached"), ({"cap_reached": True, "answers_closed": True}, 0, "spending cap"),
                                    ({"answers_closed": True}, 1, "was not judged")):
            cmd_headsdown.write({**cmd_headsdown.read(), "cap_reached": False, "pid": os.getpid(), "beat": time.time(), **state})
            said = []
            with mock.patch.object(settle_stopped, "settle") as settle:
                settle_stopped.judge_answer({**ask(), "answer": "Yes."}, say=said.append)
            self.assertEqual((judges, True), (settle.call_count, part in said[0]), state)

    def test_an_ending_run_still_judges_an_answer_but_never_past_its_cap(self):
        record = {"why": cmd_headsdown.TIME_REACHED, "cap_reached": False, "cap": 1.0, "spent": 0.0, "until": None, "repos": [], "start": 0, "beat": 0}
        io_ = test_headsdown.FakeDrains()
        self.assertEqual((False, True), tuple(cmd_headsdown.may_review(io_, record, set(), "", answered) for answered in (False, True)))
        self.assertFalse(cmd_headsdown.may_review(io_, record, set(), "usage limit", True))
        record["cap_reached"] = True
        self.assertFalse(cmd_headsdown.may_review(io_, record, set(), "", True))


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
