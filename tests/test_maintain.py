"""olivercode maintain repairs what is safe, reports what is not, and writes both to the logs."""

import contextlib
import fcntl
import io
import json
import os
import re
import shutil
import subprocess
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

from _maintain_case import Base
from _support import REPO_ROOT, git, quiet, scratch_repo, temp_dir
from lib import cli, cmd_fleet, cmd_install, cmd_owner, failure_log, gitfiles, health_checks, hygiene, intake, local_config, maintain, open_issues, outsiders, placement, repo_repair, repo_state, run_scope, smoke_runner


class TestRetiredJobs(Base):
    def test_a_job_for_a_removed_command_is_reported_and_removed_by_fix(self):
        agents = temp_dir(self)
        plist = agents / "com.olivercode.issues-page.plist"
        plist.write_text("x")
        with mock.patch.object(maintain.subprocess, "run"):
            self.assertEqual(["retiredjob"], [p.step for p in maintain.check_retired_jobs(False, agents)])
            self.assertTrue(plist.exists())
            self.assertTrue(maintain.check_retired_jobs(True, agents)[0].fixed)
        self.assertFalse(plist.exists())
        self.assertEqual([], maintain.check_retired_jobs(True, agents))

    def test_an_installed_job_of_a_removed_command_is_unloaded_and_deleted(self):
        agents = temp_dir(self)
        for label in cmd_install.REMOVED_JOBS:
            (agents / f"{label}.plist").write_text("<plist/>")
        kept = "com.olivercode.gh-replay"
        (agents / f"{kept}.plist").write_text("<plist/>")
        with mock.patch.object(maintain.subprocess, "run") as ran:
            gone = maintain.check_retired_jobs(True, agents)
        self.assertEqual(len(cmd_install.REMOVED_JOBS), len(gone))
        self.assertEqual([f"{kept}.plist"], sorted(p.name for p in agents.iterdir()))
        self.assertEqual(len(cmd_install.REMOVED_JOBS), ran.call_count)
        self.assertTrue(all(c.args[0][:2] == ["launchctl", "bootout"] for c in ran.call_args_list))
        for label in ("com.olivercode.gap-sweep", "com.olivercode.burndown", "com.olivercode.sweep", "com.olivercode.lessons"):
            self.assertIn(label, cmd_install.REMOVED_JOBS)

    def test_a_removed_command_stays_gone(self):
        removed = {"gap-sweep", "burndown", "sweep", "retro", "cutlist", "usage", "eval", "city", "workmap"}
        # Split each row on spaces and `|` so each alternative in a row is a name.
        # `status usage` is a part of `status`, and is not the removed `usage` command.
        named = {word for cmd, _ in cli.COMMANDS for word in re.findall(r"(?<![-\w])[a-z][\w-]*", cmd.replace("| usage [", "| ["))}
        self.assertEqual([], sorted(removed & named))
        done = subprocess.run([sys.executable, str(REPO_ROOT / "scripts" / "olivercode"), "retro"], capture_output=True, text=True)
        self.assertNotEqual(0, done.returncode)


class TestMemory(Base):
    """Daily maintenance reports low memory with its suggestions, and the pressure before and after its fixes, with no owner queue line (#1637).
    Fake readers stand in for `sysctl`, `top` and `ps`."""

    def setUp(self):
        super().setUp()
        from lib import session_reap
        self.levels = []
        for patch in (mock.patch.object(health_checks.sys, "platform", "darwin"),
                      mock.patch.object(health_checks, "_sysctl_text", lambda: f"kern.memorystatus_vm_pressure_level: {self.levels.pop(0)}\n"
                                        "vm.swapusage: total = 3072.00M  used = 1024.00M  free = 2048.00M\n"),
                      mock.patch.object(health_checks, "_top_text", lambda: "PID    MEM\n50    2G\n"),
                      mock.patch.object(health_checks, "_names_text", lambda: "50 1024 /opt/bin/editor\n"),
                      mock.patch.object(session_reap, "_ps", lambda *args: "50 /opt/bin/editor\n" if args[-1] == "pid=,command=" else "50 1 50 S /opt/bin/editor\n")):
            patch.start()
            self.addCleanup(patch.stop)

    def test_low_memory_is_reported_with_the_largest_processes_and_queues_nothing(self):
        from lib import cmd_owner
        self.levels = [2]
        problems = maintain.check_memory()
        _, out = quiet(maintain.report, problems, False)
        self.assertIn("[REPORTED] memory: memory is low: memory pressure warning with swap in use 1.0 GB. Largest by footprint: editor (process 50) 2.0 GB", out)
        self.assertIn("- editor (process 50) holds up to 2.0 GB: quit and reopen it", out)
        self.assertEqual([], cmd_owner.open_items())

    def test_fixes_under_pressure_report_what_they_removed_and_the_figures_before_and_after(self):
        from lib import cmd_owner
        steps = [maintain.Problem("run folders", "1 run folder(s) could not be removed", fixable=True, removed="1 run folder(s)"),
                 maintain.Problem("links", "links repaired", fixable=True, fixed=True), maintain.Problem("tidy", "2 worktree(s) stay")]
        self.levels = [1, 1]
        [problem] = maintain.check_memory((4, "2.0 GB", 0), steps)
        self.assertEqual("before this run's steps: memory pressure critical with swap in use 2.0 GB. After them: memory pressure normal with swap in use 1.0 GB. "
                         "The steps ended or removed: run folders: 1 run folder(s). Other work changes these figures too", problem.text)
        _, out = quiet(maintain.report, [problem], True)
        self.assertIn("[REPORTED] memory:", out)
        self.assertNotIn("Suggested", out)
        self.assertEqual([], cmd_owner.open_items())

    def test_a_step_that_fixed_only_part_still_reports_what_it_removed(self):
        repo = scratch_repo(self.root / "app")
        (repo / "a.txt").write_text("a")
        (repo / "b.txt").write_text("b")
        git(repo, "add", "."); git(repo, "commit", "-q", "-m", "x")
        (repo / "a 2.txt").write_text("a")  # identical, so deleted
        (repo / "b 2.txt").write_text("changed")  # newer, so kept
        os.utime(repo / "b.txt", (1, 1))
        tmp = temp_dir(self)
        folders = [tmp / "oc-run-999999999-gone", tmp / "oc-run-999999999-stuck"]
        for folder in folders:
            folder.mkdir()
        home = temp_dir(self)
        (home / "free.lock").write_text("")
        with mock.patch.object(maintain.run_scope, "remove", lambda path: path.name.endswith("gone") and path.rmdir()):
            steps = [*maintain.check_copies(self.cfg, True), *maintain.check_run_folders(True, str(tmp)),
                     *maintain.check_state(True, home, {"stateLogBytes": 0})]
        self.assertEqual([False, False], [p.fixed for p in steps[:2]])
        self.levels = [1, 1]
        [problem] = maintain.check_memory((2, "", 0), steps)
        self.assertIn("copies: app: 1 identical sync copy(ies) deleted and 0 older one(s) moved to the archive", problem.text)
        self.assertIn("run folders: 1 run folder(s) left by a crashed run: oc-run-999999999-gone;", problem.text)
        self.assertIn("state: 1 lock file(s): free.lock", problem.text)
        self.assertNotIn("still running", problem.text)

    def test_steps_that_only_checked_removed_nothing(self):
        repo = scratch_repo(self.root / "app")
        (repo / "a.txt").write_text("a")
        git(repo, "add", "."); git(repo, "commit", "-q", "-m", "x")
        (repo / "a 2.txt").write_text("a")
        self.levels = [1, 1]
        [problem] = maintain.check_memory((2, "", 0), maintain.check_copies(self.cfg, False))
        self.assertIn("The steps ended or removed: nothing.", problem.text)

    def test_normal_or_unreadable_pressure_before_and_after_reports_nothing(self):
        for before in (1, None):
            self.levels = [1, 1]
            self.assertEqual([], maintain.check_memory((before, "", 0), []))

    def test_a_fixing_run_reads_the_pressure_before_its_steps_and_a_check_only_run_does_not(self):
        steps = ("check_links", "check_worktrees", "check_branches", "check_icloud", "check_copies", "check_git_sync", "check_main_checkout", "check_outsiders",
                 "check_queues", "check_suite", "check_failure_gaps", "check_state", "check_run_folders", "check_hooks_path", "check_retired_jobs",
                 "check_job_python", "check_tidy", "check_synced", "check_placement", "check_docs", "check_worktree_hooks", "check_epics", "check_pull_requests")
        with mock.patch.multiple(maintain, **{name: mock.Mock(return_value=[]) for name in steps}), mock.patch.object(maintain.placement, "config"):
            self.levels = [2, 1, 1]
            texts = [p.text for p in maintain.run(True, health=False)]
            self.assertEqual(1, len(texts))
            self.assertIn("steps: memory pressure warning", texts[0])
            self.levels = [1]
            self.assertEqual([], maintain.run(False, health=False))


class TestPullRequests(Base):
    """The daily job gives each open pull request of a backlog repo one owner line, and closes it once the pull request settles (#1805)."""

    def pull(self, number, author="me"):
        return {"number": number, "user": {"login": author}, "html_url": f"https://github.com/o/r/pull/{number}"}

    @contextlib.contextmanager
    def backlog_repo(self, rows):
        """A backlog repo whose origin is o/r, whose open pull requests are read as `rows` (None for a failed read)."""
        repo = self.root / "app"
        (repo / ".git").mkdir(parents=True, exist_ok=True)
        (repo / "docs").mkdir(exist_ok=True)
        (repo / "docs" / "backlog-config.json").write_text(json.dumps({"repoOwner": "o", "repoName": "r"}))
        with contextlib.ExitStack() as patches:
            patches.enter_context(mock.patch.object(outsiders, "_rows", return_value=rows))
            patches.enter_context(mock.patch.object(maintain, "OC_ROOT", self.root / "oc"))
            patches.enter_context(mock.patch.object(maintain.agent_loop, "origin_of", return_value="o/r"))
            patches.enter_context(mock.patch.object(maintain.repo_repair, "adopted", return_value=[]))
            patches.enter_context(mock.patch.object(maintain.intake, "engine_checkout", return_value=False))
            yield outsiders._rows

    def daily(self, fix=False):
        """A daily run on this machine's config, with every other check returning nothing, then its report."""
        others = [n for n in dir(maintain) if n.startswith("check_") and n != "check_pull_requests"]
        with contextlib.ExitStack() as patches:
            for name in others:
                patches.enter_context(mock.patch.object(maintain, name, return_value=[]))
            for target, name, value in ((maintain.placement, "config", self.cfg), (maintain.repo_repair, "check", []),
                                        (health_checks, "memory_pressure", None)):
                patches.enter_context(mock.patch.object(target, name, return_value=value))
            problems = quiet(maintain.run, fix, None, False)[0]
            quiet(maintain.report, problems, fix)

    def lines(self):
        return [i["step"] for i in cmd_owner.items() if i["status"] == "open"]

    def test_an_open_pull_request_is_reported_and_queued_once_and_only_read(self):
        with self.backlog_repo([self.pull(12)]) as read:
            self.daily()
            self.daily()
        self.assertEqual(["maintain pull requests: o/r#12 is an open pull request by me: https://github.com/o/r/pull/12"], self.lines())
        self.assertEqual({"repos/o/r/pulls?state=open&per_page=100"}, {c.args[0] for c in read.call_args_list})

    def test_a_queued_pull_request_closes_once_it_is_merged_or_closed(self):
        with self.backlog_repo([self.pull(12)]):
            self.daily()
        self.assertEqual(1, len(self.lines()))
        with self.backlog_repo([]):
            self.daily(fix=True)
        self.assertEqual([], self.lines())

    def test_a_pull_request_the_outsider_check_queued_is_held_once(self):
        outsider = "outsider o/r#12 (pull request, open) by stranger: https://github.com/o/r/pull/12"
        cmd_owner.add("maintain", outsider)
        with self.backlog_repo([self.pull(12, "stranger")]):
            self.daily()
        self.assertEqual([outsider], self.lines())

    def test_a_failed_read_is_one_problem_and_closes_no_pull_request_line(self):
        with self.backlog_repo([self.pull(12)]):
            self.daily()
        with self.backlog_repo(None):
            [problem] = maintain.check_pull_requests(self.cfg)
            self.daily(fix=True)
        self.assertTrue(problem.unread)
        self.assertIn("the open pull requests of o/r were not checked: GitHub is held or the read failed", problem.text)
        self.assertIn("maintain pull requests: o/r#12 is an open pull request by me", self.lines()[0])


