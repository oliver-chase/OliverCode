"""olivercode maintain: the report, the schedule, tidying and the main checkout."""

import os
import plistlib
import time
from pathlib import Path
from unittest import mock

from _maintain_case import Base, EveryStepDecides
from _support import fake_health, git, quiet, scratch_repo
from lib.cli import MIN_PYTHON, python_version
from lib import failure_log, health_standards, launchd, maintain, maintain_state, owner_queue, placement, repo_repair, repo_state


class TestReport(Base):
    def test_the_exit_code_and_what_is_logged_follow_whether_anything_is_left(self):
        self.assertEqual(quiet(maintain.report, [maintain.Problem("links", "x", True, True)], True)[0], 0)
        self.assertEqual(failure_log.entries(), [])
        kept = maintain.Problem("tidy", "1 worktree(s) stay for the owner's decision: /w (uncommitted changes)")
        self.assertEqual("", quiet(maintain.report, [kept], False)[1])  # a check only run asks nothing (#1840)
        self.assertEqual([], owner_queue.open_items())
        for step in ("tidy", "branches"):
            owner_queue.add("maintain", f"maintain {step}: old line", decision="permission")
        self.daily(**{s: [maintain.Problem(s, "unproven")] for s in ("tidy", "branches")})
        self.assertEqual([], owner_queue.open_items())  # a keep-only leftover is logged, and its old line closes
        self.assertEqual(2, (self.home / "maintenance.log").read_text().count(": unproven"))
        key, queued = "unlanded:app:story/1", []
        owner_queue.add("maintain", "unlanded work: old", key=key, decision="permission")
        owner_queue.add("settle", "question", key="settle:o/app#2", decision="permission")
        wt, waiting = (placement.Worktree(Path(f"/w/app-{n}"), f"story/{n}", False, False, Path("/r/app")) for n in (1, 2))
        with mock.patch.object(maintain.repo_state, "origin", return_value="o/app"), mock.patch.object(maintain.board_api, "epic_state") as state, \
                mock.patch.object(maintain.local_config, "backlog_config", return_value={}), mock.patch.object(maintain.placement, "_claimed", return_value=False), \
                mock.patch("batch_project.with_queue", side_effect=lambda f: queued.append(f([]))):
            state.return_value = "closed"
            maintain._sync_unlanded({key: wt}, {key})
            self.assertEqual([], queued)  # a closed story's branch is only kept
            self.assertEqual(["question"], [i["step"] for i in owner_queue.open_items()])  # the old branch line closes, the owner's question stays
            state.return_value = "open"
            maintain._sync_unlanded({key: wt}, {key})
            maintain._sync_unlanded({key: wt}, {key})
            self.assertEqual(1, len(queued))  # retried once
            self.assertEqual("Ready", queued[0][1][0]["issues"][0]["fields"]["status"])
            maintain._sync_unlanded({"unlanded:app:story/2": waiting}, {"unlanded:app:story/2"})
            self.assertEqual(1, len(queued))  # its story waits on the owner: the card stays
        self.assertEqual(quiet(maintain.report, [maintain.Problem("placement", "repo out of place: /x. move it")], True)[0], 1)
        notes = failure_log.log_path().with_name("health-notes.log").read_text()
        self.assertIn("\tmaintain\tplacement: repo out of place", notes)
        self.assertNotIn("placement", str([row for row in failure_log.entries() if row[2] != "owner-queue"]))  # a health note is no gate block
        self.assertIn("NEEDS A DECISION", (self.home / "maintenance.log").read_text())

    def test_only_an_owner_decision_prints_with_its_recommendation(self):
        self.assertEqual("", quiet(maintain.report, [maintain.Problem("links", "x", True, True)], True)[1])
        self.assertEqual("", quiet(maintain.report, [OUT], True)[1])  # no DECISION entry: logged once, never queued
        self.assertEqual([], owner_queue.open_items())
        self.assertEqual(1, failure_log.log_path().with_name("health-notes.log").read_text().count("placement: repo out of place"))
        with mock.patch.object(maintain, "DECISION", {"placement": "permission"}):
            out = quiet(maintain.report, [OUT], True)[1]
        self.assertEqual(f"{LINE}. Recommend: leave it until you have read it, since no safe change is known\n", out)
        self.assertEqual([LINE], [i["step"] for i in owner_queue.open_items()])


