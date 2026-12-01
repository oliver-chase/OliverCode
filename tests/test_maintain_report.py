"""olivercode maintain: stale docs, the report, the schedule, tidying and the main checkout."""

import contextlib
import io
import plistlib
import subprocess
import unittest
from unittest import mock

from _maintain_case import Base
from _support import git, git_env, quiet, scratch_repo
from lib import cmd_owner, failure_log, health_checks, hygiene, maintain, placement, repo_repair


class TestStaleDocs(Base):
    def commit(self, repo, when, *paths):
        git(repo, "add", *paths)
        subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "x"], env=git_env(GIT_COMMITTER_DATE=when), check=True, capture_output=True)

    def test_a_doc_that_trails_the_file_it_names_is_flagged_and_a_fresh_one_is_not(self):
        repo = self.root / "app"
        scratch_repo(repo)
        (repo / "docs").mkdir()
        (repo / "docs" / "A.md").write_text("See `run.sh`.")
        (repo / "docs" / "B.md").write_text("See `run.sh`.")
        (repo / "run.sh").write_text("1")
        (repo / "@types").mkdir()
        (repo / "@types" / "x.d.ts").write_text("1")
        self.commit(repo, "2026-01-01T00:00:00", "docs/A.md", "run.sh", "@types/x.d.ts")
        (repo / "run.sh").write_text("2")
        self.commit(repo, "2026-06-01T00:00:00", "run.sh", "docs/B.md")
        self.assertGreater(hygiene.last_changed(repo)["@types/x.d.ts"], 0)
        found = hygiene.stale_docs(repo)
        self.assertEqual(len(found), 1)
        self.assertIn("docs/A.md names run.sh", found[0])


class TestReport(Base):
    def test_an_unfixable_problem_is_logged_and_the_exit_code_is_one(self):
        problems = [maintain.Problem("placement", "repo out of place: /x. move it")]
        self.assertEqual(quiet(maintain.report, problems, True)[0], 1)
        self.assertEqual(failure_log.entries()[0][2], "maintain")
        self.assertIn("NEEDS A DECISION", (self.home / "maintenance.log").read_text())

    def test_a_decision_is_queued_for_the_owner_once_while_it_stays_open(self):
        problems = [maintain.Problem("placement", "repo out of place: /x. move it")]
        quiet(maintain.report, problems, True)
        quiet(maintain.report, problems, True)
        open_steps = [i["step"] for i in cmd_owner.items() if i["status"] == "open"]
        self.assertEqual(["maintain placement: repo out of place: /x. move it"], open_steps)

    def test_a_check_only_run_names_a_decision_and_asks_the_owner_nothing(self):  # #1840
        problems = [maintain.Problem("tidy", "1 worktree(s) stay for the owner's decision: /w (uncommitted changes)")]
        self.assertIn("[REPORTED] tidy: 1 worktree(s) stay", quiet(maintain.report, problems, False)[1])
        self.assertEqual([], cmd_owner.open_items())

    def test_everything_fixed_exits_zero_and_logs_no_failure(self):
        self.assertEqual(quiet(maintain.report, [maintain.Problem("links", "x", True, True)], True)[0], 0)
        self.assertEqual(failure_log.entries(), [])

    def test_usage_error_exits_one(self):
        self.assertEqual(quiet(maintain.command_maintain, ["--bogus"])[0], 1)


OUT = maintain.Problem("placement", "repo out of place: /x. move it")
LINE = "maintain placement: repo out of place: /x. move it"
GONE = "the daily job no longer reports it"