class TestHooksPath(Base):
    def repo(self):
        repo = scratch_repo(self.root / "app")
        (repo / ".githooks").mkdir()
        (repo / ".githooks" / "pre-commit").write_text("#!/bin/sh\n")
        (repo / ".githooks" / "pre-commit").chmod(0o755)
        return repo

    def test_an_absolute_hooks_path_is_reported_and_reset_by_fix(self):
        repo = self.repo()
        git(repo, "config", "core.hooksPath", str(repo / ".githooks"))
        found = maintain.check_hooks_path(self.cfg, fix=False)
        self.assertEqual(["hookspath"], [p.step for p in found])
        self.assertFalse(found[0].fixed)
        maintain.check_hooks_path(self.cfg, fix=True)
        self.assertEqual(".githooks", git(repo, "config", "--get", "core.hooksPath").stdout.strip())

    def test_the_relative_value_and_an_unset_path_report_nothing(self):
        repo = self.repo()
        self.assertEqual([], maintain.check_hooks_path(self.cfg, fix=True))
        git(repo, "config", "core.hooksPath", ".githooks")
        self.assertEqual([], maintain.check_hooks_path(self.cfg, fix=True))


class TestLinks(Base):
    def test_a_dangling_link_is_repaired_by_install(self):
        (self.claude / "CLAUDE.md").symlink_to(self.claude / "gone.md")
        good = self.claude / "good.md"
        good.write_text("x")
        installed = []
        def install():
            (self.claude / "CLAUDE.md").unlink()
            (self.claude / "CLAUDE.md").symlink_to(good)
            installed.append(1)
        problems = maintain.check_links(True, install=install)
        self.assertTrue(problems[0].fixed)
        self.assertEqual(installed, [1])

    def test_sound_links_report_nothing_and_without_fix_nothing_changes(self):
        self.assertEqual(maintain.check_links(True), [])
        (self.claude / "CLAUDE.md").symlink_to(self.claude / "gone.md")
        problems = maintain.check_links(False, install=lambda: self.fail("must not install"))
        self.assertFalse(problems[0].fixed)
        self.assertTrue(problems[0].fixable)


class TestWorktrees(Base):
    def make(self):
        repo = self.root / "app"
        scratch_repo(repo)
        (repo / "a.txt").write_text("a")
        git(repo, "add", "."); git(repo, "commit", "-q", "-m", "x")
        wt = temp_dir(self) / "wt"
        git(repo, "worktree", "add", "-q", "-b", "side", str(wt))
        import shutil
        shutil.rmtree(wt)
        return repo

    def test_a_worktree_with_no_folder_is_pruned_by_fix_and_left_by_a_check(self):
        repo = self.make()
        self.assertFalse(maintain.check_worktrees(self.cfg, False)[0].fixed)
        self.assertEqual(len(maintain.check_worktrees(self.cfg, False)), 1)
        self.assertTrue(maintain.check_worktrees(self.cfg, True)[0].fixed)
        self.assertEqual(maintain.check_worktrees(self.cfg, False), [])
        self.assertTrue(repo.exists())


class TestBranches(Base):
    def make(self):
        repo = self.root / "app"
        scratch_repo(repo)
        (repo / "a.txt").write_text("a")
        git(repo, "add", "."); git(repo, "commit", "-q", "-m", "x")
        git(repo, "branch", "-M", "main")
        git(repo, "branch", "done")  # at main's tip, so merged
        git(repo, "checkout", "-q", "-b", "old")
        (repo / "b.txt").write_text("b")
        git(repo, "add", "."); git(repo, "commit", "-q", "-m", "y")
        git(repo, "checkout", "-q", "main")
        return repo

    def test_a_merged_branch_is_listed_and_deleted_with_fix_and_an_unmerged_young_one_is_left(self):
        repo = self.make()
        found = maintain.check_branches(self.cfg, False)
        self.assertEqual(["branches"], [p.step for p in found])
        self.assertIn("done", found[0].text)
        self.assertTrue(found[0].fixable)
        fixed = maintain.check_branches(self.cfg, True)
        self.assertTrue(fixed[0].fixed)
        branches = git(repo, "branch", "--format=%(refname:short)").stdout.split()
        self.assertEqual(["main", "old"], sorted(branches))

    def test_an_unmerged_branch_older_than_a_day_with_no_worktree_is_reported_and_never_deleted(self):
        repo = self.make()
        git(repo, "branch", "-d", "done")
        import time
        found = maintain.check_branches(self.cfg, True, now=time.time() + 25 * 3600)
        self.assertEqual(1, len(found))
        self.assertIn("old", found[0].text)
        self.assertFalse(found[0].fixable)
        self.assertIn("old", git(repo, "branch", "--format=%(refname:short)").stdout.split())

    def test_a_branch_a_worktree_has_checked_out_is_left_alone(self):
        repo = self.make()
        git(repo, "worktree", "add", "-q", str(temp_dir(self) / "wt"), "done")
        import time
        self.assertEqual([p for p in maintain.check_branches(self.cfg, True, now=time.time() + 25 * 3600) if "done" in p.text], [])
        self.assertIn("done", git(repo, "branch", "--format=%(refname:short)").stdout.split())


class TestIcloud(Base):
    def test_evicted_git_files_are_downloaded(self):
        repo = self.root / "app"
        scratch_repo(repo)
        state = {"left": [repo / ".git" / "HEAD"]}
        def fake_dataless(_repo):
            return list(state["left"])
        def fake_download(paths, seconds=0):
            state["left"] = []
            return len(paths)
        with mock.patch.object(maintain, "dataless_files", fake_dataless), mock.patch.object(maintain.hygiene, "download", fake_download):
            self.assertTrue(maintain.check_icloud(self.cfg, True)[0].fixed)


class TestCopies(Base):
    def make(self):
        repo = self.root / "app"
        scratch_repo(repo)
        (repo / "a.txt").write_text("a")
        git(repo, "add", "."); git(repo, "commit", "-q", "-m", "x")
        return repo

    def test_identical_copy_is_deleted_and_older_copy_is_archived(self):
        repo = self.make()
        (repo / "a 2.txt").write_text("a")
        (repo / "b.txt").write_text("new"); (repo / "b 2.txt").write_text("old")
        os.utime(repo / "b 2.txt", (1, 1))
        found = maintain.check_copies(self.cfg, True)
        self.assertTrue(found[0].fixed)
        self.assertFalse((repo / "a 2.txt").exists())
        self.assertEqual((self.cfg.archive / "stray-copies" / "app" / "b 2.txt").read_text(), "old")

    def test_a_newer_differing_copy_is_kept_for_the_owner(self):
        repo = self.make()
        (repo / "a 2.txt").write_text("changed")
        os.utime(repo / "a.txt", (1, 1))
        found = maintain.check_copies(self.cfg, True)
        self.assertFalse(found[0].fixed)
        self.assertEqual((repo / "a 2.txt").read_text(), "changed")

    def test_checking_only_deletes_nothing_and_a_clean_repo_reports_nothing(self):
        repo = self.make()
        (repo / "Chapter 2.txt").write_text("x")  # a number with no original is not a copy
        self.assertEqual(maintain.check_copies(self.cfg, False), [])
        (repo / "a 2.txt").write_text("a")
        self.assertTrue(maintain.check_copies(self.cfg, False)[0].fixable)
        self.assertTrue((repo / "a 2.txt").exists())

    def test_an_evicted_pair_is_downloaded_then_compared_and_a_dry_run_downloads_nothing(self):
        repo = self.make()
        (repo / "a 2.txt").write_text("a")
        state = {"evicted": True}
        fetched = []
        def fake_fetch(paths):
            fetched.extend(paths)
            state["evicted"] = False
        with mock.patch.object(hygiene, "evicted", side_effect=lambda p: state["evicted"]), \
                mock.patch.object(hygiene, "download", fake_fetch):
            self.assertEqual("newer", hygiene.stray_copies(repo)[0].verdict)  # no fetch given: left alone
            self.assertEqual([], fetched)
            problem = maintain.check_copies(self.cfg, True)[0]
        self.assertTrue(problem.fixed)
        self.assertEqual(2, len(fetched))
        self.assertFalse((repo / "a 2.txt").exists())

    def test_an_evicted_copy_is_never_read_and_one_that_stays_evicted_after_the_download_is_kept(self):
        repo = self.make()
        (repo / "a 2.txt").write_text("a")
        for download in (hygiene.download, lambda paths: None):
            with self.subTest(download=download), mock.patch.object(hygiene, "evicted", return_value=True), mock.patch.object(hygiene, "download", download):
                self.assertFalse(maintain.check_copies(self.cfg, True)[0].fixed)
                self.assertTrue((repo / "a 2.txt").exists())


SUITE_PASS = "  Ran 40 tests across 3 modules, all passed\nrun-tests: tests passed on commit abc123\n"
SUITE_FAIL = ("--- test_maintain ---\nRan 9 tests in 2.0s\nFAILED (failures=2)\n"
              "--- test_policy ---\nRan 12 tests in 1.0s\nFAILED (failures=1)\n"
              "  Ran 40 tests across 3 modules, 2 failed: test_maintain, test_policy\n"
              "=== validate: python smoke tests FAILED ===\nrun-tests: tests FAILED on commit abc123\n")


class TestCleanCloneSuite(unittest.TestCase):
    """The daily job runs the clean-clone suite once and records it; health fails a failed or stale record and names its modules (#977)."""

    def setUp(self):
        self.record = temp_dir(self) / "clean-clone-suite.json"
        self.settings = self.record.with_name("local.json")
        self.settings.write_text('{"engineBranch": "staging"}')  # a maintainer's install
        patch = mock.patch.dict(os.environ, {"OLIVERCODE_LOCAL_CONFIG": str(self.settings)})
        patch.start()
        self.addCleanup(patch.stop)

    def test_a_user_install_runs_no_suite_and_health_asks_for_no_result(self):  # #1596
        self.settings.write_text("{}")
        with mock.patch.object(maintain, "run_clean_clone_suite") as run:
            self.assertEqual([], maintain.check_suite(True, record=self.record))
        run.assert_not_called()
        self.assertEqual(((0, 0, 0), ""), self.health(maintain.suite_record(1, SUITE_FAIL)))

    def test_the_role_line_names_a_user_or_a_maintainer(self):  # #1596
        self.assertIn("is a maintainer", health_checks.role_line())
        self.assertIn("only when dailyRepoChanges is true, files its faults", health_checks.role_line())  # #1832
        self.settings.write_text("{}")
        self.assertIn("is a user", health_checks.role_line())

    def test_a_green_run_records_its_commit_exit_code_and_test_count(self):
        self.assertEqual({"commit": "abc123", "exit": 0, "tests": 40, "failed": []}, {k: v for k, v in maintain.suite_record(0, SUITE_PASS).items() if k != "at"})

    def test_a_failed_run_records_the_failing_modules(self):
        record = maintain.suite_record(1, SUITE_FAIL)
        self.assertEqual((1, 40, ["test_maintain", "test_policy"]), (record["exit"], record["tests"], record["failed"]))

    def test_the_daily_run_runs_the_suite_once_and_writes_the_record(self):
        with mock.patch.object(maintain, "run_clean_clone_suite", return_value=maintain.suite_record(0, SUITE_PASS)) as run:
            self.assertEqual([], maintain.check_suite(True, record=self.record))
        run.assert_called_once()
        self.assertEqual(0, json.loads(self.record.read_text())["exit"])

    def test_a_check_only_run_runs_no_suite(self):
        with mock.patch.object(maintain, "run_clean_clone_suite") as run:
            self.assertEqual([], maintain.check_suite(False, record=self.record))
        run.assert_not_called()
        self.assertFalse(self.record.exists())

    def health(self, record, head=""):
        self.record.write_text(json.dumps(record))
        with contextlib.redirect_stdout(io.StringIO()) as out:
            return health_checks._check_clean_clone_suite(self.record, head=head), out.getvalue()

    def test_a_failed_daily_run_is_a_problem_that_names_the_modules(self):
        with mock.patch.object(maintain, "run_clean_clone_suite", return_value=maintain.suite_record(1, SUITE_FAIL)):
            problems = maintain.check_suite(True, record=self.record)
        self.assertEqual(["suite"], [p.step for p in problems])
        self.assertIn("test_maintain, test_policy", problems[0].text)

    def test_health_fails_a_recorded_failure_and_names_its_modules(self):
        result, out = self.health(maintain.suite_record(1, SUITE_FAIL))
        self.assertEqual((0, 1, 0), result)
        self.assertIn("[FAIL]", out)
        self.assertIn("test_maintain, test_policy", out)

    def test_health_fails_a_record_older_than_two_days(self):
        record = maintain.suite_record(0, SUITE_PASS)
        record["at"] -= 3 * 86400
        result, out = self.health(record)
        self.assertEqual((0, 1, 0), result)
        self.assertIn("3.0 days ago", out)

    def test_health_does_not_count_a_record_for_another_commit(self):
        result, out = self.health({**maintain.suite_record(1, SUITE_FAIL), "commit": "a" * 40}, head="b" * 40)
        self.assertEqual((0, 0, 1), result)
        self.assertIn("[INFO]", out)
        self.assertIn("aaaaaaaa", out)

    def test_health_passes_a_fresh_green_record(self):
        self.assertEqual((1, 0, 0), self.health(maintain.suite_record(0, SUITE_PASS))[0])