OUT = maintain.Problem("placement", "repo out of place: /x. move it")
LINE = "maintain placement: repo out of place: /x. move it"
GONE = "the daily job no longer reports it"


class TestOwnerLines(Base):
    """The daily job's owner lines stay while it reports them and close once it stops (#1723)."""

    def setUp(self):
        super().setUp()
        self.enterContext(mock.patch.object(maintain, "DECISION", EveryStepDecides()))

    def test_a_line_stays_while_its_problem_is_reported_and_closes_once_when_it_is_gone(self):
        for step in ("health", "docs"):
            self.daily(**{step: [maintain.Problem(step, "still there")]})
            self.assertEqual([f"maintain {step}: still there"], [i["step"] for i in owner_queue.open_items()])
            self.daily()
            self.assertEqual([], self.lines(), step)
        before = owner_queue.path().read_text()
        self.daily()
        self.assertEqual(before, owner_queue.path().read_text())
        self.assertEqual({GONE}, {i["reason"] for i in owner_queue.items()})

    def test_a_step_that_did_not_run_and_a_check_only_run_close_nothing(self):
        for step in ("checkout", "gaps", "outsiders", "health"):
            owner_queue.add("maintain", f"maintain {step}: x", decision="permission")
        self.daily(cfg=self.cfg, with_health=False)  # a caller's own config runs none of this machine's steps, and health is off
        self.assertEqual(4, len(self.lines()))
        owner_queue.add("maintain", LINE, decision="permission")
        self.daily(fix=False)
        self.assertEqual(5, len(self.lines()))

    def test_a_step_that_reports_a_failed_read_keeps_its_lines(self):
        failed = OSError("disk full")
        reads = (("gaps", "failure_gaps", mock.patch.object(maintain.intake, "repeated_blockers", side_effect=failed)),
                 ("queues", "queues", mock.patch("lib.maintain.close_resolved", side_effect=failed)),
                 ("outsiders", "outsiders", mock.patch("lib.outsiders.warn", side_effect=failed)))
        for step, check, patch in reads:
            owner_queue.add("maintain", f"maintain {step}: an earlier line", decision="permission")
            with patch:
                self.daily(real=(check,))
            self.assertIn(f"maintain {step}: an earlier line", self.lines())
            self.assertEqual(1, len([x for x in self.lines() if x.startswith(f"maintain {step}:")]))  # a failed read queues no new line
        for text in ("the outside check did not run for o/r: GitHub is held or a read failed",
                     "the comment limit of o/r was not checked: GitHub is held or the read failed"):
            with mock.patch("lib.local_config.backlog_config", return_value={}), \
                    mock.patch("lib.outsiders.warn", return_value=[text]):
                self.daily(real=("outsiders",))
            self.assertIn("maintain outsiders: an earlier line", self.lines(), text)
        owner_queue.add("maintain", "maintain checkout: an earlier line", decision="permission")
        scratch_repo(self.root / "oc")
        git(self.root / "oc", "remote", "add", "origin", str(self.root / "no-such-repo"))
        with mock.patch.object(maintain, "OC_ROOT", self.root / "oc"):
            self.daily(real=("main_checkout",))
        self.assertIn("maintain checkout: an earlier line", self.lines())

    def test_a_line_the_report_does_not_own_or_one_under_a_root_that_cannot_be_listed_stays_open(self):
        others = [("maintain", "outsider o/r#4 (issue, open) by someone: https://example.com/4"), ("s1", "maintain placement: asked by a chat"),
                  ("maintain", "maintain a step no job runs: x")]
        for session, step in others:
            owner_queue.add(session, step, decision="permission")
        self.daily()
        self.assertEqual([step for _, step in others], self.lines())
        owner_queue.add("maintain", LINE, decision="permission")
        self.cfg = placement.Config(root=self.root / "unmounted", worktrees=self.cfg.worktrees, archive=self.cfg.archive, watch=[], allow=[])
        self.daily()
        self.assertEqual([step for _, step in others] + [LINE], self.lines())

    def test_an_answered_problem_is_queued_again_only_after_a_run_stopped_reporting_it_and_an_unanswered_one_at_once(self):
        self.daily(placement=[OUT])
        owner_queue.close(1)
        self.daily(placement=[OUT])
        self.assertEqual([LINE], self.lines())
        owner_queue.close(2, answer="Leave it.")
        self.daily(placement=[OUT])
        report = (self.home / "maintenance.log").read_text()
        self.assertEqual([], self.lines())
        self.assertEqual(3, report.count(f"[NEEDS A DECISION] {OUT.step}: {OUT.text}"))
        self.daily(fix=False)
        self.daily(placement=[OUT])
        self.assertEqual([], self.lines())
        self.daily()
        self.daily(placement=[OUT])
        self.daily(placement=[OUT])
        self.assertEqual([LINE], self.lines())
        self.assertEqual(["Leave it."], [i["answer"] for i in owner_queue.items() if i.get("answer")])
        loose = [maintain.Problem("placement", f"loose out of place: /f{n}. Recommended: move it") for n in range(3)]
        self.daily(placement=loose)
        self.assertEqual([maintain.LOOSE_STEP], self.lines())
        owner_queue.close(max(i["id"] for i in owner_queue.items()), answer="Later.")
        self.daily(placement=[*loose, maintain.Problem("placement", "loose out of place: /f9. move it")])
        self.assertEqual([], self.lines())
        self.assertTrue(all(f"/f{n}." in (self.home / "maintenance.log").read_text() for n in range(3)))
        owner_queue.add("maintain", "maintain placement: loose out of place: /old. move it", decision="permission")
        self.daily()
        self.assertEqual([], self.lines())

    def test_a_list_is_named_on_one_line_and_a_secret_one_by_its_first_line(self):
        listed = maintain.Problem("docs", "2 file(s) stale:\n    /a (dirty)\n    /b (dirty)")
        secret = maintain.Problem("dead weight", "1 process(es):\n    token=abc123")
        both = maintain.Problem("setup", "password: hunter2")
        for _ in range(2):
            quiet(maintain.report, [listed, secret, both], True)
            maintain._close_gone(self.cfg, {"docs", "dead weight", "setup"}, [listed, secret, both])
        self.assertEqual(["maintain docs: 2 file(s) stale: /a (dirty); /b (dirty)", "maintain dead weight: 1 process(es):"], self.lines())
        self.assertEqual([], self.lines("done"))

    def test_a_day_alone_makes_no_new_line(self):
        trees = [placement.Worktree(self.root / "w", "b", True, False, self.root)]

        def day(age, days):
            with mock.patch.object(placement, "worktrees", return_value=trees), mock.patch.object(placement, "clean", return_value=[]), \
                    mock.patch.object(maintain.gitfiles, "run", return_value=mock.Mock(stdout=age)):
                ps = f"12 {days}-00:00:00 {maintain.getpass.getuser()} 1024 python3\n"
                tidy = maintain.check_tidy(self.cfg, False, ps_text=ps,
                                           tasks_dir=self.claude / "none")
            self.daily(tidy=tidy)

        day("11 months ago", 3)
        owner_queue.close(1, answer="Keep it.")
        queued = self.lines()
        day("1 year, 1 month ago", 4)
        self.assertEqual([], queued)
        self.assertEqual(queued, self.lines())
        self.assertEqual(1, len(owner_queue.items()))
        def loose(size):
            found = [placement.Finding("loose", self.root / "c", f"{size}. Recommended: move it")]
            with mock.patch.object(placement, "findings", return_value=found):
                return maintain._same(maintain.check_placement(self.cfg)[0].text)
        self.assertEqual(loose("3 MB"), loose("under 1 MB"))
        self.assertEqual(maintain._same("oldest 5 hours old"), maintain._same("oldest 9 hours old"))

    def test_several_repos_failing_hooks_hold_one_question_that_names_the_rest_once_one_is_fixed(self):  # #1841
        def health(lines):
            return fake_health(*(("FAIL", line) for line in lines))

        docs = "mine: docs: stale. Fix: olivercode sync"
        both = ["mine: hooks: core.hooksPath is unset. Fix: fix mine", "other: hooks: stale. Fix: fix other"]
        with mock.patch("lib.cmd_health.health_results", health([*both, docs])):
            self.daily(real=("health",))
        with mock.patch("lib.cmd_health.health_results", health([both[1], docs])):
            self.daily(real=("health",))
        self.assertCountEqual(["maintain health: 1 repo(s) fail the hooks requirement, each fixed with its command: other (`fix other`)",
                               f"maintain health: {docs}"], self.lines())
        self.assertEqual(
            {"do what its Fix says, olivercode sync, since the check that found it names it",
             "run each named command, since each is the fix its check names"},
            {i["recommend"] for i in owner_queue.open_items()})

    def test_a_failure_a_commit_fixes_is_filed_once_and_asks_the_owner_nothing(self):
        mine = self.root / "mine"
        (mine / "docs").mkdir(parents=True)
        (mine / "docs" / "backlog-config.json").write_text("{}")

        health = fake_health(("FAIL", "mine: hooks: core.hooksPath is unset. Fix: fix mine"), ("FAIL", "mine: validation: no command. Fix: add one"))
        epic = ("o/r", 9, "open")
        hooks = "- hooks: core.hooksPath is unset. Fix: `fix mine`"
        validation = "- validation: no command. Fix: `add one`"
        story = {"number": 7, "title": "Repair the setup of mine"}
        held, part = ([{**story, "body": body}] for body in (f"{hooks}\n{validation}", hooks))
        for name, found, opened, files, asks in (
                ("none open", epic, [], 1, 0), ("story holds both", epic, held, 0, 0),
                ("story holds one", epic, part, 1, 0),
                ("GitHub failed", epic, None, 0, 2), ("no epic", None, [], 0, 2)):
            with self.subTest(name), mock.patch("lib.cmd_health.health_results", health), \
                    mock.patch.object(repo_repair, "adopted", return_value=[mine]), \
                    mock.patch.object(maintain.board_api, "epic_of", return_value=found), \
                    mock.patch.object(repo_repair.open_issues, "fetch", return_value=opened), \
                    mock.patch.object(maintain.board_api, "file_story", return_value=42) as filed:
                self.daily(real=("health",))
                self.assertEqual((files, asks), (filed.call_count, len(owner_queue.open_items())))
                if files:
                    body = filed.call_args.args[3]
                    self.assertEqual(opened != part, hooks in body)
                    self.assertIn(validation, body)

    def test_a_stale_worktree_is_reported_once_under_the_hooks_step(self):
        owner_queue.add("maintain", "maintain gaps: o/r: Rebase w onto origin/main to refresh its commit hooks. Fix: x", decision="permission")
        with mock.patch.object(health_standards, "stale_worktree_hooks", return_value=[("/w", "hooks changed")]):
            self.daily(real=("worktree_hooks",))
        self.assertEqual([GONE], [i["reason"] for i in owner_queue.items() if i["status"] == "done"])
        self.assertNotIn("gaps:", (self.home / "maintenance.log").read_text())