class TestOwnerLines(Base):
    """The daily job's owner lines stay while it reports them and close once it stops (#1723)."""

    def daily(self, fix=True, real=(), cfg=None, with_health=True, **found):
        """A daily run and its report, on this machine's config unless `cfg` is given. Each check returns found[its name] or nothing, and one named
        in `real` runs."""
        checks = [n for n in dir(maintain) if n.startswith("check_") and n[6:] not in real]
        with contextlib.ExitStack() as patches:
            for name in checks:
                patches.enter_context(mock.patch.object(maintain, name, return_value=found.get(name[6:], [])))
            for target, name, value in ((repo_repair, "check", []), (placement, "config", self.cfg), (health_checks, "memory_pressure", None),
                                        (maintain.agent_loop, "append_run_log", None)):
                patches.enter_context(mock.patch.object(target, name, return_value=value))
            problems = quiet(maintain.run, fix, cfg, with_health)[0]
            quiet(maintain.report, problems, fix)

    def lines(self, status="open"):
        return [i["step"] for i in cmd_owner.items() if i["status"] == status]

    def test_a_line_stays_while_its_problem_is_reported_and_closes_once_when_it_is_gone(self):
        for step in ("health", "tidy", "branches"):
            self.daily(**{step: [maintain.Problem(step, "still there")]})
            self.assertEqual(0, cmd_owner.retire_removed())
            self.assertEqual([f"maintain {step}: still there"], [i["step"] for i in cmd_owner.open_items()])
            self.daily()
            self.assertEqual([], self.lines(), step)
        before = cmd_owner.path().read_text()
        self.daily()
        self.assertEqual(before, cmd_owner.path().read_text())
        self.assertEqual({GONE}, {i["reason"] for i in cmd_owner.items()})

    def test_a_suite_line_closes_only_when_the_suite_ran(self):
        cmd_owner.add("maintain", "maintain suite: the clean-clone suite failed on commit abc: m")
        self.daily()
        self.assertEqual(1, len(self.lines()))
        with mock.patch.object(maintain.local_config, "setting", return_value="main"), \
                mock.patch.object(maintain, "run_clean_clone_suite", return_value={"exit": 0, "tests": 1, "commit": "abc"}):
            self.daily(real=("suite",))
        self.assertEqual([], self.lines())

    def test_a_step_that_did_not_run_keeps_its_line(self):
        for step in ("checkout", "gaps", "outsiders", "health"):
            cmd_owner.add("maintain", f"maintain {step}: x")
        self.daily(cfg=self.cfg, with_health=False)  # a caller's own config runs none of this machine's steps, and health is off
        self.assertEqual(4, len(self.lines()))

    def test_a_step_that_reports_a_failed_read_keeps_its_lines(self):
        failed = OSError("disk full")
        reads = (("gaps", "failure_gaps", mock.patch.object(maintain, "failure_gaps", side_effect=failed)),
                 ("queues", "queues", mock.patch("lib.denials.close_resolved", side_effect=failed)),
                 ("outsiders", "outsiders", mock.patch("lib.cmd_sweep.boards", side_effect=failed)))
        for step, check, patch in reads:
            cmd_owner.add("maintain", f"maintain {step}: an earlier line")
            with patch:
                self.daily(real=(check,))
            self.assertIn(f"maintain {step}: an earlier line", self.lines())
            if step == "gaps":  # a failed read of gaps still queues
                self.assertIn("maintain gaps: the failing checks could not be read: disk full", self.lines())
        for text in ("the outside check did not run for o/r: GitHub is held or a read failed",
                     "the comment limit of o/r was not checked: GitHub is held or the read failed"):
            with mock.patch("lib.cmd_sweep.boards", return_value=[]), mock.patch("lib.outsiders.check"), \
                    mock.patch("lib.outsiders.warn", return_value=[text]):
                self.daily(real=("outsiders",))
            self.assertIn("maintain outsiders: an earlier line", self.lines(), text)
        cmd_owner.add("maintain", "maintain checkout: an earlier line")
        scratch_repo(self.root / "oc")
        git(self.root / "oc", "remote", "add", "origin", str(self.root / "no-such-repo"))
        with mock.patch.object(maintain, "OC_ROOT", self.root / "oc"):
            self.daily(real=("main_checkout",))
        self.assertIn("maintain checkout: an earlier line", self.lines())

    def test_a_repo_root_that_cannot_be_listed_closes_nothing(self):
        cmd_owner.add("maintain", LINE)
        self.cfg = placement.Config(root=self.root / "unmounted", worktrees=self.cfg.worktrees, archive=self.cfg.archive, watch=[], allow=[])
        self.daily()
        self.assertEqual([LINE], self.lines())

    def test_a_line_the_report_does_not_own_stays_open(self):
        others = [("maintain", "outsider o/r#4 (issue, open) by someone: https://example.com/4"), ("s1", "maintain placement: asked by a chat"),
                  ("maintain", "maintain a step no job runs: x")]
        for session, step in others:
            cmd_owner.add(session, step)
        self.daily()
        self.assertEqual([step for _, step in others], self.lines())

    def test_check_only_closes_nothing(self):
        cmd_owner.add("maintain", LINE)
        self.daily(fix=False)
        self.assertEqual([LINE], self.lines())

    def test_an_answered_problem_is_queued_again_only_after_a_run_stopped_reporting_it(self):
        self.daily(placement=[OUT])
        cmd_owner.close(1, answer="Leave it.")
        self.daily(placement=[OUT])
        report = (self.home / "maintenance.log").read_text()
        self.assertEqual([], self.lines())
        self.assertEqual(2, report.count(f"[NEEDS A DECISION] {OUT.step}: {OUT.text}"))
        self.daily(fix=False)
        self.daily(placement=[OUT])
        self.assertEqual([], self.lines())
        self.daily()
        self.daily(placement=[OUT])
        self.daily(placement=[OUT])
        self.assertEqual([LINE], self.lines())
        self.assertEqual(["Leave it."], [i["answer"] for i in cmd_owner.items() if i["status"] == "done"])

    def test_a_line_closed_with_no_answer_is_queued_again(self):
        self.daily(placement=[OUT])
        cmd_owner.close(1)
        self.daily(placement=[OUT])
        self.assertEqual([LINE], self.lines())

    def test_a_list_is_named_on_one_line_and_a_secret_one_by_its_first_line(self):
        listed = maintain.Problem("tidy", "2 worktree(s) stay:\n    /a (dirty)\n    /b (dirty)")
        secret = maintain.Problem("tidy", "1 process(es):\n    token=abc123")
        both = maintain.Problem("docs", "password: hunter2")
        for _ in range(2):
            self.daily(tidy=[listed, secret], docs=[both])
        self.assertEqual(["maintain tidy: 2 worktree(s) stay: /a (dirty); /b (dirty)", "maintain tidy: 1 process(es):"], self.lines())
        self.assertEqual([], self.lines("done"))

    def test_a_day_alone_makes_no_new_line(self):
        trees = [placement.Worktree(self.root / "w", "b", True, False, self.root)]

        def day(age, days):
            record = self.home / "suite.json"
            record.write_text('{"exit": 0, "commit": "abc", "at": 0}')
            out = io.StringIO()
            with contextlib.redirect_stdout(out), mock.patch.object(health_checks, "setting", return_value="main"):
                health_checks._check_clean_clone_suite(record, now=days * 86400, head="abc")
            suite = maintain.Problem("health", out.getvalue().split("[FAIL] ")[1].strip())
            with mock.patch.object(placement, "worktrees", return_value=trees), mock.patch.object(placement, "clean", return_value=[]), \
                    mock.patch.object(maintain.gitfiles, "run", return_value=mock.Mock(stdout=age)):
                tidy = maintain.check_tidy(self.cfg, False, ps_text=f"12 {days}-00:00:00 {maintain.getpass.getuser()} python3\n",
                                           tasks_dir=self.claude / "none")
            self.daily(tidy=tidy, health=[suite])

        day("11 months ago", 3)
        cmd_owner.close(1, answer="Keep it.")
        queued = self.lines()
        day("1 year, 1 month ago", 4)
        self.assertEqual(2, len(queued))
        self.assertEqual(queued, self.lines())
        self.assertEqual(3, len(cmd_owner.items()))

    def test_several_repos_failing_hooks_hold_one_question_that_names_the_rest_once_one_is_fixed(self):  # #1841
        def health(lines):
            def run():
                print("\n".join(f"  [FAIL] {line}" for line in lines))
                return 1
            return run

        docs = "mine: docs: stale. Fix: olivercode sync"
        both = ["mine: hooks: core.hooksPath is unset. Fix: fix mine", "other: hooks: stale. Fix: fix other"]
        with mock.patch("lib.cmd_health.command_health", health([*both, docs])):
            self.daily(real=("health",))
        self.assertCountEqual(["maintain health: 2 repo(s) fail the hooks requirement, each fixed with its command: mine (`fix mine`); other (`fix other`)",
                               f"maintain health: {docs}"], self.lines())
        with mock.patch("lib.cmd_health.command_health", health([both[1], docs])):
            self.daily(real=("health",))
        self.assertCountEqual(["maintain health: 1 repo(s) fail the hooks requirement, each fixed with its command: other (`fix other`)",
                               f"maintain health: {docs}"], self.lines())
        self.assertEqual({GONE}, {i["reason"] for i in cmd_owner.items() if i["status"] == "done"})

    def test_one_stale_worktree_holds_one_open_line(self):
        cmd_owner.add("maintain", "maintain gaps: o/r: Rebase w onto origin/main to refresh its commit hooks. Fix: x")
        gaps = [("o/r", "Rebase w onto origin/main to refresh its commit hooks", "Fix: x")]
        with mock.patch.object(maintain, "failure_gaps", return_value=gaps), mock.patch.object(maintain.intake, "repeated_blockers", return_value=[]), \
                mock.patch.object(placement, "worktrees", return_value=[]), \
                mock.patch.object(health_checks, "stale_worktree_hooks", return_value=[("/w", "hooks changed")]):
            self.daily(real=("failure_gaps", "worktree_hooks"))
        self.assertEqual(["maintain hooks: 1 worktree(s) run commit hooks older than origin/main: /w. Rebase each with `git -C \"<path>\" rebase origin/main`, "
                          "then run `olivercode worktree fix \"<path>\"` on each"], self.lines())
        self.assertEqual(["the hooks step queues the same worktree"], [i["reason"] for i in cmd_owner.items() if i["status"] == "done"])
        self.assertIn("[REPORTED] gaps: o/r: Rebase w", (self.home / "maintenance.log").read_text())