class TestDailyRow(unittest.TestCase):
    """The daily run keeps one run-log row of what health found, and on a maintainer's install what the suite found (#1607, #1732)."""

    HEALTH = "  [OK] fine\n  [WARN] gh is signed out\n  [FAIL] a link is broken\n  [FAIL] the suite failed\n  [INFO] note\n"

    def setUp(self):
        self.home = temp_dir(self)
        settings = self.home / "local.json"
        settings.write_text('{"engineBranch": "staging"}')
        others = ("check_links", "check_worktrees", "check_branches", "check_icloud", "check_copies", "check_git_sync", "check_main_checkout",
                  "check_outsiders", "check_queues", "check_failure_gaps", "check_state", "check_hooks_path", "check_retired_jobs", "check_job_python",
                  "check_tidy", "check_synced", "check_placement", "check_docs", "check_worktree_hooks", "check_memory", "check_epics", "check_pull_requests")
        record = maintain.suite_record(1, SUITE_FAIL)

        def health():
            print(self.HEALTH)
            return 1

        for patch in (mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(self.home), "OLIVERCODE_LOCAL_CONFIG": str(settings)}),
                      mock.patch.multiple(maintain, **{name: mock.Mock(return_value=[]) for name in others}),
                      mock.patch.object(maintain.placement, "config"),
                      mock.patch.object(health_checks, "_sysctl_text", lambda: ""),
                      mock.patch.object(maintain, "run_clean_clone_suite", return_value=record),
                      mock.patch.object(maintain.repo_repair, "check", return_value=[]),
                      mock.patch("lib.cmd_health.command_health", health)):
            patch.start()
            self.addCleanup(patch.stop)
        self.settings = settings

    def rows(self):
        log = self.home / "run-log.jsonl"
        return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []

    def test_one_row_holds_the_commit_each_health_failure_and_warning_and_the_suite_result(self):
        maintain.run(True)
        [row] = self.rows()
        self.assertEqual(("daily", "abc123", 1, 40), (row["check"], row["commit"], row["suite_exit"], row["tests"]))
        self.assertEqual(["a link is broken", "the suite failed"], row["health_failures"])
        self.assertEqual(["gh is signed out"], row["health_warnings"])
        self.assertRegex(row["at"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")

    def test_status_and_watch_read_no_daily_row(self):
        from lib import cmd_status
        maintain.run(True)
        self.assertEqual([], cmd_status.run_log())

    def test_a_check_only_run_writes_no_row_and_a_users_run_writes_one_with_no_suite_field(self):
        maintain.run(False)
        self.assertEqual([], self.rows())
        self.settings.write_text("{}")
        maintain.run(True)
        [row] = self.rows()
        self.assertEqual(("daily", ["a link is broken", "the suite failed"], ["gh is signed out"]),
                         (row["check"], row["health_failures"], row["health_warnings"]))
        self.assertEqual(set(), {"suite_exit", "tests"} & set(row))
        maintain.run_clean_clone_suite.assert_not_called()


class RepoRepairCase(Base):
    """An adopted clone under repoRoot with its remote, and GitHub faked. The remote and its work clone live outside repoRoot, so only the
    adopted clone is scanned."""

    def setUp(self):
        super().setUp()
        patches = {
            "epic": mock.patch.object(intake, "epic_of", return_value=("owner/mine", 900, "open")),
            "opened": mock.patch.object(open_issues, "fetch", return_value=[]),
            "file": mock.patch.object(intake, "file_story", return_value=42),
            "private": mock.patch.object(local_config, "private_repos", return_value={}),
            "device": mock.patch.object(placement, "belongs_to_other_device", return_value=False),
            "backlog": mock.patch.object(intake, "has_backlog_config", return_value=True),
            "archived": mock.patch.dict(os.environ, {"OLIVERCODE_ARCHIVED": "off"}),
            "visible": mock.patch.object(cmd_fleet, "repo_visibility", return_value=("private", "")),  # no gh call from a test
        }
        for name, patch in patches.items():
            setattr(self, name, patch.start())
            self.addCleanup(patch.stop)
        self.mine = self.clone()

    def clone(self):
        remote = temp_dir(self)
        origin = remote / "origin.git"
        scratch_repo(origin, bare=True, branch="main")
        self.work = remote / "work"
        scratch_repo(self.work, branch="main")
        git(self.work, "remote", "add", "origin", str(origin))
        (self.work / "QUALITY_BASELINE.md").write_text("standards\n")
        git(self.work, "add", "."); git(self.work, "commit", "-q", "-m", "one"); git(self.work, "push", "-q", "origin", "main")
        mine = self.root / "mine"
        git(self.root, "clone", "-q", str(origin), str(mine))
        return mine

    def push_one_more(self):
        (self.work / "a.txt").write_text("b")
        git(self.work, "add", "."); git(self.work, "commit", "-q", "-m", "two"); git(self.work, "push", "-q", "origin", "main")

    def head(self, repo):
        return git(repo, "rev-parse", "HEAD").stdout.strip()


class TestRepoRepair(RepoRepairCase):
    """Daily maintenance brings each adopted repo level with its remote and files one repair story for its setup gaps (#1643)."""

    GAP = [health_checks.Gap("validation", "it has no validation command", "olivercode bootstrap mine", ("scripts/validate.sh",))]

    def setUp(self):
        super().setUp()
        patch = mock.patch.object(health_checks, "_file_gaps", return_value=[])
        self.gaps = patch.start()
        self.addCleanup(patch.stop)
        patch = mock.patch.object(cmd_fleet, "hook_plan", return_value=cmd_fleet.HookPlan(False, False, False, []))  # hooks are TestHookRepair's
        patch.start()
        self.addCleanup(patch.stop)

    def test_a_clean_checkout_behind_its_remote_is_fast_forwarded_with_fix(self):
        self.push_one_more()
        problems = repo_repair.check(self.cfg, True)
        self.assertEqual(git(self.mine, "rev-parse", "origin/main").stdout.strip(), self.head(self.mine))
        self.assertEqual([("repair", True, True)], [(p.step, p.fixable, p.fixed) for p in problems])
        self.assertIn("fast-forwarded 1 commit(s) to origin/main", problems[0].text)

    def test_check_only_names_the_lag_and_moves_nothing(self):
        self.push_one_more()
        before = self.head(self.mine)
        problems = repo_repair.check(self.cfg, False)
        self.assertEqual(before, self.head(self.mine))
        self.assertEqual([("repair", True, False)], [(p.step, p.fixable, p.fixed) for p in problems])
        self.assertIn("1 commit(s) behind origin/main and clean", problems[0].text)

    def test_the_daily_job_writes_to_repos_and_github_only_with_daily_repo_changes_on(self):  # #1832
        self.push_one_more()
        before, gone = self.head(self.mine), temp_dir(self) / "gone"
        self.gaps.return_value = self.GAP
        settings = temp_dir(self) / "local.json"
        others = [n for n in dir(maintain) if n.startswith("check_") and n not in ("check_repos", "check_worktrees")]
        with mock.patch.multiple(maintain, **{name: mock.Mock(return_value=[]) for name in others}), \
                mock.patch.object(maintain.placement, "config", return_value=self.cfg), \
                mock.patch.object(health_checks, "memory_pressure", return_value=None), \
                mock.patch.object(intake, "bugs") as bugs, \
                mock.patch.dict(os.environ, {"OLIVERCODE_LOCAL_CONFIG": str(settings)}):
            for on in (False, True):
                with self.subTest(on=on):
                    settings.write_text(json.dumps({"dailyRepoChanges": on}))
                    git(self.mine, "worktree", "add", "-q", "--detach", str(gone))
                    shutil.rmtree(gone)
                    code, _ = quiet(maintain.command_maintain, ["--fix"])
                    report = (failure_log.home() / "maintenance.log").read_text().split("OliverCode maintain ")[-1]
                    self.assertNotIn("gone", git(self.mine, "worktree", "list").stdout)  # machine upkeep runs either way
                    self.assertEqual((on, on, on), (self.head(self.mine) != before, self.file.called, bugs.called))
                    self.assertEqual(2 if on else 0, bugs.call_count)  # a fix run reads each of two repos once: OliverCode and the one repo here
                    self.assertEqual(not on, "set dailyRepoChanges" in report)
                    if not on:
                        self.assertEqual(0, code)
                        for words in ("behind origin/main and clean", "a repair story would be filed in Backlog. To turn this on",
                                      "bug intake did not run", "no finished epic was closed", "set dailyRepoChanges to true"):
                            self.assertIn(words, report)
            settings.write_text(json.dumps({"dailyRepoChanges": True}))  # #1868: a check only run files nothing
            calls = bugs.call_count
            quiet(maintain.command_maintain, [])
            self.assertEqual(calls, bugs.call_count)
            self.assertIn("bug intake did not run", (failure_log.home() / "maintenance.log").read_text().split("OliverCode maintain ")[-1])

    def test_an_edited_checkout_is_left_as_it_is_and_the_report_says_why(self):
        self.push_one_more()
        (self.mine / "QUALITY_BASELINE.md").write_text("edited\n")
        before = self.head(self.mine)
        problems = repo_repair.check(self.cfg, True)
        self.assertEqual(before, self.head(self.mine))
        self.assertEqual([("repair", False, False)], [(p.step, p.fixable, p.fixed) for p in problems])
        self.assertIn("and edited, so it was not updated", problems[0].text)

    def test_a_checkout_off_its_default_branch_is_left_as_it_is_and_the_report_says_why(self):
        self.push_one_more()
        git(self.mine, "checkout", "-q", "-b", "topic")
        before = self.head(self.mine)
        problems = repo_repair.check(self.cfg, True)
        self.assertEqual(before, self.head(self.mine))
        self.assertIn("and off main, so it was not updated", problems[0].text)

    def test_a_repo_with_a_setup_gap_and_an_open_epic_gets_one_backlog_story_and_no_second_while_it_is_open(self):
        self.gaps.return_value = self.GAP
        problems = repo_repair.check(self.cfg, True)
        self.file.assert_called_once()
        self.assertEqual("Repair the setup of mine", self.file.call_args.args[2])
        self.assertEqual("Backlog", self.file.call_args.kwargs["status"])
        self.assertIn("Epic: #900", self.file.call_args.args[3])
        self.assertIn("filed repair story #42 in Backlog", problems[0].text)
        self.assertTrue(problems[0].fixed)
        self.opened.return_value = [{"number": 42, "title": "Repair the setup of mine"}]
        again = repo_repair.check(self.cfg, True)
        self.file.assert_called_once()
        self.assertIn("a repair story is already open", again[0].text)

    def test_a_check_only_run_names_the_story_it_would_file_and_files_none(self):
        self.gaps.return_value = self.GAP
        problems = repo_repair.check(self.cfg, False)
        self.file.assert_not_called()
        self.assertEqual([("repair", True, False)], [(p.step, p.fixable, p.fixed) for p in problems])
        self.assertIn("would be filed in Backlog (run with --fix)", problems[0].text)

    def test_a_repo_with_a_setup_gap_and_a_closed_epic_gets_one_backlog_story_under_that_epic(self):
        self.gaps.return_value = self.GAP
        self.epic.return_value = ("owner/mine", 900, "closed")
        problems = repo_repair.check(self.cfg, True)
        self.file.assert_called_once()
        self.assertEqual("Backlog", self.file.call_args.kwargs["status"])
        self.assertIn("Epic: #900", self.file.call_args.args[3])
        self.assertIn("filed repair story #42 in Backlog", problems[0].text)

    def test_a_repo_with_a_gap_and_no_epic_files_nothing_and_names_the_config_key(self):
        self.gaps.return_value = self.GAP
        self.epic.return_value = ("owner/mine", 900, "gone")
        problems = repo_repair.check(self.cfg, True)
        self.file.assert_not_called()
        self.assertIn("no errorEpic", problems[0].text)
        self.assertIn("errorEpic", problems[0].text)

    def test_a_repo_oliver_code_may_not_write_in_files_nothing_and_says_why_without_asking_for_the_key(self):  # #1744
        def refused(where, root, asked):
            asked["owner/mine", where] = "this account cannot push to owner/mine"
            return "owner/mine", 900, "refused"

        self.gaps.return_value = self.GAP
        self.epic.side_effect = refused
        problems = repo_repair.check(self.cfg, True)
        self.file.assert_not_called()
        self.assertIn("no repair story is filed: this account cannot push to owner/mine", problems[0].text)
        self.assertNotIn("errorEpic", problems[0].text)

    def test_a_repo_left_unrepaired_is_tried_again_on_the_next_run_and_queues_no_owner_line(self):
        from lib import cmd_owner
        self.gaps.return_value = self.GAP
        self.epic.return_value = ("owner/mine", 900, "gone")
        self.push_one_more()
        for _ in range(2):
            problems = repo_repair.check(self.cfg, True)
            quiet(maintain.report, problems, True)
        self.assertEqual(2, self.epic.call_count)
        self.assertEqual([], [i for i in cmd_owner.items() if i["status"] == "open"])

    def test_an_archived_repo_or_one_of_another_device_is_skipped_and_one_without_a_baseline_is_not_adopted(self):
        self.push_one_more()
        before = self.head(self.mine)
        for name, value in (("skipped", True), ("other", False)):
            with self.subTest(name=name), mock.patch.object(repo_state, "skipped", return_value=value), \
                    mock.patch.object(placement, "belongs_to_other_device", return_value=name == "other"):
                self.assertEqual([], repo_repair.check(self.cfg, True))
        (self.mine / "QUALITY_BASELINE.md").unlink()
        self.assertEqual([], repo_repair.check(self.cfg, True))
        self.assertEqual(before, self.head(self.mine))


class TestSetupRepair(RepoRepairCase):
    """Daily maintenance repairs each adopted repo's managed files, permission policy and ignore rules in one local commit (#1644).
    A scratch OliverCode checkout ships two versions of one managed file and one version of another."""

    REPAIRED = [".gitignore", ".olivercode/policy.json", "QUALITY_BASELINE.md", "scripts/docs_check.py"]

    def setUp(self):
        super().setUp()
        self.oc = scratch_repo(temp_dir(self, resolve=True) / "oc")
        manifest = {"templatedFiles": [{"source": f"t/{target}", "target": target, "mode": "strict"}
                                       for target in ("QUALITY_BASELINE.md", "scripts/docs_check.py")]}
        self.ship({"shared/project-bootstrap-manifest.json": json.dumps(manifest), "t/QUALITY_BASELINE.md": "standards\n",
                   "t/scripts/docs_check.py": "print('docs')\n"})
        self.ship({"t/QUALITY_BASELINE.md": "standards, newer\n"})
        patch = mock.patch.object(local_config, "OC_ROOT", self.oc)
        patch.start()
        self.addCleanup(patch.stop)
        for key, value in (("user.email", "test@example.invalid"), ("user.name", "Test"), ("core.hooksPath", ".git/hooks")):
            git(self.mine, "config", key, value)
        self.publish({".gitignore": ".env\n"})

    def ship(self, files):
        self.write(self.oc, files)
        git(self.oc, "add", "."); git(self.oc, "commit", "-q", "-m", "ship")

    def write(self, repo, files):
        for name, text in files.items():
            (repo / name).parent.mkdir(parents=True, exist_ok=True)
            (repo / name).write_text(text)

    def publish(self, files):
        self.write(self.work, files)
        git(self.work, "add", "."); git(self.work, "commit", "-q", "-m", "more"); git(self.work, "push", "-q", "origin", "main")
        git(self.mine, "pull", "-q")

    def run_repair(self, fix=True):
        return " | ".join(p.text for p in repo_repair.check(self.cfg, fix))

    def untouched(self, before):
        self.assertEqual(before, self.head(self.mine))
        self.assertFalse((self.mine / "scripts").exists())
        self.assertFalse((self.mine / ".olivercode").exists())

    def test_a_clean_repair_commits_only_the_repaired_files_citing_the_story_and_pushes_nothing(self):
        (self.mine / "notes.txt").write_text("unrelated\n")
        git(self.mine, "add", "notes.txt")
        before = self.head(self.mine)
        text = self.run_repair()
        self.assertEqual(before, git(self.mine, "rev-parse", "HEAD~1").stdout.strip(), text)
        self.assertEqual(before, git(self.mine, "rev-parse", "origin/main").stdout.strip())
        self.assertEqual(self.REPAIRED, sorted(git(self.mine, "show", "--name-only", "--format=", "HEAD").stdout.split()))
        self.assertIn("(#42)", git(self.mine, "log", "-1", "--format=%s").stdout)
        self.assertEqual("standards, newer\n", (self.mine / "QUALITY_BASELINE.md").read_text())
        self.assertEqual("print('docs')\n", (self.mine / "scripts" / "docs_check.py").read_text())
        self.assertEqual("A  notes.txt\n", git(self.mine, "status", "--porcelain").stdout)
        self.assertEqual({"validation", "tests"}, {gap.requirement for gap in health_checks._file_gaps(self.mine, self.oc)})
        self.assertIn("citing #42", text)

    def test_a_check_only_run_names_the_repair_and_writes_nothing(self):
        before = self.head(self.mine)
        self.assertIn("would be repaired and committed (run with --fix)", self.run_repair(fix=False))
        self.untouched(before)

    def test_uncommitted_work_in_a_file_to_repair_leaves_the_repo_as_it_is(self):
        (self.mine / ".gitignore").write_text(".env\nmine\n")
        before = self.head(self.mine)
        self.assertIn("because .gitignore holds uncommitted work", self.run_repair())
        self.untouched(before)
        self.assertEqual(".env\nmine\n", (self.mine / ".gitignore").read_text())

    def test_a_changed_managed_file_stays_and_is_named(self):
        self.publish({"QUALITY_BASELINE.md": "our own check\n"})
        text = self.run_repair()
        self.assertIn("QUALITY_BASELINE.md matches no shipped copy, so it stays", text)
        self.assertEqual("our own check\n", (self.mine / "QUALITY_BASELINE.md").read_text())
        self.assertNotIn("QUALITY_BASELINE.md", git(self.mine, "show", "--name-only", "--format=", "HEAD").stdout)

    def test_a_refused_commit_puts_the_files_back_and_says_why(self):
        hook = self.mine / ".git" / "hooks" / "pre-commit"
        self.write(self.mine, {".git/hooks/pre-commit": "#!/bin/sh\necho no entry >&2\nexit 1\n"})
        hook.chmod(0o755)
        before = self.head(self.mine)
        text = self.run_repair()
        self.assertIn("the repo's own gates refused it (no entry), so the files are back as they were", text)
        self.untouched(before)
        self.assertEqual("", git(self.mine, "status", "--porcelain", "--untracked-files=all").stdout)
        self.assertEqual("standards\n", (self.mine / "QUALITY_BASELINE.md").read_text())

    def test_an_unpushed_repair_is_named_and_no_second_one_is_made(self):
        self.run_repair()
        waiting = git(self.mine, "rev-parse", "--short", "HEAD").stdout.strip()
        git(self.mine, "rm", "-q", ".olivercode/policy.json"); git(self.mine, "commit", "-q", "-m", "drop")
        before = self.head(self.mine)
        self.assertIn(f"repair commit {waiting} waits to be pushed, so no second one is made", self.run_repair())
        self.assertEqual(before, self.head(self.mine))
        self.assertFalse((self.mine / ".olivercode" / "policy.json").exists())

    def test_a_checkout_that_is_not_level_or_has_no_story_to_cite_is_not_repaired(self):
        self.epic.return_value = ("owner/mine", 900, "gone")
        before = self.head(self.mine)
        self.assertIn("because there is no repair story to cite", self.run_repair())
        self.untouched(before)
        self.epic.return_value = ("owner/mine", 900, "open")
        git(self.mine, "commit", "-q", "--allow-empty", "-m", "local")
        before = self.head(self.mine)
        self.assertIn("because main is not level with origin/main", self.run_repair())
        self.untouched(before)

    def test_an_open_repair_story_is_the_one_cited(self):
        self.opened.return_value = [{"number": 7, "title": "Repair the setup of mine"}]
        self.run_repair()
        self.assertIn("(#7)", git(self.mine, "log", "-1", "--format=%s").stdout)

    def test_a_recorded_exception_is_not_repaired(self):
        self.publish({"docs/repo-structure-contract.md": "## Contract exceptions\n- ignore: kept short. Expires 2999-01-01\n"})
        self.run_repair()
        self.assertEqual(".env\n", (self.mine / ".gitignore").read_text())
        self.assertTrue((self.mine / ".olivercode" / "policy.json").is_file())

    def test_a_health_failure_for_a_repaired_gap_queues_no_owner_line(self):
        from lib import cmd_owner
        lines = [f"mine: {requirement}: short. Fix: x" for requirement in ("managed-files", "permission-policy", "ignore")]

        def health():
            print("\n".join(f"  [FAIL] {line}" for line in [*lines, "mine: hooks: core.hooksPath is unset. Fix: x"]))
            return 1

        with mock.patch("lib.cmd_health.command_health", health):
            _, out = quiet(maintain.report, maintain.check_health(), True)
        for line in lines:
            self.assertIn(f"[REPORTED] repair: {line}", out)
        self.assertEqual(["maintain health: 1 repo(s) fail the hooks requirement, each fixed with its command: mine (`x`)"],
                         [item["step"] for item in cmd_owner.items() if item["status"] == "open"])


class TestHookRepair(RepoRepairCase):
    """Daily maintenance updates an adopted repo's hook files and test runner copy, citing its repair story, when no check would go (#1645).
    The fake OliverCode ships a hook template for each hook that names one check, and the real runner as its current copy."""

    HOOKS = ("pre-commit", "pre-commit-private", "pre-push", "commit-msg")
    CURRENT = REPO_ROOT / "scripts" / "lib" / "smoke_runner.py"

    def setUp(self):
        super().setUp()
        patch = mock.patch.object(health_checks, "_file_gaps", return_value=[])
        patch.start()
        self.addCleanup(patch.stop)
        self.oc = scratch_repo(temp_dir(self, resolve=True) / "oc")
        templates = self.oc / "core" / "templates" / "project"
        templates.mkdir(parents=True)
        for name in self.HOOKS:
            (templates / name).write_text(f"#!/bin/sh\n# Generated by the repo's hook generator\nGATE_NAME=\"{name}\"\nexit 0\n")
            (templates / name).chmod(0o755)
        git(self.oc, "add", "."); git(self.oc, "commit", "-q", "-m", "ship the hooks")
        patch = mock.patch.object(local_config, "OC_ROOT", self.oc)
        patch.start()
        self.addCleanup(patch.stop)
        for key, value in (("user.email", "test@example.invalid"), ("user.name", "Test")):
            git(self.mine, "config", key, value)

    def install_current(self, repo):
        """The hooks a sync writes for a private repo, committed."""
        cmd_fleet._install_hook_pair(repo, self.oc / "core" / "templates" / "project", private_repo=True)
        git(repo, "add", ".githooks"); git(repo, "commit", "-q", "--no-verify", "-m", "Add the hooks")

    def ship_runner(self, text):
        """OliverCode's history holds TEXT as an earlier runner, and the real runner as its current copy."""
        path = self.oc / "scripts" / "lib" / "smoke_runner.py"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        git(self.oc, "add", "-A"); git(self.oc, "commit", "-q", "--allow-empty", "-m", "Ship an earlier runner")
        shutil.copy(self.CURRENT, path)
        git(self.oc, "add", "-A"); git(self.oc, "commit", "-q", "--allow-empty", "-m", "Ship the runner")

    def commit_runner(self, text):
        copy = self.mine / "scripts" / "smoke_runner.py"
        copy.parent.mkdir(exist_ok=True)
        copy.write_text(text)
        git(self.mine, "add", "scripts/smoke_runner.py"); git(self.mine, "commit", "-q", "--no-verify", "-m", "Add the runner")

    def files(self, repo):
        return {str(p.relative_to(repo)): p.read_bytes() for p in repo.rglob("*") if p.is_file() and ".git" not in p.relative_to(repo).parts}

    def text(self, problems):
        return " | ".join(p.text for p in problems)

    def test_hooks_out_of_date_are_updated_and_committed_alone_citing_the_repair_story(self):
        before = self.head(self.mine)
        problems = repo_repair.check(self.cfg, True)
        self.file.assert_called_once()
        self.assertEqual({".githooks/commit-msg", ".githooks/pre-commit", ".githooks/pre-push"},
                         set(git(self.mine, "show", "--name-only", "--format=", "HEAD").stdout.split()))
        self.assertEqual(before, git(self.mine, "rev-parse", "HEAD~1").stdout.strip())
        self.assertIn("(#42)", git(self.mine, "log", "-1", "--format=%s").stdout)
        self.assertIn("updated the hook files", self.text(problems))
        self.assertEqual("", git(self.mine, "status", "--porcelain").stdout)
        self.assertEqual(before, git(self.mine, "rev-parse", "origin/main").stdout.strip())
        self.assertEqual(".githooks", git(self.mine, "config", "--get", "core.hooksPath").stdout.strip())
        self.assertEqual((self.oc / "core" / "templates" / "project" / "pre-commit-private").read_bytes(),
                         (self.mine / ".githooks" / "pre-commit").read_bytes())

    def test_a_check_that_would_go_names_the_repo_and_each_check_and_changes_nothing(self):
        self.install_current(self.mine)
        hook = self.mine / ".githooks" / "pre-commit"
        hook.write_text(hook.read_text() + 'GATE_NAME="Size ratchet"\n')
        git(self.mine, "commit", "-q", "--no-verify", "-am", "Add a check")
        before, head = self.files(self.mine), self.head(self.mine)
        problems = repo_repair.check(self.cfg, True)
        text = self.text(problems)
        self.assertIn(f'mine: the check "Size ratchet" would go, because the new hook does not hold it. To accept the loss, delete {hook}', text)
        self.assertIn("nothing was written or committed", text)
        self.assertEqual(before, self.files(self.mine))
        self.assertEqual(head, self.head(self.mine))
        self.file.assert_not_called()

    def test_a_repo_whose_visibility_cannot_be_read_is_left_as_it_is(self):
        before = self.head(self.mine)
        with mock.patch.object(cmd_fleet, "repo_visibility", return_value=("public", "gh could not read the repo's visibility")):
            problems = repo_repair.check(self.cfg, True)
        self.assertIn("its visibility cannot be read (gh could not read the repo's visibility), so its hooks and test runner are not updated",
                      self.text(problems))
        self.assertEqual(before, self.head(self.mine))
        self.assertFalse((self.mine / ".githooks").exists())
        self.file.assert_not_called()

    def test_uncommitted_hook_work_skips_the_repo_before_any_write(self):
        (self.mine / ".githooks").mkdir()
        (self.mine / ".githooks" / "pre-push").write_text("#!/bin/sh\nexit 0\n")
        before, head = self.files(self.mine), self.head(self.mine)
        problems = repo_repair.check(self.cfg, True)
        self.assertIn(".githooks/pre-push holds uncommitted work, so its hooks and test runner are not updated", self.text(problems))
        self.assertEqual(before, self.files(self.mine))
        self.assertEqual(head, self.head(self.mine))
        self.file.assert_not_called()

    def test_a_refused_hook_commit_puts_every_file_its_mode_and_the_hooks_path_back(self):
        (self.mine / ".githooks").mkdir()
        (self.mine / ".githooks" / "pre-push").write_text("#!/bin/sh\n# Generated by the repo's hook generator\nexit 0\n")
        (self.mine / ".githooks" / "pre-push").chmod(0o755)
        git(self.mine, "add", ".githooks"); git(self.mine, "commit", "-q", "--no-verify", "-m", "Add an old pre-push")
        before, head = self.files(self.mine), self.head(self.mine)
        real = gitfiles.run

        def refuse(repo, *args, **kwargs):
            if args[:1] == ("commit",):
                return subprocess.CompletedProcess(args, 1, stdout="", stderr="[commit-msg] BLOCKED: refused\n")
            return real(repo, *args, **kwargs)

        with mock.patch.object(gitfiles, "run", refuse):
            problems = repo_repair.check(self.cfg, True)
        self.assertIn("hook files not committed, the repo's own gates refused it ([commit-msg] BLOCKED: refused), so the files are back as they were",
                      self.text(problems))
        self.assertEqual(before, self.files(self.mine))
        self.assertEqual(head, self.head(self.mine))
        self.assertTrue(os.access(self.mine / ".githooks" / "pre-push", os.X_OK))
        self.assertEqual("", git(self.mine, "config", "--get", "core.hooksPath", check=False).stdout)
        self.assertEqual("", git(self.mine, "status", "--porcelain", "--untracked-files=all").stdout)

    def test_a_repo_that_runs_its_own_hooks_folder_is_left_alone(self):
        own = self.mine / ".husky"
        own.mkdir()
        (own / "pre-commit").write_text("#!/bin/sh\nexit 0\n")
        git(self.mine, "config", "core.hooksPath", ".husky")
        before = self.head(self.mine)
        self.assertEqual([], repo_repair.check(self.cfg, True))
        self.assertEqual(before, self.head(self.mine))
        self.assertFalse((self.mine / ".githooks").exists())

    def test_check_only_names_the_hook_update_and_writes_nothing(self):
        before = self.head(self.mine)
        text = self.text(repo_repair.check(self.cfg, False))
        self.assertIn("hook files would be updated and committed (run with --fix)", text)
        self.assertIn("a repair story would be filed in Backlog (run with --fix)", text)
        self.assertEqual(before, self.head(self.mine))
        self.assertFalse((self.mine / ".githooks").exists())
        self.file.assert_not_called()

    def test_an_earlier_shipped_runner_is_updated_and_committed_alone_citing_the_repair_story(self):
        self.install_current(self.mine)
        self.ship_runner("# an earlier runner\n")
        self.commit_runner("# an earlier runner\n")
        before = self.head(self.mine)
        text = self.text(repo_repair.check(self.cfg, True))
        self.file.assert_called_once()
        self.assertIn("updated scripts/smoke_runner.py and committed", text)
        self.assertEqual(["scripts/smoke_runner.py"], git(self.mine, "show", "--name-only", "--format=", "HEAD").stdout.split())
        self.assertEqual(before, git(self.mine, "rev-parse", "HEAD~1").stdout.strip())
        self.assertIn("(#42)", git(self.mine, "log", "-1", "--format=%s").stdout)
        self.assertEqual(self.CURRENT.read_bytes(), (self.mine / "scripts" / "smoke_runner.py").read_bytes())
        self.assertEqual("", git(self.mine, "status", "--porcelain").stdout)

    def test_a_runner_copy_that_matches_no_shipped_version_is_left_and_named(self):
        self.install_current(self.mine)
        self.ship_runner("# an earlier runner\n")
        self.commit_runner("# the owner's own runner\n")
        before = self.head(self.mine)
        problems = repo_repair.check(self.cfg, True)
        self.assertIn("scripts/smoke_runner.py matches no shipped copy, so it is left unchanged", self.text(problems))
        self.assertEqual(before, self.head(self.mine))
        self.assertEqual("# the owner's own runner\n", (self.mine / "scripts" / "smoke_runner.py").read_text())
        self.file.assert_not_called()
        with self.subTest("history cannot be read"):
            shutil.rmtree(self.oc / ".git")
            self.assertIn("matches no shipped copy", self.text(repo_repair.check(self.cfg, True)))
            self.assertEqual(before, self.head(self.mine))


class TestHeldPull(RepoRepairCase):
    """The daily fast-forward stays where it is when the incoming hook files would drop a check or cannot be compared (#1724)."""

    BUILT = "#!/bin/sh\n# Generated by the repo's hook generator\n"

    def setUp(self):
        super().setUp()
        patch = mock.patch.object(health_checks, "_file_gaps", return_value=[health_checks.Gap("ignore", "lines missing", "fix", ("x.log",))])
        patch.start()
        self.addCleanup(patch.stop)

    def hook(self, name, *checks, text=None, mode=0o755):
        """Write a hook in the work clone: one the shared source built that names CHECKS, or TEXT."""
        path = self.work / ".githooks" / name
        path.parent.mkdir(exist_ok=True)
        path.write_text(text or self.BUILT + "".join(f'GATE_NAME="{c}"\n' for c in checks))
        path.chmod(mode)

    def publish(self):
        git(self.work, "add", "-A"); git(self.work, "commit", "-q", "-m", "hooks"); git(self.work, "push", "-q", "origin", "main")

    def adopt(self, **hooks):
        """Publish HOOKS, a file name to its checks, and bring the adopted checkout level."""
        for name, checks in hooks.items():
            self.hook(name.replace("_", "-"), *checks)
        self.publish()
        git(self.mine, "pull", "-q", "--ff-only")

    def assert_held(self, *wanted):
        before = self.head(self.mine)
        with mock.patch.object(cmd_fleet, "repair_hooks") as commit_hooks:
            problems = repo_repair.check(self.cfg, True)
        text = " | ".join(p.text for p in problems)
        for part in (*wanted, f"To accept it, run `git -C {self.mine} pull --ff-only`"):
            self.assertIn(part, text)
        self.assertNotIn("delete", text)
        self.assertEqual(before, self.head(self.mine))
        self.assertEqual("", git(self.mine, "status", "--porcelain").stdout)
        commit_hooks.assert_not_called()
        self.assertEqual({repo_repair.STEP}, {p.step for p in problems})  # a report-only step, so no owner line
        return text

    def test_an_incoming_change_that_drops_checks_names_each_one(self):
        self.adopt(pre_commit=("Secrets", "Size ratchet", "Style"))
        self.hook("pre-commit", "Secrets")
        self.publish()
        self.assert_held('the check "Size ratchet" would go', 'the check "Style" would go')
        git(self.mine, "pull", "-q", "--ff-only")  # the named command accepts the change
        self.assertEqual(self.head(self.work), self.head(self.mine))

    def test_a_removed_hook_file_holds_the_pull(self):
        self.adopt(pre_commit=("Secrets",), pre_push=())
        (self.work / ".githooks" / "pre-push").unlink()
        self.publish()
        self.assert_held(".githooks/pre-push would be removed")

    def test_a_hook_that_stops_being_executable_holds_the_pull(self):
        self.adopt(pre_commit=("Secrets",))
        (self.work / ".githooks" / "pre-commit").chmod(0o644)
        self.publish()
        self.assert_held(".githooks/pre-commit would stop being executable")

    def test_a_hook_made_a_link_holds_the_pull(self):
        self.adopt(pre_commit=("Secrets",))
        (self.work / ".githooks" / "pre-commit").unlink()
        (self.work / ".githooks" / "pre-commit").symlink_to("../a.sh")
        self.publish()
        self.assert_held(".githooks/pre-commit would become a link")

    def test_a_changed_hook_whose_checks_cannot_be_listed_holds_the_pull(self):
        self.hook("pre-commit", text="#!/bin/sh\nrun-my-checks\n")
        self.publish()
        git(self.mine, "pull", "-q", "--ff-only")
        self.hook("pre-commit", text="#!/bin/sh\nexit 0\n")
        self.publish()
        self.assert_held("its checks cannot be listed")

    def test_a_changed_local_hook_with_no_incoming_pre_commit_cannot_be_compared(self):
        self.hook("pre-commit.local", text="#!/bin/sh\nrun-my-checks\n")
        self.publish()
        git(self.mine, "pull", "-q", "--ff-only")
        self.hook("pre-commit.local", text="#!/bin/sh\nexit 0\n")
        self.publish()
        self.assert_held(".githooks/pre-commit.local cannot be compared")

    def test_a_removed_private_hook_is_compared_with_the_incoming_pre_commit(self):
        self.adopt(pre_commit=("Secrets",), pre_commit_private=("Secrets", "Owner names"))
        (self.work / ".githooks" / "pre-commit-private").unlink()
        self.publish()
        self.assert_held('the check "Owner names" would go')
        self.hook("pre-commit", "Secrets", "Owner names")
        self.publish()
        repo_repair.check(self.cfg, True)
        self.assertEqual(self.head(self.work), git(self.mine, "rev-parse", "origin/main").stdout.strip())
        self.assertFalse((self.mine / ".githooks" / "pre-commit-private").exists())

    def test_a_removed_private_hook_with_no_runnable_incoming_pre_commit_holds_the_pull(self):
        self.adopt(pre_commit_private=("Secrets",))
        (self.work / ".githooks" / "pre-commit-private").unlink()
        self.publish()
        self.assert_held(".githooks/pre-commit-private cannot be compared")

    def test_a_comparison_git_cannot_make_holds_the_pull(self):
        self.adopt(pre_commit=("Secrets",))
        self.push_one_more()
        real = gitfiles.run

        def refuse(repo, *args, **kwargs):
            if args[:1] == ("diff-tree",):
                return subprocess.CompletedProcess(args, 124, stdout="", stderr="did not finish")
            return real(repo, *args, **kwargs)

        with mock.patch.object(gitfiles, "run", refuse):
            self.assert_held("the incoming hook files cannot be compared")

    def test_a_check_only_run_names_the_check_that_would_go(self):
        self.adopt(pre_commit=("Secrets", "Style"))
        self.hook("pre-commit", "Secrets")
        self.publish()
        before = self.head(self.mine)
        text = " | ".join(p.text for p in repo_repair.check(self.cfg, False))
        self.assertIn('the check "Style" would go', text)
        self.assertNotIn("behind origin/main and clean", text)
        self.assertEqual(before, self.head(self.mine))

    def test_incoming_hooks_that_keep_every_check_move_the_checkout_forward(self):
        self.adopt(pre_commit=("Secrets",), pre_push=())
        self.hook("pre-commit", "Secrets", "Style")
        self.hook("commit-msg", "Story number")
        self.publish()
        problems = repo_repair.check(self.cfg, True)
        self.assertEqual(self.head(self.work), git(self.mine, "rev-parse", "origin/main").stdout.strip())
        self.assertTrue(any("fast-forwarded 1 commit(s)" in p.text and p.fixed for p in problems))
        self.assertEqual('GATE_NAME="Style"', (self.mine / ".githooks" / "pre-commit").read_text().splitlines()[-1])


class TestFailureGaps(unittest.TestCase):
    """A failing check is reported and never becomes a candidate, a story or an issue (#978, #1275)."""

    def setUp(self):
        self.home = temp_dir(self)
        patch = mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(self.home), "OLIVERCODE_FAILURE_LOG": str(self.home / "failures.log")})
        patch.start()
        self.addCleanup(patch.stop)

    def test_the_nightly_run_reports_each_failing_check_and_check_only_reports_none(self):
        gaps = [("acme/widget", "Rebase widget", "Fix: x"), ("acme/gadget", "Gate for task nightly", "Fix: y")]
        with mock.patch.object(maintain, "failure_gaps", return_value=gaps):
            found = maintain.check_failure_gaps(True)
            self.assertEqual([], maintain.check_failure_gaps(False))
        self.assertEqual(2, len(found))
        self.assertIn("acme/widget: Rebase widget", found[0].text)
        self.assertFalse(any(p.fixable for p in found))

    def test_a_stale_worktree_names_its_own_repo(self):
        repo = scratch_repo(temp_dir(self) / "widget")
        git(repo, "remote", "add", "origin", "git@github.com:acme/widget.git")
        wt = mock.Mock(path=repo)
        with mock.patch.object(maintain.placement, "worktrees", return_value=[wt]), \
                mock.patch("lib.health_checks.stale_hook", return_value="hooks.py changed on origin/main"):
            gaps = maintain.failure_gaps()
        self.assertEqual(["acme/widget"], [g[0] for g in gaps if g[1].startswith("Rebase")])

    def test_a_trailing_slash_on_the_origin_still_names_the_repo(self):
        repo = scratch_repo(temp_dir(self) / "widget")
        git(repo, "remote", "add", "origin", "https://github.com/acme/widget/")
        wt = mock.Mock(path=repo)
        with mock.patch.object(maintain.placement, "worktrees", return_value=[wt]), \
                mock.patch("lib.health_checks.stale_hook", return_value="hooks.py changed on origin/main"):
            gaps = maintain.failure_gaps()
        self.assertEqual(["acme/widget"], [g[0] for g in gaps])

    def test_a_checkout_with_no_github_origin_names_no_repo_and_maintain_uses_the_60_second_timeout(self):
        repo = scratch_repo(temp_dir(self) / "widget")
        git(repo, "remote", "add", "origin", "https://example.com/acme/widget.git")
        wt = mock.Mock(path=repo)
        with mock.patch.object(maintain.placement, "worktrees", return_value=[wt]), \
                mock.patch("lib.health_checks.stale_hook", return_value="hooks.py changed on origin/main"), \
                mock.patch.object(maintain.repo_state, "origin", wraps=maintain.repo_state.origin) as origin:
            gaps = maintain.failure_gaps()
        self.assertEqual([], gaps)
        origin.assert_called_once_with(repo, timeout=60)

    def test_the_same_gate_failure_three_times_is_reported_and_no_candidate_is_written(self):
        """#1275: three identical failures, then the nightly run: the repeat is reported and nothing is filed or listed."""
        from lib import failure_log
        for _ in range(3):
            failure_log.record("gate 4", "land interrupted", "r")
        with mock.patch("subprocess.run") as gh, mock.patch.object(maintain, "failure_gaps", return_value=[]):
            problems = maintain.check_failure_gaps(True)
        self.assertTrue(any("gate 4: land interrupted blocked 3 times, latest" in p.text for p in problems))
        gh.assert_not_called()
        self.assertEqual([False], [p.fixable for p in problems])  # reported once, with nothing for --fix to act on
        self.assertEqual(3, len(failure_log.entries()))  # the run adds no finding to the log it reads
        self.assertEqual([], sorted(p.name for p in self.home.iterdir() if "candidate" in p.name or "outbox" in p.name))

    def test_a_repeat_gate_block_is_reported_with_its_count_and_time_and_queues_no_owner_step(self):
        """#1569: a gate blocked 3 or more times stays in the maintenance report, and the owner queue holds only owner steps."""
        from lib import cmd_owner
        problem = maintain.Problem("blocker", "gate 4: land interrupted blocked 3 times, latest 2026-11-28T06:00:00Z", fixable=False)
        for _ in range(2):
            code, _ = quiet(maintain.report, [problem], True)
        self.assertEqual(1, code)
        self.assertEqual([], [i for i in cmd_owner.items() if i["status"] == "open"])
        log = (self.home / "maintenance.log").read_text()
        self.assertIn("[REPORTED] blocker: gate 4: land interrupted blocked 3 times, latest 2026-11-28T06:00:00Z", log)
        self.assertNotIn("NEEDS A DECISION", log)

    def test_a_maintain_problem_that_needs_a_decision_still_queues_an_owner_step(self):
        from lib import cmd_owner
        quiet(maintain.report, [maintain.Problem("placement", "repo out of place: /x. move it", fixable=False)], True)
        self.assertEqual(["maintain placement: repo out of place: /x. move it"],
                         [i["step"] for i in cmd_owner.open_items()])