class TestSchedule(Base):
    def test_the_daily_job_runs_maintain_fix_on_a_python_at_the_minimum(self):
        job = plistlib.loads(plistlib.dumps(maintain.plist()))
        self.assertEqual(job["ProgramArguments"][-2:], ["maintain", "--fix"])
        self.assertIn("StartCalendarInterval", job)
        self.assertGreaterEqual(python_version(job["ProgramArguments"][0]) or (0, 0), MIN_PYTHON)

    def test_an_old_python_is_swapped_for_a_newer_one_or_the_python3_on_path_when_none_exists(self):
        for newer, expected in (("/opt/homebrew/bin/python3.15", "/opt/homebrew/bin/python3.15"), (None, "/opt/x/bin/python3")):
            with self.subTest(newer), mock.patch.object(launchd.sys, "version_info", (3, 9, 6)), \
                    mock.patch.object(launchd, "newer_python", return_value=newer), \
                    mock.patch.object(launchd.shutil, "which", return_value="/opt/x/bin/python3"):
                self.assertEqual(maintain.plist()["ProgramArguments"][0], expected)


class TestTidy(Base):
    def trees(self):
        a, b, c = (self.root / n for n in ("merged", "dirty", "ahead"))
        for p in (a, b, c):
            scratch_repo(p)
        W = placement.Worktree
        return [W(a, "m", False, True, a), W(b, "d", True, True, b), W(c, "s", False, False, c)]

    def tidy(self, fix, ps="", tasks=None, today="2026-11-20"):
        trees = self.trees()
        clean = mock.Mock(return_value=[f"REMOVE {trees[0].path}", "REMOVE app: origin/story/7 (changes already on origin/main)"])
        with mock.patch.object(placement, "worktrees", return_value=trees), mock.patch.object(placement, "clean", clean):
            return maintain.check_tidy(self.cfg, fix, ps_text=ps, tasks_dir=tasks or self.claude / "none", today=today), clean

    def test_merged_and_clean_worktrees_are_removed_dirty_and_unpushed_ones_are_named_and_kept(self):
        found, clean = self.tidy(True)
        clean.assert_called_once_with(set(), self.cfg, apply=True)
        self.assertTrue(any(p.fixed and "removed 1" in p.text and " freed" in p.text for p in found))
        self.assertIn(("deleted 1 origin branch(es) whose changes main holds: origin/story/7", "1 origin branch(es)"), [(p.text, p.removed) for p in found])
        text = " ".join(p.text for p in found)
        self.assertEqual(2, text.count("1 unproven worktree(s) hold uncommitted or unlanded work, oldest 0 hours old"))  # one line per repo
        self.assertNotIn("merged (", text)
        found, clean = self.tidy(False)
        clean.assert_not_called()
        self.assertFalse(any(p.fixed for p in found))

    def test_stray_output_files_and_scratch_folders_older_than_three_days_are_swept_and_named(self):  # #2360
        folder = self.cfg.worktrees
        (folder / "scratch-a").mkdir(parents=True)
        (folder / "out-b.txt").write_text("x")
        (folder / "keep").mkdir()
        (folder / "out-new.txt").write_text("x")
        mock.patch("pathlib.Path.home", return_value=self.home).start()  # the Trash is under it
        self.addCleanup(mock.patch.stopall)
        mock.patch("sys.platform", "darwin").start()  # only macOS has that Trash; elsewhere the sweep deletes
        work = self.root / "work"  # #2361: the work folder goes by the same sweep at 14 days
        work.mkdir()
        (work / "a.txt").write_text("x")
        later = time.time() + 4 * 86400  # ctime cannot be set back, so the clock moves on and out-new is touched after it
        with mock.patch.object(maintain.time, "time", return_value=later), mock.patch.object(placement, "work_dir", return_value=work):
            os.utime(folder / "out-new.txt", (later + 60, later + 60))
            maintain_state.stray_worktree_files(self.cfg, True)  # the first sweep, at 4 days
            self.assertEqual(["a.txt"], [p.name for p in work.iterdir()])
        self.assertCountEqual(["keep", "out-new.txt"], [p.name for p in folder.iterdir()])
        with mock.patch.object(maintain.time, "time", return_value=time.time() + 14 * 86400 - 60), mock.patch.object(placement, "work_dir", return_value=work):
            maintain_state.stray_worktree_files(self.cfg, True)
            self.assertEqual(["a.txt"], [p.name for p in work.iterdir()])  # a minute short of 14 days: stays
        with mock.patch.object(maintain.time, "time", return_value=time.time() + 14 * 86400 + 60), mock.patch.object(placement, "work_dir", return_value=work):
            self.assertIn("a.txt", maintain_state.stray_worktree_files(self.cfg, True)[0].text)  # a minute past: removed
        self.assertEqual("x", (self.home / ".Trash" / "a.txt").read_text())  # to the Trash, not deleted
        self.assertEqual([], list(work.iterdir()))
        for n, name in enumerate(("old", "mid", "new")):  # #3375: over the entries cap, the oldest go first, a folder among them
            (work / name).mkdir() if name == "old" else (work / name).write_text("x")
            os.utime(work / name, (time.time() - 100 + n, time.time() - 100 + n))
        with mock.patch("lib.limits.read_limits", return_value={"workEntries": 2}), mock.patch.object(placement, "work_dir", return_value=work):
            found = maintain_state.stray_worktree_files(self.cfg, True)
        self.assertEqual(["mid", "new"], sorted(p.name for p in work.iterdir()))
        self.assertIn("old", found[0].removed)

    def test_a_worktree_in_use_is_named_but_never_queued_and_a_decision_is_queued_once(self):  # #1840
        a, b, c = (self.root / n for n in ("busy", "running", "dirty"))
        for p in (a, b, c):
            scratch_repo(p)
        W = placement.Worktree
        trees = [W(a, "m", False, True, a), W(b, "m", False, True, b), W(c, "d", True, True, c)]
        with mock.patch.object(placement, "worktrees", return_value=trees), mock.patch.object(placement, "clean", return_value=[]), \
                mock.patch.object(placement, "held_reason", side_effect=lambda wt: "used in the last 2 hours, so a builder may still be working in it" if wt.path == a else ""), \
                mock.patch.object(placement, "runs_olivercode", side_effect=lambda p: p == b):
            for _ in range(2):
                quiet(maintain.report, maintain.check_tidy(self.cfg, True, ps_text="", tasks_dir=self.root / "none"), True)
        open_steps = [i["step"] for i in owner_queue.items() if i["status"] == "open"]
        self.assertEqual([], open_steps)
        log = (self.home / "maintenance.log").read_text()
        self.assertIn("[REPORTED] tidy: dirty: 1 unproven worktree(s)", log)
        self.assertIn(str(c), log)
        self.assertIn("[REPORTED] in use: 1 worktree(s) stay while in use:", log)
        self.assertIn(f"{a} (used in the last 2 hours", log)

    def test_a_one_time_task_past_its_date_is_listed_and_deleted_by_nothing(self):
        tasks = self.claude / "tasks"
        for name in ("brief-2026-11-17", "brief-2026-12-01", "daily-check"):
            (tasks / name).mkdir(parents=True)
            (tasks / name / "SKILL.md").write_text("x")
        text = " ".join(p.text for p in self.tidy(True, tasks=tasks)[0])
        self.assertIn("brief-2026-11-17", text)
        self.assertNotIn("2026-12-01", text)
        self.assertTrue((tasks / "brief-2026-11-17" / "SKILL.md").exists())