class TestSchedule(Base):
    def test_the_job_runs_maintain_fix_daily(self):
        job = maintain.plist()
        self.assertEqual(job["ProgramArguments"][-2:], ["maintain", "--fix"])
        self.assertIn("StartCalendarInterval", job)
        plistlib.loads(plistlib.dumps(job))
        from lib.cli import MIN_PYTHON, python_version
        exe = maintain.plist()["ProgramArguments"][0]
        self.assertGreaterEqual(python_version(exe) or (0, 0), MIN_PYTHON)

    def test_an_old_python_is_swapped_for_a_newer_one(self):
        with mock.patch.object(maintain.sys, "version_info", (3, 9, 6)), \
                mock.patch.object(maintain, "newer_python", return_value="/opt/homebrew/bin/python3.15"):
            self.assertEqual(maintain.plist()["ProgramArguments"][0], "/opt/homebrew/bin/python3.15")

    def test_an_old_python_with_no_newer_one_uses_the_python3_on_path(self):
        with mock.patch.object(maintain.sys, "version_info", (3, 9, 6)), \
                mock.patch.object(maintain, "newer_python", return_value=None), \
                mock.patch.object(maintain.shutil, "which", return_value="/opt/x/bin/python3"):
            self.assertEqual(maintain.plist()["ProgramArguments"][0], "/opt/x/bin/python3")