class TestStateFolder(Base):
    LIMITS = {"stateEntries": 80, "stateBytes": 52428800, "stateLogBytes": 100}

    def lock_held_by_a_live_process(self, name):
        """Hold a lock with flock on an open handle, as a live process does, and return the handle to close."""
        path = self.home / name
        path.touch()
        handle = path.open("rb")
        fcntl.flock(handle, fcntl.LOCK_EX)
        self.addCleanup(handle.close)
        return path

    def test_a_lock_no_process_holds_is_removed_and_a_held_one_stays(self):
        stale = self.home / "board-my-shop-1.lock"
        stale.touch()
        held = self.lock_held_by_a_live_process("board-my-shop-2.lock")
        found = maintain.check_state(False, self.home, self.LIMITS)
        self.assertEqual(["state"], [p.step for p in found])
        self.assertIn("1 lock file(s)", found[0].text)
        self.assertTrue(stale.exists())
        found = maintain.check_state(True, self.home, self.LIMITS)
        self.assertTrue(found[0].fixed)
        self.assertFalse(stale.exists())
        self.assertTrue(held.exists())

    def test_a_log_deleted_after_the_listing_does_not_stop_the_run(self):
        (self.home / "gone.log").write_text("x" * 500)
        real = Path.stat

        def stat(path, *args, **kwargs):
            if path.name == "gone.log":
                raise FileNotFoundError(path)
            return real(path, *args, **kwargs)

        with mock.patch.object(Path, "is_file", lambda path: True), mock.patch.object(Path, "stat", stat):  # the file is listed, then gone
            self.assertIsInstance(maintain.check_state(False, self.home, self.LIMITS), list)

    def test_the_slot_folder_the_test_runner_holds_is_left_in_place(self):
        """#1639: removing it would free the slots running validations hold."""
        with mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(self.home), "OLIVERCODE_VALIDATE_JOBS": "2"}), smoke_runner.share():
            self.assertEqual([], maintain.check_state(True, self.home, self.LIMITS))
            self.assertEqual(2, smoke_runner.held(self.home / "validate-slots"))

    def test_output_of_a_removed_job_is_removed_and_a_live_output_stays(self):
        dead = [self.home / "idle-sessions.out", self.home / "burndown.json", self.home / "work-map-state.json", self.home / "city.html", self.home / "city-github.json"]
        for path in dead:
            path.write_text("x")
        live = self.home / "maintain.out"
        live.write_text("x")
        self.assertFalse(maintain.check_state(False, self.home, self.LIMITS)[0].fixed)
        self.assertTrue(all(p.exists() for p in dead))
        found = maintain.check_state(True, self.home, self.LIMITS)
        self.assertIn("5 output file(s) of removed jobs", found[0].text)
        self.assertTrue(found[0].fixed)
        self.assertFalse(any(p.exists() for p in dead))
        self.assertTrue(live.exists())

    def test_old_markers_and_dead_files_are_named_by_a_check_and_removed_and_counted_by_fix(self):  # #1726
        old = [self.home / name for name in ("hook-fires", "long-thread-s1", "owner-shown-400", "validate-runs.jsonl", "validate-timings.json")]
        old[0].mkdir()
        (old[0] / "fire").write_text("x")
        for path in old[1:]:
            path.write_text("x")
        (self.home / "marks").mkdir()
        kept = [self.home / "validate-timings-shop-1a2b3c4d.json", self.home / "marks" / "long-thread-s2", self.home / "marks" / "owner-shown-401"]
        for path in kept:
            path.write_text("x")
        found = maintain.check_state(False, self.home, self.LIMITS)
        self.assertEqual([f"5 file(s) no code reads: {', '.join(p.name for p in old)}"], [p.text for p in found])
        self.assertFalse(found[0].fixed)
        self.assertTrue(all(p.exists() for p in old))
        found = maintain.check_state(True, self.home, self.LIMITS)
        self.assertTrue(found[0].fixed)
        self.assertTrue(found[0].removed.startswith("5 file(s) no code reads: "), found[0].removed)
        self.assertFalse(any(p.exists() for p in old))
        self.assertTrue(all(p.exists() for p in kept))
        aged = self.home / "marks" / "spend-shown-2020-01-01"
        aged.write_text("x")
        os.utime(aged, (1, 1))
        maintain.check_state(True, self.home, self.LIMITS)  # a marker past MARK_DAYS goes and a fresh one stays
        self.assertFalse(aged.exists())
        self.assertTrue(all(p.exists() for p in kept))

    def test_a_log_over_its_limit_is_cut_to_its_newest_whole_lines(self):
        log = self.home / "maintenance.log"
        lines = [f"line {n:03d}\n" for n in range(40)]  # 9 bytes each, so 11 whole lines fit in 100 bytes
        log.write_text("".join(lines))
        os.utime(log, (1, 1))  # quiet for a long time, so a run may cut it
        found = maintain.check_state(False, self.home, self.LIMITS)
        self.assertIn("1 log(s) over 100 bytes", found[0].text)
        found = maintain.check_state(True, self.home, self.LIMITS)
        self.assertTrue(found[0].fixed)
        self.assertEqual(lines[-11:], log.read_text().splitlines(keepends=True))

    def test_a_failure_log_cut_keeps_the_lines_it_removes_under_a_new_name_each_time(self):
        log = self.home / "failures.log"
        lines = [f"line {n:03d}\n" for n in range(40)]
        log.write_text("".join(lines))
        os.utime(log, (1, 1))
        found = maintain.check_state(True, self.home, self.LIMITS)
        self.assertTrue(found[0].fixed)
        self.assertEqual(lines[-11:], log.read_text().splitlines(keepends=True))
        saved = list((self.home / "backups").iterdir())
        self.assertEqual(["".join(lines[:-11])], [p.read_text() for p in saved])
        log.write_text("".join(lines))
        os.utime(log, (1, 1))
        maintain.check_state(True, self.home, self.LIMITS)
        self.assertEqual(2, len(list((self.home / "backups").iterdir())))
        self.assertIn(saved[0], (self.home / "backups").iterdir())

    def test_a_failure_log_that_cannot_keep_its_cut_lines_is_left_whole_and_stays_unfixed(self):
        log = self.home / "failures.log"
        text = "".join(f"line {n:03d}\n" for n in range(40))
        log.write_text(text)
        os.utime(log, (1, 1))
        (self.home / "backups").write_text("not a folder")
        found = maintain.check_state(True, self.home, self.LIMITS)
        self.assertEqual(1, len(found))
        self.assertFalse(found[0].fixed)
        self.assertEqual(text, log.read_text())

    def test_a_finding_that_trims_a_long_failure_log_keeps_the_cut_lines_in_backups(self):
        log = self.home / "failures.log"
        lines = [f"2026-11-01T00:00:0{n}Z\trepo\tgate\twhy {n}\n" for n in range(7)]
        log.write_text("".join(lines))
        failure_log.trim(log, keep=3)
        self.assertEqual(lines[-3:], log.read_text().splitlines(keepends=True))
        self.assertEqual(["".join(lines[:-3])], [p.read_text() for p in (self.home / "backups").iterdir()])

    def test_a_trim_whose_cut_lines_cannot_be_kept_leaves_the_log_whole(self):
        log = self.home / "failures.log"
        lines = [f"2026-11-01T00:00:0{n}Z\trepo\tgate\twhy {n}\n" for n in range(7)]
        log.write_text("".join(lines))
        (self.home / "backups").write_text("not a folder")
        failure_log.trim(log, keep=3)
        self.assertEqual("".join(lines), log.read_text())

    def test_a_log_written_within_the_last_hour_is_left_and_a_clean_home_reports_nothing(self):
        log = self.home / "maintenance.log"
        log.write_text("short\n")
        self.assertEqual([], maintain.check_state(True, self.home, self.LIMITS))
        log.write_text("".join(f"line {n:03d}\n" for n in range(40)))
        self.assertEqual([], maintain.check_state(True, self.home, self.LIMITS))
        self.assertEqual(360, log.stat().st_size)

    def test_health_fails_over_the_entry_limit_and_passes_under_it(self):
        for n in range(3):
            (self.home / f"entry-{n}").write_text("x")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            over = health_checks._check_state_folder(self.home, {**self.LIMITS, "stateEntries": 2})
            under = health_checks._check_state_folder(self.home, self.LIMITS)
        self.assertEqual((0, 1, 0), over)
        self.assertEqual((1, 0, 0), under)
        self.assertIn("[FAIL]", out.getvalue())
        self.assertIn("maintain --fix", out.getvalue())

    def test_the_health_command_runs_the_state_folder_check(self):
        from lib import cmd_health
        with mock.patch.object(cmd_health, "_check_state_folder", return_value=(0, 1, 0)) as check:
            with mock.patch.object(cmd_health, "_claude_dir", lambda: self.home / ".claude"):
                out = quiet(cmd_health.command_health)[1]
        check.assert_called_once_with()
        self.assertEqual(1, out.count("This install is a "))

    def test_health_reads_its_limits_from_the_limits_file(self):
        limits = health_checks.state_limits(REPO_ROOT)
        self.assertEqual({"stateEntries", "stateBytes", "stateLogBytes"}, set(limits))
        self.assertTrue(all(isinstance(v, int) for v in limits.values()))