class TestMainCheckout(Base):
    """A clean checkout fast-forwards to origin/main, and an edited one only reports how far behind it is (#607)."""

    def clone(self):
        origin, work = self.origin_and_work("a.txt", "a")
        mine = self.root / "mine"
        git(self.root, "clone", "-q", "-c", "user.name=Test", "-c", "user.email=test@example.invalid", str(origin), str(mine))  # a clone copies no identity, and a runner has none to detect
        (work / "a.txt").write_text("b")
        git(work, "commit", "-qam", "two"); git(work, "push", "-q", "origin", "main")
        return mine

    def test_an_edited_checkout_is_not_touched_and_a_clean_one_with_an_untracked_file_fast_forwards_and_then_reports_nothing(self):
        mine = self.clone()
        (mine / "a.txt").write_text("local edit")
        [problem] = maintain.check_main_checkout(True, mine)  # drift alone names the lag
        self.assertFalse(problem.fixed)
        self.assertEqual("local edit", (mine / "a.txt").read_text())
        self.assertEqual((1, "edited"), repo_state.main_checkout_lag(mine))
        git(mine, "checkout", "a.txt")
        (mine / "scratch.txt").write_text("untracked")
        self.assertEqual((1, "clean"), repo_state.main_checkout_lag(mine, fetch=True))
        self.assertIn("1 commit(s) behind origin/main and clean", maintain.check_main_checkout(False, mine)[0].text)
        self.assertTrue(maintain.check_main_checkout(True, mine)[0].fixed)
        self.assertEqual([], maintain.check_main_checkout(False, mine))
        (mine / "a.txt").write_text("c"); git(mine, "commit", "-qam", "local")
        self.assertEqual((0, "diverged"), repo_state.main_checkout_lag(mine))  # a local commit origin lacks is never fast-forwarded
        git(mine, "remote", "set-head", "origin", "-d"); git(mine, "update-ref", "refs/remotes/origin/master", "HEAD"); git(mine, "update-ref", "-d", "refs/remotes/origin/main")
        self.assertEqual("master", repo_state.gitfiles.default_branch(mine))  # no origin/HEAD: the first of main, master, develop that origin holds