class TestTidy(Base):
    def trees(self):
        a, b, c = (self.root / n for n in ("merged", "dirty", "ahead"))
        for p in (a, b, c):
            scratch_repo(p)
        W = placement.Worktree
        return [W(a, "m", False, True, a), W(b, "d", True, True, b), W(c, "s", False, False, c)]

    def tidy(self, fix, ps="", tasks=None, today="2026-11-20"):
        trees = self.trees()
        clean = mock.Mock(return_value=[f"REMOVE {trees[0].path}"])
        with mock.patch.object(placement, "worktrees", return_value=trees), mock.patch.object(placement, "clean", clean):
            return maintain.check_tidy(self.cfg, fix, ps_text=ps, tasks_dir=tasks or self.claude / "none", today=today), clean

    def test_merged_and_clean_worktrees_are_removed_with_fix_and_only_listed_without(self):
        found, clean = self.tidy(True)
        clean.assert_called_once_with(self.cfg, apply=True, remote=False)
        self.assertTrue(any(p.fixed and "removed 1" in p.text for p in found))
        found, clean = self.tidy(False)
        clean.assert_not_called()
        self.assertFalse(any(p.fixed for p in found))

    def test_a_dirty_worktree_and_one_with_unpushed_commits_are_named_with_their_reason_and_never_removed(self):
        text = " ".join(p.text for p in self.tidy(True)[0])
        self.assertIn("uncommitted changes", text)
        self.assertIn("commits not on the default branch (s)", text)
        self.assertNotIn("merged (", text)

    def test_a_worktree_in_use_is_named_but_never_queued_and_a_decision_is_queued_once(self):  # #1840
        from lib import cmd_owner
        a, b, c = (self.root / n for n in ("busy", "running", "dirty"))
        for p in (a, b, c):
            scratch_repo(p)
        W = placement.Worktree
        trees = [W(a, "m", False, True, a), W(b, "m", False, True, b), W(c, "d", True, True, c)]
        with mock.patch.object(placement, "worktrees", return_value=trees), mock.patch.object(placement, "clean", return_value=[]), \
                mock.patch.object(placement, "held_reason", side_effect=lambda wt: "used in the last 2 hours, so a builder may still be working in it" if wt.path == a else ""), \
                mock.patch.object(placement, "_runs_olivercode", side_effect=lambda p: p == b):
            for _ in range(2):
                quiet(maintain.report, maintain.check_tidy(self.cfg, True, ps_text="", tasks_dir=self.root / "none"), True)
        open_steps = [i["step"] for i in cmd_owner.items() if i["status"] == "open"]
        self.assertEqual(1, len(open_steps))
        self.assertTrue(open_steps[0].startswith("maintain tidy: 1 worktree(s) stay for the owner's decision"))
        self.assertIn(str(c), open_steps[0])
        self.assertNotIn(str(a), open_steps[0])
        self.assertNotIn(str(b), open_steps[0])
        log = (self.home / "maintenance.log").read_text()
        self.assertIn(f"[REPORTED] in use: 1 worktree(s) stay while in use:", log)
        self.assertIn(f"{a} (used in the last 2 hours", log)

    def test_a_stray_process_older_than_a_day_is_listed_with_age_and_owner_and_another_accounts_is_not(self):
        ps = "11 05:00 me claude\n12 2-03:04:05 me /usr/bin/ffmpeg\n13 3-00:00:01 root launchd\n14 4-00:00:00 other /usr/bin/python3\n"
        with mock.patch("getpass.getuser", return_value="me"):
            text = " ".join(p.text for p in self.tidy(False, ps)[0])
        self.assertIn("process 12 (ffmpeg) owned by me has run 2 day(s)", text)
        self.assertNotIn("process 11", text)
        self.assertNotIn("launchd", text)
        self.assertNotIn("process 14", text)
        self.assertNotIn("other", text)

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
        origin = self.root / "origin.git"
        scratch_repo(origin, bare=True, branch="main")
        work = self.root / "work"
        scratch_repo(work, branch="main")
        git(work, "remote", "add", "origin", str(origin))
        (work / "a.txt").write_text("a")
        git(work, "add", "."); git(work, "commit", "-q", "-m", "one"); git(work, "push", "-q", "origin", "main")
        mine = self.root / "mine"
        git(self.root, "clone", "-q", str(origin), str(mine))
        (work / "a.txt").write_text("b")
        git(work, "commit", "-qam", "two"); git(work, "push", "-q", "origin", "main")
        return mine

    def test_a_clean_checkout_fast_forwards_and_reports_nothing_after(self):
        mine = self.clone()
        self.assertIn("1 commit(s) behind origin/main and clean", maintain.check_main_checkout(False, mine)[0].text)
        self.assertTrue(maintain.check_main_checkout(True, mine)[0].fixed)
        self.assertEqual([], maintain.check_main_checkout(False, mine))

    def test_an_untracked_file_does_not_make_the_checkout_edited(self):
        mine = self.clone()
        (mine / "scratch.txt").write_text("untracked")
        self.assertEqual((1, "clean"), maintain.main_checkout_lag(mine, fetch=True))

    def test_the_outsider_check_names_a_failure_and_does_not_raise(self):
        with mock.patch("lib.cmd_sweep.boards", side_effect=OSError("no boards")):
            found = maintain.check_outsiders(True)
        self.assertEqual(["outsiders"], [p.step for p in found])
        self.assertIn("no boards", found[0].text)

    def test_the_queue_check_closes_resolved_denials_on_fix_and_files_nothing(self):
        with mock.patch("lib.denials.close_resolved") as close, mock.patch("subprocess.run") as gh:
            self.assertEqual([], maintain.check_queues(False))
            close.assert_not_called()
            self.assertEqual([], maintain.check_queues(True))
        close.assert_called_once_with()
        gh.assert_not_called()

    def test_the_queue_check_names_a_failure_and_does_not_raise(self):
        with mock.patch("lib.denials.close_resolved", side_effect=OSError("disk full")):
            found = maintain.check_queues(True)
        self.assertEqual(["queues"], [p.step for p in found])
        self.assertIn("disk full", found[0].text)

    def test_an_edited_checkout_is_not_touched_and_health_counts_the_commits_behind(self):
        mine = self.clone()
        (mine / "a.txt").write_text("local edit")
        problem = maintain.check_main_checkout(True, mine)[0]
        self.assertFalse(problem.fixed)
        self.assertIn("1 commit(s) behind origin/main and edited", problem.text)
        self.assertEqual("local edit", (mine / "a.txt").read_text())
        self.assertEqual((1, "edited"), maintain.main_checkout_lag(mine))


if __name__ == "__main__":
    unittest.main()