if __name__ == "__main__":
    unittest.main()


class TestRunFolders(Base):
    """A run folder whose runner is gone is removed and counted, a live runner's folder stays, and the temp folder's other files are never removed (#1617)."""

    def setUp(self):
        super().setUp()
        self.tmp = temp_dir(self)

    def dead_pid(self) -> int:
        proc = subprocess.Popen([sys.executable, "-c", "pass"])
        proc.wait()
        return proc.pid

    def test_a_crashed_runs_folder_is_left_by_a_check_and_removed_and_counted_by_fix(self):
        dead = self.tmp / f"oc-run-{self.dead_pid()}-abc"
        dead.mkdir()
        (dead / "file").write_text("x")
        found = maintain.check_run_folders(False, str(self.tmp))
        self.assertIn("1 run folder(s) left by a crashed run", found[0].text)
        self.assertFalse(found[0].fixed)
        self.assertTrue(dead.exists())
        found = maintain.check_run_folders(True, str(self.tmp))
        self.assertIn("1 run folder(s) left by a crashed run removed", found[0].text)
        self.assertTrue(found[0].fixed)
        self.assertFalse(dead.exists())
        self.assertEqual([], maintain.check_run_folders(True, str(self.tmp)))

    def test_a_live_runners_folder_stays_whether_it_is_this_process_or_a_child(self):
        mine = self.tmp / f"oc-run-{os.getpid()}-abc"
        mine.mkdir()
        child = subprocess.Popen(["sleep", "60"])
        self.addCleanup(lambda: (child.kill(), child.wait()))
        theirs = self.tmp / f"oc-run-{child.pid}-def"
        theirs.mkdir()
        self.assertEqual([], maintain.check_run_folders(True, str(self.tmp)))
        self.assertTrue(mine.exists())
        self.assertTrue(theirs.exists())

    def test_other_temp_files_and_folders_with_no_pid_are_never_removed(self):
        kept = [self.tmp / "com.apple.thing", self.tmp / "oc-run-nopid", self.tmp / f"oc-run-{self.dead_pid()}-log.txt"]
        kept[0].mkdir()
        kept[1].mkdir()
        kept[2].write_text("x")  # a file, not a run folder, though its pid is gone
        self.assertEqual([], maintain.check_run_folders(True, str(self.tmp)))
        self.assertTrue(all(p.exists() for p in kept))

    def test_a_run_keeps_claude_codes_temp_files_in_its_folder_and_removes_them_with_it(self):
        write = ("import os, pathlib; folder = pathlib.Path(os.environ['CLAUDE_CODE_TMPDIR']); (folder / 'claude-1' / 'scratchpad').mkdir(parents=True); "
                 "(folder / 'claude-1' / 'scratchpad' / 'note').write_text('x'); print(folder, os.environ['TMPDIR'])")
        with mock.patch.object(run_scope, "BASE", str(self.tmp)), mock.patch.dict(os.environ, {"CLAUDE_CODE_TMPDIR": "/elsewhere"}):
            done = run_scope.run([sys.executable, "-c", write], stdout=subprocess.PIPE, text=True)
        folder, tmpdir = done.stdout.split()
        self.assertEqual((0, tmpdir, str(self.tmp)), (done.returncode, folder, os.path.dirname(folder)))
        self.assertEqual([], list(self.tmp.iterdir()))

    def test_the_user_temp_folder_is_the_systems_and_never_a_runs_own(self):
        with mock.patch.dict(os.environ, {"TMPDIR": str(self.tmp)}), mock.patch.object(run_scope.sys, "platform", "darwin"):
            with mock.patch.object(run_scope.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "/var/folders/x/T/\n", "")) as asked:
                self.assertEqual("/var/folders/x/T", run_scope.user_temp())
            self.assertEqual(["/usr/bin/getconf", "DARWIN_USER_TEMP_DIR"], asked.call_args.args[0])
        with mock.patch.dict(os.environ, {"TMPDIR": str(self.tmp)}), mock.patch.object(run_scope.sys, "platform", "linux"):
            self.assertEqual(run_scope.BASE, run_scope.user_temp())

    def test_health_reads_both_folders_and_gives_each_its_own_line(self):
        user = temp_dir(self)
        for n in range(3):
            (user / f"shop-{n}").write_text("x")
        out = io.StringIO()
        with contextlib.redirect_stdout(out), mock.patch.object(run_scope, "TEMP_ENTRIES", 2), mock.patch.object(run_scope, "BASE", str(self.tmp)), \
                mock.patch.object(run_scope, "user_temp", return_value=str(user)):
            self.assertEqual((1, 0, 1), health_checks._check_temp_folder())
        [ok, warned] = [l for l in out.getvalue().splitlines() if " entries " in l]
        self.assertIn(f"[OK] temp folder {self.tmp} holds 0 entries", ok)
        self.assertIn(f"[WARN] temp folder {user} holds 3 entries and 0.0 GB; most common prefixes: shop (3)", warned)

    def test_the_daily_report_lists_a_temp_warning_with_no_owner_line_and_no_failure(self):
        from lib import cmd_owner
        (self.tmp / "one").write_text("x")

        def health():
            print("  [WARN] gh is signed out")
            health_checks._check_temp_folder(str(self.tmp))
            return 0

        with mock.patch.object(run_scope, "TEMP_ENTRIES", 0), mock.patch("lib.cmd_health.command_health", health):
            problems = maintain.check_health()
        code, out = quiet(maintain.report, problems, True)
        self.assertEqual((["temp"], 0, ""), ([p.step for p in problems], code, out))
        self.assertIn(f"[REPORTED] temp: temp folder {self.tmp} holds 1 entries", (self.home / "maintenance.log").read_text())
        self.assertEqual(([], []), (cmd_owner.open_items(), failure_log.entries()))

    def test_a_run_folder_is_named_for_its_runner_and_a_run_removes_its_own(self):
        with mock.patch.object(run_scope, "BASE", str(self.tmp)):
            run = run_scope._Run()
            self.assertTrue(os.path.basename(run.folder).startswith(f"oc-run-{os.getpid()}-"))
            run.close()
        self.assertFalse(os.path.exists(run.folder))

    def test_health_warns_over_the_entry_limit_in_one_line_and_passes_under_it(self):
        for n in range(3):
            (self.tmp / f"oc-run-{n}-x").write_text("x")
        (self.tmp / "com.apple.thing").write_text("x")
        out = io.StringIO()
        with contextlib.redirect_stdout(out), mock.patch.object(run_scope, "TEMP_ENTRIES", 2):
            over = health_checks._check_temp_folder(str(self.tmp))
        with contextlib.redirect_stdout(out):
            under = health_checks._check_temp_folder(str(self.tmp))
        self.assertEqual((0, 0, 1), over)
        self.assertEqual((1, 0, 0), under)
        lines = [l for l in out.getvalue().splitlines() if " entries " in l]
        self.assertEqual(2, len(lines))
        self.assertIn("[WARN]", lines[0])
        self.assertIn("4 entries", lines[0])
        self.assertIn("oc (3), com (1)", lines[0])
        self.assertIn("[OK]", lines[1])

    def test_health_warns_over_the_byte_limit(self):
        (self.tmp / "big").write_bytes(b"x" * 10)
        with contextlib.redirect_stdout(io.StringIO()), mock.patch.object(run_scope, "TEMP_BYTES", 5):
            self.assertEqual((0, 0, 1), health_checks._check_temp_folder(str(self.tmp)))


class TestTempSweep(Base):
    """The daily run removes this user's old test leftovers and old run folders with no process number, and nothing else (#1638). Each test sweeps
    only folders it built. A faked clock makes what it just made 4 days old, and a fake holder check stands in for lsof unless the test starts a holder."""

    def setUp(self):
        super().setUp()
        self.tmp = temp_dir(self, resolve=True)
        self.later = time.time() + 4 * 86400
        self.clock = mock.patch.object(maintain, "time", mock.Mock(time=lambda: self.later))
        self.clock.start()
        self.addCleanup(self.clock.stop)
        patch = mock.patch.object(run_scope, "held", return_value=set())
        self.held = patch.start()
        self.addCleanup(patch.stop)

    def folder(self, name, parent=None):
        path = (parent or self.tmp) / name
        path.mkdir()
        (path / "file").write_text("x")
        return path

    def young(self, path):
        os.utime(path, (self.later - 86400,) * 2, follow_symlinks=False)

    def names(self, folder=None):
        return sorted(p.name for p in (folder or self.tmp).iterdir())

    def test_an_old_leftover_folder_or_file_is_removed_and_counted(self):
        self.folder("olivercode-test-home-ab_9cd0e")
        (self.tmp / "olivercode-gates-12345678").write_text("x")
        [problem] = maintain.sweep_test_leftovers(True, [str(self.tmp)])
        self.assertEqual([], self.names())
        self.assertEqual((True, "2 old test leftover(s) removed: olivercode-gates-12345678, olivercode-test-home-ab_9cd0e"), (problem.fixed, problem.text))
        self.assertEqual("2 old test leftover(s): olivercode-gates-12345678, olivercode-test-home-ab_9cd0e", problem.removed)
        self.assertEqual([], maintain.sweep_test_leftovers(True, [str(self.tmp)]))

    def test_an_old_run_folder_with_no_process_number_is_removed_and_counted(self):
        self.folder("oc-run-ab_9cd0e")
        [problem] = maintain.sweep_bare_run_folders(True, [str(self.tmp)])
        self.assertEqual([], self.names())
        self.assertEqual((True, "1 old run folder(s) with no process number removed: oc-run-ab_9cd0e"), (problem.fixed, problem.text))

    def test_young_entries_stay_and_so_does_a_folder_with_one_young_part(self):
        self.young(self.folder("olivercode-test-aaaaaaaa"))
        deep = self.folder("inner", self.folder("olivercode-test-bbbbbbbb"))
        self.young(deep / "file")
        self.young(self.folder("oc-run-cccccccc") / "file")
        self.assertEqual([], maintain.sweep_test_leftovers(True, [str(self.tmp)]))
        self.assertEqual([], maintain.sweep_bare_run_folders(True, [str(self.tmp)]))
        self.assertEqual(["oc-run-cccccccc", "olivercode-test-aaaaaaaa", "olivercode-test-bbbbbbbb"], self.names())

    def test_an_entry_just_made_with_an_old_modification_time_stays(self):
        self.clock.stop()
        path = self.folder("olivercode-test-aaaaaaaa")
        for part in (path / "file", path):
            os.utime(part, (1, 1))
        self.assertEqual([], maintain.sweep_test_leftovers(True, [str(self.tmp)]))
        self.assertTrue(path.exists())
        self.clock.start()

    def test_any_other_name_stays(self):
        names = ["olivercode-abcdefgh", "olivercode-test-abcdefg", "olivercode-test-abcdefghi", "olivercode-test-ABCDEFGH", "olivercode-test-abcdefgh.log",
                 "my-olivercode-test-abcdefgh", "oc-run-abcdefg", "oc-run-abcdefghi", "oc-run-123-abcdefgh", "oc-wip-abcdefgh", "tmpabcdefgh"]
        for name in names:
            self.folder(name)
        (self.tmp / "oc-run-filefile").write_text("x")  # a file, not a run folder
        self.assertEqual([], maintain.sweep_test_leftovers(True, [str(self.tmp)]))
        self.assertEqual([], maintain.sweep_bare_run_folders(True, [str(self.tmp)]))
        self.assertEqual(sorted([*names, "oc-run-filefile"]), self.names())

    def test_another_users_entry_stays(self):
        self.folder("olivercode-test-aaaaaaaa")
        with mock.patch.object(maintain.os, "getuid", return_value=os.getuid() + 1):
            self.assertEqual([], maintain.sweep_test_leftovers(True, [str(self.tmp)]))
        self.assertEqual(["olivercode-test-aaaaaaaa"], self.names())

    def test_a_link_stays_and_no_link_is_followed(self):
        outside = temp_dir(self, resolve=True)
        kept = self.folder("olivercode-test-outside1", outside)
        (self.tmp / "olivercode-test-linklink").symlink_to(kept)
        (self.tmp / "oc-run-linklink").symlink_to(kept)
        (self.folder("olivercode-test-aaaaaaaa") / "way-out").symlink_to(outside)
        maintain.sweep_test_leftovers(True, [str(self.tmp)])
        self.assertEqual([], maintain.sweep_bare_run_folders(True, [str(self.tmp)]))
        self.assertEqual(["oc-run-linklink", "olivercode-test-linklink"], self.names())
        self.assertEqual(["file"], self.names(kept))

    def test_a_held_entry_stays(self):
        busy, free = self.folder("olivercode-test-busybusy"), self.folder("olivercode-test-freefree")
        self.held.side_effect = lambda paths: {p for p in paths if p == busy}
        [problem] = maintain.sweep_test_leftovers(True, [str(self.tmp)])
        self.assertEqual("1 old test leftover(s) removed: olivercode-test-freefree", problem.text)
        self.assertTrue(busy.exists())
        self.assertFalse(free.exists())

    def test_each_entry_is_judged_again_just_before_its_removal(self):
        first, held_late, changed = (self.folder(f"olivercode-test-{c * 8}") for c in "abc")

        def holders(paths):
            if paths == [held_late]:
                return {held_late}
            if paths == [changed]:
                self.young(changed / "file")
            return set()

        self.held.side_effect = holders
        [problem] = maintain.sweep_test_leftovers(True, [str(self.tmp)])
        self.assertEqual("1 old test leftover(s) removed: olivercode-test-aaaaaaaa", problem.text)
        self.assertEqual([False, True, True], [p.exists() for p in (first, held_late, changed)])

    def test_a_failed_holder_check_removes_nothing_and_the_report_says_why(self):
        self.folder("olivercode-test-aaaaaaaa")
        self.folder("oc-run-bbbbbbbb")
        self.held.side_effect = OSError("lsof exited 1")
        for fix in (True, False):
            problems = [*maintain.sweep_test_leftovers(fix, [str(self.tmp)]), *maintain.sweep_bare_run_folders(fix, [str(self.tmp)])]
            self.assertEqual("1 old test leftover(s) kept, because the check for processes that hold an entry failed: lsof exited 1", problems[0].text)
            self.assertEqual([False, False], [p.fixed for p in problems])
        self.assertEqual(["oc-run-bbbbbbbb", "olivercode-test-aaaaaaaa"], self.names())
        self.assertIn("failed: lsof exited 1", quiet(maintain.report, problems, False)[1])

    def test_a_holder_check_that_fails_part_way_reports_what_went_and_why_the_rest_stayed(self):
        self.folder("olivercode-test-aaaaaaaa")
        self.folder("olivercode-test-bbbbbbbb")
        self.held.side_effect = [set(), set(), OSError("lsof exited 1")]
        problems = maintain.sweep_test_leftovers(True, [str(self.tmp)])
        self.assertEqual([True, False], [p.fixed for p in problems])
        self.assertIn("1 old test leftover(s) kept, because", problems[1].text)
        self.assertEqual(["olivercode-test-bbbbbbbb"], self.names())

    def test_an_entry_that_cannot_be_removed_is_named(self):
        self.folder("olivercode-test-aaaaaaaa")
        with mock.patch.object(run_scope, "remove"):
            [problem] = maintain.sweep_test_leftovers(True, [str(self.tmp)])
        self.assertEqual((False, "1 old test leftover(s) could not be removed: olivercode-test-aaaaaaaa", ""), (problem.fixed, problem.text, problem.removed))

    def test_check_only_names_the_count_and_removes_nothing(self):
        self.folder("olivercode-test-aaaaaaaa")
        self.folder("olivercode-test-bbbbbbbb")
        [problem] = maintain.sweep_test_leftovers(False, [str(self.tmp)])
        self.assertEqual((True, False, "2 old test leftover(s): olivercode-test-aaaaaaaa, olivercode-test-bbbbbbbb"), (problem.fixable, problem.fixed, problem.text))
        self.assertEqual(2, len(self.names()))

    def test_only_the_real_daily_run_sweeps_the_user_temp_folder_and_the_run_folder_base(self):
        user = temp_dir(self, resolve=True)
        self.folder("olivercode-test-useruser", user)
        self.folder("olivercode-test-basebase")
        self.folder("oc-run-basebase")
        self.folder("oc-run-useruser", user)
        with mock.patch.object(run_scope, "BASE", str(self.tmp)), mock.patch.object(run_scope, "user_temp", return_value=str(user)):
            self.assertEqual([], maintain.check_state(True, self.home, {"stateLogBytes": 0}))
            self.assertEqual(2, len(self.names()))
            with mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(self.home)}):
                problems = maintain.check_state(True, limits={"stateLogBytes": 0})
        self.assertEqual(["temp sweep", "temp sweep"], [p.step for p in problems])
        self.assertEqual([], self.names())
        self.assertEqual(["oc-run-useruser"], self.names(user))


class TestHolders(unittest.TestCase):
    """The holder check names an entry a process holds open or works in, with links resolved, and raises when it cannot list processes (#1638)."""

    def test_an_open_file_and_a_working_folder_are_held_through_a_link_and_a_free_entry_is_not(self):
        tmp = temp_dir(self, resolve=True)
        for name in ("opened", "working", "free"):
            (tmp / name).mkdir()
        (tmp / "way").symlink_to(tmp)
        # as `lsof -Fn` prints them: a process line, then each descriptor with its name. One name goes through the link, one only shares a prefix
        listing = f"p7\nfcwd\nn{tmp}/way/working\nf3\nn{tmp}/opened/file\nf4\nn{tmp}/free-too\n"
        asked = [tmp / "way" / "opened", tmp / "working", tmp / "way" / "free"]
        with mock.patch.object(run_scope.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, listing, "")):
            self.assertEqual(set(asked[:2]), run_scope.held(asked))

    def test_a_listing_that_fails_is_empty_or_runs_too_long_raises(self):
        for outcome in (subprocess.CompletedProcess([], 1, "n/tmp/x\n", "denied"), subprocess.CompletedProcess([], 0, "", ""),
                        subprocess.TimeoutExpired("lsof", 60), FileNotFoundError("lsof")):
            with self.subTest(outcome=outcome), mock.patch.object(run_scope.subprocess, "run", side_effect=[outcome]):
                with self.assertRaises(OSError):
                    run_scope.held([Path("/tmp/x")])


class TestHealthStep(Base):
    """maintain runs `olivercode health` without a TypeError and names each stale worktree once (#1499)."""

    def setUp(self):
        super().setUp()
        for name in ("_sysctl_text", "_top_text", "_names_text", "_ps_text"):  # health reads no live process or memory figure
            patch = mock.patch.object(health_checks, name, lambda: "")
            patch.start()
            self.addCleanup(patch.stop)

    def test_maintain_runs_health_and_reports_a_misplaced_checkout_once(self):
        from lib import cmd_health
        finding = mock.Mock(kind="checkout", path="/x/repo", fix="Move it")
        with mock.patch.object(maintain.placement, "findings", return_value=[finding]), \
                mock.patch.object(maintain.placement, "worktrees", return_value=[]), \
                mock.patch.object(cmd_health, "_claude_dir", lambda: self.claude):
            problems, _ = quiet(maintain.run, False, self.cfg)
        self.assertEqual(1, sum("checkout out of place: /x/repo" in p.text for p in problems))

    def test_a_stale_worktree_is_named_once(self):
        repo = scratch_repo(temp_dir(self) / "widget")
        wt = mock.Mock(path=repo)
        with mock.patch.object(maintain.placement, "worktrees", return_value=[wt]), \
                mock.patch("lib.health_checks.stale_hook", return_value="hooks.py changed on origin/main"):
            problems = maintain.check_worktree_hooks(self.cfg)
        self.assertEqual(1, len(problems))
        self.assertTrue(problems[0].text.startswith(str(repo)))
