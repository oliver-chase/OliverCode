"""olivercode maintain repairs what is safe, reports what is not, and writes both to the logs."""

import contextlib
import fcntl
import io
import json
import os
import plistlib
import shutil
import subprocess
import sys
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from _maintain_case import Base
from _support import REPO_ROOT, git, quiet, refusing_git, scratch_repo, ship_earlier_runner, started, temp_dir, tree_bytes
from lib import cmd_fleet, cmd_health, cmd_install, cmd_owner, failure_log, health_checks, health_machine, health_standards, hygiene, intake, local_config, maintain, maintain_state, open_issues, outsiders, placement, repo_repair, repo_state, run_scope, smoke_runner


def committed_repo(path):
    """A scratch repo at PATH whose one commit holds a.txt."""
    repo = scratch_repo(path)
    (repo / "a.txt").write_text("a")
    git(repo, "add", "."); git(repo, "commit", "-q", "-m", "x")
    return repo


class TestEpicsAndJobPython(Base):
    def test_a_finished_epic_closes_with_fix_and_a_check_only_run_closes_nothing(self):  # #2048
        board = {"repoOwner": "o", "repoName": "r"}
        close = mock.Mock()
        with mock.patch.dict(sys.modules, {"complete_story": mock.Mock(close_epics=close)}), \
                mock.patch.object(maintain.local_config, "has_backlog_config", return_value=True), \
                mock.patch.object(maintain.local_config, "backlog_config", return_value=board), \
                mock.patch.object(maintain.intake, "engine_checkout", return_value=False), \
                mock.patch.object(maintain.agent_loop, "origin_of", return_value="o/r"), \
                mock.patch.object(maintain, "_repos", return_value=[]), mock.patch.object(maintain.repo_repair, "adopted", return_value=[]):
            self.assertEqual([], maintain.check_epics(self.cfg, False))
            close.assert_not_called()
            self.assertEqual([], maintain.check_epics(self.cfg, True))
        close.assert_called_once_with(board, maintain.OC_ROOT)

    def test_a_daily_job_on_an_old_python_is_one_jobpython_problem(self):  # #2048
        agents = temp_dir(self)
        (agents / f"{maintain.LABEL}.plist").write_bytes(plistlib.dumps({"ProgramArguments": ["/old/python3"]}))
        with mock.patch.object(maintain, "python_version", return_value=(3, 9)):
            self.assertEqual(["jobpython"], [p.step for p in maintain.check_job_python(agents)])
        with mock.patch.object(maintain, "python_version", return_value=maintain.MIN_PYTHON):
            self.assertEqual([], maintain.check_job_python(agents))


class TestRetiredJobs(Base):
    def test_an_installed_job_of_a_removed_command_is_unloaded_and_deleted(self):
        agents = temp_dir(self)
        count = len(cmd_install.REMOVED_JOBS)
        for label in cmd_install.REMOVED_JOBS:
            (agents / f"{label}.plist").write_text("<plist/>")
        kept = "com.olivercode.gh-replay"
        (agents / f"{kept}.plist").write_text("<plist/>")
        with mock.patch.object(maintain.subprocess, "run") as ran:
            self.assertEqual(["retiredjob"] * count, [p.step for p in maintain.check_retired_jobs(False, agents)])
            self.assertEqual(count + 1, len(list(agents.iterdir())))
            gone = maintain.check_retired_jobs(True, agents)
        self.assertEqual(count, len(gone))
        self.assertTrue(all(p.fixed for p in gone))
        self.assertEqual([f"{kept}.plist"], sorted(p.name for p in agents.iterdir()))
        self.assertEqual(count, ran.call_count)
        self.assertTrue(all(c.args[0][:2] == ["launchctl", "bootout"] for c in ran.call_args_list))
        self.assertEqual([], maintain.check_retired_jobs(True, agents))


class TestMemory(Base):
    """Daily maintenance reports low memory with its suggestions, and the pressure before and after its fixes, with no owner queue line (#1637).
    Fake readers stand in for `sysctl`, `top` and `ps`."""

    def setUp(self):
        super().setUp()
        from lib import process_table
        self.levels = []
        for patch in (mock.patch.object(sys, "platform", "darwin"),
                      mock.patch.object(health_machine, "_sysctl_text", lambda: f"kern.memorystatus_vm_pressure_level: {self.levels.pop(0)}\n"
                                        "vm.swapusage: total = 3072.00M  used = 1024.00M  free = 2048.00M\n"),
                      mock.patch.object(health_machine, "_top_text", lambda: "PID    MEM\n50    2G\n"),
                      mock.patch.object(health_machine, "_names_text", lambda: "50 1024 /opt/bin/editor\n"),
                      mock.patch.object(
                          process_table, "_ps",
                          lambda *args: "50 /opt/bin/editor\n"
                          if args[-1] == "pid=,command="
                          else "50 1 50 S /opt/bin/editor\n"
                      )):
            started(self, patch)

    def test_low_memory_is_reported_with_the_largest_processes_and_queues_nothing(self):
        self.levels = [2]
        problems = maintain.check_memory()
        _, out = quiet(maintain.report, problems, False)
        self.assertIn("[REPORTED] memory: memory is low", out)
        self.assertIn("editor (process 50)", out)
        self.assertEqual([], cmd_owner.open_items())

    def test_one_restart_line_is_open_while_a_restart_is_required_and_closes_when_it_is_clear(self):  # #2157
        maintain.sync_restart("A restart of the computer is required: x holds 5.0 GB, swap 2.8 GB")
        maintain.sync_restart("A restart of the computer is required: x holds 5.1 GB, swap 2.9 GB")
        self.assertEqual(["maintain restart: A restart of the computer is required: x holds 5.0 GB, swap 2.8 GB"], [i["step"] for i in cmd_owner.open_items()])
        maintain.sync_restart("")
        self.assertEqual([], cmd_owner.open_items())

    def test_a_fixing_run_syncs_the_restart_line_from_the_memory_warning_and_a_check_only_run_does_not(self):  # #2157
        need = "A restart of the computer is required: x holds 5.0 GB"
        with mock.patch.multiple(maintain, **Base.stub_checks(keep=("check_memory",))), mock.patch.object(maintain.placement, "config"), \
                mock.patch.object(health_machine, "memory_report", return_value=([need], [])), mock.patch.object(maintain, "sync_restart") as sync:
            self.levels = [1, 1, 1]
            maintain.run(True, health=False)
            sync.assert_called_once_with(need)
            sync.reset_mock()
            maintain.run(False, health=False)
            sync.assert_not_called()

    def test_normal_or_unreadable_pressure_before_and_after_reports_nothing(self):
        for before in (1, None):
            self.levels = [1, 1]
            self.assertEqual([], maintain.check_memory((before, "", 0), []))

    def test_a_fixing_run_reads_the_pressure_before_its_steps_and_a_check_only_run_does_not(self):
        with mock.patch.multiple(maintain, **Base.stub_checks(keep=("check_memory",))), mock.patch.object(maintain.placement, "config"):  # check_memory reads the pressure the steps left
            self.levels = [2, 1, 1]
            texts = [p.text for p in maintain.run(True, health=False)]
            self.assertEqual(1, len(texts))
            self.assertIn("steps: memory pressure warning", texts[0])
            self.levels = [1]
            self.assertEqual([], maintain.run(False, health=False))

    def test_the_daily_run_with_its_health_run_calls_memory_report_once(self):
        others = {n: mock.Mock(return_value=(0, 0, 0)) for n in dir(cmd_health) if n.startswith("_check_") and n != "_check_pressure"}
        with mock.patch.multiple(cmd_health, **others), mock.patch.object(health_machine, "memory_report", return_value=([], [])) as report:
            maintain.check_health()
            maintain.check_memory()
        self.assertEqual(1, report.call_count)

    def test_the_daily_health_run_skips_its_gate_and_test_runs_while_a_run_builds(self):
        for building in (False, True):
            with self.subTest(building=building):
                names = [n for n in dir(cmd_health) if n.startswith("_check_")]
                others = {n: mock.Mock(return_value=(0, 0, 0)) for n in names}
                if building:
                    maintain.run_lock.acquire("o/app", "heads down", time.time())
                with mock.patch.multiple(cmd_health, **others):
                    _, out = quiet(maintain.check_health)
                self.assertEqual(not building, others["_check_install_settings"].called)
                self.assertEqual(building, "run builds in o/app" in out)


class TestPullRequests(Base):
    """The daily job gives each open pull request of a backlog repo one owner line, and closes it once the pull request settles (#1805)."""

    def pull(self, number, author="me", age=8, ref="feature"):
        updated = datetime.now(timezone.utc) - timedelta(days=age)
        url = f"https://github.com/o/r/pull/{number}"
        return {"number": number, "user": {"login": author}, "html_url": url, "head": {"ref": ref},
                "updated_at": updated.strftime("%Y-%m-%dT%H:%M:%SZ")}

    @contextlib.contextmanager
    def backlog_repo(self, rows):
        """A backlog repo whose origin is o/r, whose open pull requests are read as `rows` (None for a failed read)."""
        repo = self.root / "app"
        (repo / ".git").mkdir(parents=True, exist_ok=True)
        (repo / "docs").mkdir(exist_ok=True)
        (repo / "docs" / "backlog-config.json").write_text(json.dumps({"repoOwner": "o", "repoName": "r"}))
        with contextlib.ExitStack() as patches:
            patches.enter_context(mock.patch.object(outsiders, "rest_rows", return_value=rows))
            patches.enter_context(mock.patch.object(maintain, "OC_ROOT", self.root / "oc"))
            patches.enter_context(mock.patch.object(maintain.agent_loop, "origin_of", return_value="o/r"))
            patches.enter_context(mock.patch.object(maintain.repo_repair, "adopted", return_value=[]))
            patches.enter_context(mock.patch.object(maintain.intake, "engine_checkout", return_value=False))
            yield outsiders.rest_rows

    def daily(self, fix=False):
        """A daily run on this machine's config, with every other check returning nothing, then its report."""
        with contextlib.ExitStack() as patches:
            patches.enter_context(mock.patch.multiple(maintain, **Base.stub_checks(keep=("check_pull_requests",))))
            for target, name, value in ((maintain.placement, "config", self.cfg), (maintain.repo_repair, "check", []),
                                        (health_machine, "memory_pressure", None)):
                patches.enter_context(mock.patch.object(target, name, return_value=value))
            problems = quiet(maintain.run, fix, None, False)[0]
            quiet(maintain.report, problems, fix)

    def lines(self):
        return [i["step"] for i in cmd_owner.items() if i["status"] == "open"]

    def test_an_open_pull_request_is_reported_and_queued_once_and_only_read(self):
        with self.backlog_repo([self.pull(12)]) as read:
            self.daily()
            self.daily()
        self.assertEqual(1, len(self.lines()))
        self.assertIn("o/r#12", self.lines()[0])
        [item] = cmd_owner.open_items()
        self.assertEqual(maintain.RECOMMEND["pull requests"], item["recommend"])
        self.assertEqual({"repos/o/r/pulls?state=open&per_page=100"}, {c.args[0] for c in read.call_args_list})

    def test_a_queued_pull_request_closes_once_it_is_merged_or_closed(self):
        with self.backlog_repo([self.pull(12)]):
            self.daily()
        self.assertEqual(1, len(self.lines()))
        with self.backlog_repo([]):
            self.daily(fix=True)
        self.assertEqual([], self.lines())

    def test_a_fresh_pull_request_is_neither_filed_nor_listed(self):
        rows = [self.pull(12, author="dependabot[bot]", age=6), self.pull(13, age=6)]
        with self.backlog_repo(rows), mock.patch.object(maintain.intake, "file_story") as filed, \
                mock.patch.object(maintain.intake, "gh_api") as gh:
            self.daily(fix=True)
        self.assertEqual([], self.lines())
        filed.assert_not_called()
        gh.assert_not_called()

    def test_an_idle_bot_pull_request_gets_one_story_and_a_comment_until_one_is_open(self):
        story = {40: {"title": "Land or close the idle pull request o/r#12", "body": ""}}
        with self.backlog_repo([self.pull(12, author="dependabot[bot]")]), \
                mock.patch.object(maintain.intake, "file_story", return_value=40) as filed, \
                mock.patch.object(maintain.intake, "gh_api") as gh:
            with mock.patch.object(maintain.intake, "open_stories", return_value={}):
                self.daily(fix=True)
            with mock.patch.object(maintain.intake, "open_stories", return_value=story):
                self.daily(fix=True)
        filed.assert_called_once()
        self.assertIn("o/r#12", filed.call_args.args[2])
        gh.assert_called_once_with(["-X", "POST", "repos/o/r/issues/12/comments", "-f",
                                   "body=Filed #40 to land or close this pull request."])
        self.assertEqual([], self.lines())

    def test_a_failed_read_is_one_problem_and_closes_no_pull_request_line(self):
        with self.backlog_repo([self.pull(12)]):
            self.daily()
        with self.backlog_repo(None):
            [problem] = maintain.check_pull_requests(self.cfg, False)
            self.daily(fix=True)
        self.assertTrue(problem.unread)
        self.assertIn("were not checked", problem.text)
        self.assertIn("o/r#12", self.lines()[0])


class TestTemporary(Base):
    """A temporary change is undone once its date passes or its issue closes, and
    `olivercode status` lists each one."""

    def record(self, *changes):
        path = self.home / "local.json"
        saved = [{"change": c, "undo": u, "until": t} for c, u, t in changes]
        path.write_text(json.dumps({"temporary": saved}))
        self.enterContext(mock.patch.dict(os.environ, {"OLIVERCODE_LOCAL_CONFIG": str(path)}))

    def daily(self):
        """A fixing daily run and its report, with only the temporary check and one open
        issue, number 8."""
        with mock.patch.multiple(maintain, **Base.stub_checks(keep=("check_temporary",))), \
                mock.patch.object(maintain.placement, "config", return_value=self.cfg), \
                mock.patch.object(health_machine, "memory_pressure", return_value=None), \
                mock.patch.object(maintain.intake, "open_stories", return_value={8: {}}):
            problems = quiet(maintain.run, True, None, False)[0]
            quiet(maintain.report, problems, True)

    def test_a_met_condition_runs_the_undo_and_drops_the_record_and_an_unmet_one_stays(self):
        done = self.home / "done"
        until = {"pin": "o/r#7", "pause": "2000-01-01", "hook": "o/r#8", "later": "2999-01-01"}
        self.record(*((c, f"echo {c} >> {done}", t) for c, t in until.items()))
        self.daily()
        self.assertEqual("pin\npause\n", done.read_text())
        self.assertEqual(["hook", "later"], [r["change"] for r in local_config.temporary()])
        self.assertIn("restored pin", (self.home / "maintenance.log").read_text())

    def test_a_failed_undo_keeps_the_record_and_asks_the_owner_once(self):
        self.record(("pin", "echo broke >&2; exit 3", "2000-01-01"))
        self.daily()
        self.daily()
        self.assertEqual(["pin"], [r["change"] for r in local_config.temporary()])
        [item] = cmd_owner.open_items()
        for part in ("pin", "echo broke >&2; exit 3", "exit 3: broke"):
            self.assertIn(part, item["step"])

    def test_status_lists_each_change_with_its_condition(self):
        self.record(("pin", "true", "o/r#7"), ("pause", "true", "2999-01-01"))
        listed = quiet(maintain.command_status)[1]
        self.assertEqual("pin: until o/r#7\npause: until 2999-01-01\n", listed)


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
        repo = committed_repo(self.root / "app")
        wt = temp_dir(self) / "wt"
        git(repo, "worktree", "add", "-q", "-b", "side", str(wt))
        shutil.rmtree(wt)
        return repo

    def test_a_worktree_with_no_folder_is_pruned_by_fix_and_left_by_a_check(self):
        repo = self.make()
        self.assertFalse(maintain.check_worktrees(self.cfg, False)[0].fixed)
        self.assertEqual(len(maintain.check_worktrees(self.cfg, False)), 1)
        self.assertTrue(maintain.check_worktrees(self.cfg, True)[0].fixed)
        self.assertEqual(maintain.check_worktrees(self.cfg, False), [])
        self.assertTrue(repo.exists())

    def test_fix_moves_an_idle_worktree_out_of_the_older_folder_only_when_no_run_holds_the_repo(self):  # #2423
        repo = committed_repo(self.root / "app")
        cfg = placement.Config(root=self.root, worktrees=self.root / placement.WORKTREES, archive=self.root / "_archive", watch=[], allow=[])
        old = self.root / "_worktrees" / "app-1"
        git(repo, "worktree", "add", "-q", "-b", "story/1", str(old))
        for held, run, moved in (("a dispatch claim holds story #1", {}, False), ("", {"pid": 1}, False), ("", {}, True)):
            with self.subTest(held=held, run=run), mock.patch.object(placement, "held_reason", return_value=held), \
                    mock.patch.object(maintain.repo_state, "origin", return_value="o/app"), mock.patch.object(maintain.run_lock, "active", return_value=run):
                (problem,) = maintain.check_worktrees(cfg, True)
                self.assertEqual(moved, problem.fixed)
                self.assertEqual(moved, (cfg.worktrees / "app-1" / "a.txt").exists())
        self.assertFalse(old.parent.exists())
        self.assertEqual([], maintain.check_worktrees(cfg, True))


class TestBranches(Base):
    def make(self):
        repo = committed_repo(self.root / "app")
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

    def test_a_merged_story_or_backup_branch_is_left_to_the_sweep(self):
        repo = self.make()
        git(repo, "branch", "-m", "done", "story/9")
        git(repo, "branch", "backup/app-9", "main")
        def left():
            return sorted(git(repo, "branch", "--format=%(refname:short)").stdout.split())
        with mock.patch.object(maintain, "swept_repos", return_value={repo.resolve()}):
            self.assertEqual([], maintain.check_branches(self.cfg, True))
        self.assertEqual(["backup/app-9", "main", "old", "story/9"], left())
        maintain.check_branches(self.cfg, True)  # a repo the sweep never visits
        self.assertEqual(["main", "old"], left())

    def test_an_unmerged_branch_older_than_a_day_with_no_worktree_is_reported_and_never_deleted(self):
        repo = self.make()
        git(repo, "branch", "-d", "done")
        self.assertEqual([], maintain.check_branches(self.cfg, False, now=time.time() + 24 * 3600 - 60))  # a minute short of a day: no problem
        found = maintain.check_branches(self.cfg, True, now=time.time() + 24 * 3600 + 60)  # a minute past
        self.assertEqual(1, len(found))
        self.assertIn("old", found[0].text)
        self.assertFalse(found[0].fixable)
        self.assertIn("old", git(repo, "branch", "--format=%(refname:short)").stdout.split())

    def test_an_old_story_branch_is_named_only_while_its_story_is_open(self):
        repo = self.make()
        git(repo, "branch", "-d", "done")
        git(repo, "branch", "-m", "old", "story/7")
        old = time.time() + 25 * 3600
        with mock.patch.object(maintain, "_open_story_numbers", return_value={7}):
            found = maintain.check_branches(self.cfg, True, now=old)
            self.assertEqual(1, len(found))
            self.assertIn("land when validation passes", found[0].text)
        with mock.patch.object(maintain, "_open_story_numbers", return_value=set()):
            with mock.patch.object(maintain, "swept_repos", return_value={repo.resolve()}):
                self.assertEqual([], maintain.check_branches(self.cfg, True, now=old))
            found = maintain.check_branches(self.cfg, True, now=old)  # never swept: reported
            self.assertIn("story/7", found[0].text)
        self.assertIn("story/7", git(repo, "branch", "--format=%(refname:short)").stdout.split())

    def test_a_branch_a_worktree_has_checked_out_is_left_alone(self):
        repo = self.make()
        git(repo, "worktree", "add", "-q", str(temp_dir(self) / "wt"), "done")
        self.assertEqual([p for p in maintain.check_branches(self.cfg, True, now=time.time() + 25 * 3600) if "done" in p.text], [])
        self.assertIn("done", git(repo, "branch", "--format=%(refname:short)").stdout.split())

    def test_a_develop_only_repo_is_cleaned_and_a_branch_merged_into_the_engine_branch_counts(self):  # #2490
        repo = self.make()
        tip = git(repo, "rev-parse", "main").stdout.strip()
        git(repo, "branch", "-M", "main", "develop")  # no main and no master: only origin/develop names the default
        git(repo, "update-ref", "refs/remotes/origin/develop", tip)
        self.assertIn("1 merged local branch", maintain.check_branches(self.cfg, False)[0].text)
        git(repo, "update-ref", "refs/remotes/origin/engine", git(repo, "rev-parse", "old").stdout.strip())
        with mock.patch.object(placement, "_default_ref", return_value="origin/engine"):
            self.assertIn("2 merged local branch", maintain.check_branches(self.cfg, False)[0].text)  # old is merged into the engine branch


class TestClosedStorySweep(Base):
    """Story 7 is closed and story 8 open. Each repo has a real bare origin, and GitHub is faked."""

    def setUp(self):
        super().setUp()
        import log_action
        self.trees = temp_dir(self).resolve()
        self.gh = mock.Mock(return_value=mock.Mock(returncode=0))
        slug = lambda repo, **kw: f"o/{Path(repo).name}"
        for patch in (mock.patch.object(repo_state, "origin", side_effect=slug),
                      mock.patch.object(open_issues, "fetch", return_value=[{"number": 8}]),
                      mock.patch.object(placement, "_open_pr", return_value=False),
                      mock.patch.object(log_action, "write_refusal", return_value=""),
                      mock.patch.object(log_action, "gh_api", self.gh)):
            patch.start()
            self.addCleanup(patch.stop)

    def make(self, name="app", branches=("story/7", "story/8")):
        """A repo under the root. Each branch is one commit past main, pushed, with a worktree."""
        origin = scratch_repo(self.trees / f"{name}.git", bare=True, branch="main")
        repo = scratch_repo(self.root / name, branch="main")
        git(repo, "remote", "add", "origin", str(origin))
        (repo / "docs").mkdir()
        board = {"repoOwner": "o", "repoName": name}
        (repo / "docs" / "backlog-config.json").write_text(json.dumps(board))
        git(repo, "commit", "--allow-empty", "-q", "-m", "x")
        git(repo, "push", "-q", "origin", "main")
        for branch in branches:
            tree = self.tree(name, branch)
            git(repo, "worktree", "add", "-q", "-b", branch, str(tree), "main")
            git(tree, "commit", "--allow-empty", "-q", "-m", branch)
            git(repo, "push", "-q", "origin", branch)
        return repo

    def tree(self, name, branch):
        return self.trees / f"{name}-{branch.replace('/', '-')}"

    def left(self, repo):
        """The branches still here and on origin, main aside."""
        here = git(repo, "branch", "--format=%(refname:short)").stdout.split()
        there = git(repo, "ls-remote", "--heads", "origin").stdout.split()[1::2]
        there = [r.removeprefix("refs/heads/") for r in there]
        return sorted(set(here) - {"main"}), sorted(set(there) - {"main"})

    def test_the_daily_tidy_bundles_then_removes_what_closed_stories_left_in_every_repo(self):
        every = ("story/7", "story/8", "backup/old-7")
        repos = [self.make(n, every) for n in ("one", "two", "three")]
        tips = {r.name: git(r, "rev-parse", "story/7").stdout.strip() for r in repos}
        stranger = self.make("stranger", every)  # no backlog config, so never adopted
        (stranger / "docs" / "backlog-config.json").unlink()
        with mock.patch.object(placement, "FRESH_HOURS", 0):
            found = maintain.check_tidy(self.cfg, True, ps_text="", tasks_dir=self.root / "none")
        removed = [p.removed for p in found if "of closed stories" in p.removed]
        self.assertEqual([f"6 item(s) of closed stories in {n}" for n in ("one", "three", "two")],
                         sorted((r.split(": ")[0] for r in removed), key=lambda r: r.split()[-1]))
        bundles = {b.name.rsplit("-", 1)[0]: b for b in (self.home / "backups").glob("*.bundle")}
        for repo in repos:
            self.assertEqual((["story/8"], ["story/8"]), self.left(repo))
            kept = [self.tree(repo.name, b).exists() for b in ("story/7", "story/8")]
            self.assertEqual([False, True], kept)
            heads = git(repo, "bundle", "list-heads", str(bundles[repo.name])).stdout
            self.assertIn(f"{tips[repo.name]} refs/heads/story/7", heads)
            self.assertIn("refs/remotes/origin/story/7", heads)
        self.assertEqual(([*sorted(every)], [*sorted(every)]), self.left(stranger))
        posts = [c.args[0] for c in self.gh.call_args_list]
        wanted = {f"repos/o/{r.name}/issues/7/comments" for r in repos}
        self.assertEqual(wanted, {p[0] for p in posts})
        said = next(p[2] for p in posts if "/one/" in p[0])
        for named in ("local branch story/7", "origin branch backup/old-7",
                      str(self.tree("one", "story/7")), str(bundles["one"])):
            self.assertIn(named, said)

    def test_uncommitted_claimed_and_freshly_used_work_stays_and_the_owner_is_asked_once(self):
        repo = self.make(branches=("story/7", "story/9", "story/10"))
        (self.tree("app", "story/7") / "note.txt").write_text("work")
        claim = {"app#9": {"agent": "builder", "at": time.time()},
                 "app#10": {"agent": "builder", "at": time.time() - 2.1 * 3600}}  # expired
        (self.home / "dispatch-claims.json").write_text(json.dumps(claim))
        for _ in range(2):
            found = maintain.check_tidy(self.cfg, True, ps_text="", tasks_dir=self.root / "none")
            quiet(maintain.report, found, True)
        every = ["story/10", "story/7", "story/9"]
        self.assertEqual((every, every), self.left(repo))  # 10 was used in the last two hours
        note = str(self.tree("app", "story/7"))
        asked = [i["step"] for i in cmd_owner.open_items() if note in i["step"]]
        self.assertEqual(1, len(asked), asked)
        self.assertIn("closed story #7", asked[0])
        why = {line.split(" (", 1)[1] for line in placement.sweep(repo, apply=False)}
        self.assertEqual({"story #7 is closed, with uncommitted changes)",
                          "a dispatch claim holds story #9)",
                          "used in the last 2 hours, so a builder may still be working in it)"},
                         why)  # one line each, so no worktree is both kept and removed
        placement.sweep(repo, done=10)  # a close does not wait out its builder's two hours
        self.assertEqual(["story/7", "story/9"], self.left(repo)[0])

    def test_a_just_closed_story_goes_and_a_preview_or_unread_list_removes_nothing(self):
        repo = self.make()
        git(repo, "branch", "backup/2026-12-10")  # a date, not story 10
        with mock.patch.object(placement, "FRESH_HOURS", 0):
            preview = "REMOVE app: branch story/7 (story #7 is closed; run with --apply)"
            waits = [f"KEEP   {self.tree('app', f'story/{n}')} "
                     f"(branch story/{n} goes only once its story closes)" for n in (7, 8)]
            self.assertEqual([waits[1], preview], placement.sweep(repo, apply=False))
            with mock.patch.object(open_issues, "fetch", return_value=None):
                self.assertEqual(waits, placement.sweep(repo))
        kept = ["backup/2026-12-10", "story/7", "story/8"]
        self.assertEqual((kept, ["story/7", "story/8"]), self.left(repo))
        with mock.patch.object(open_issues, "fetch", return_value=[{"number": 7}, {"number": 8}]):
            placement.sweep(repo, done=8)
        self.assertEqual((["backup/2026-12-10", "story/7"], ["story/7"]), self.left(repo))

    def test_no_bundle_means_nothing_is_removed(self):
        repo = self.make()
        real = placement.gitfiles.run
        full = subprocess.CompletedProcess([], 128, "", "disk full")
        def no_bundle(path, *args, **kw):
            return full if args[0] == "bundle" else real(path, *args, **kw)
        with mock.patch.object(placement, "FRESH_HOURS", 0), \
                mock.patch.object(placement.gitfiles, "run", side_effect=no_bundle):
            lines = placement.sweep(repo)
        self.assertEqual("FAILED app: no bundle, nothing was removed: disk full", lines[-1])
        self.assertEqual((["story/7", "story/8"], ["story/7", "story/8"]), self.left(repo))
        self.assertTrue(self.tree("app", "story/7").exists())


class TestStashes(Base):
    def test_a_landed_stash_is_bundled_and_dropped_and_one_with_other_work_is_named_once(self):
        repo = committed_repo(self.root / "app")
        git(repo, "branch", "-M", "main")
        (repo / "a.txt").write_text("landed")
        git(repo, "stash", "push", "-q", "-m", "done")
        (repo / "a.txt").write_text("landed")
        git(repo, "commit", "-q", "-am", "the same change")
        (repo / "new.txt").write_text("only here")
        git(repo, "stash", "push", "-q", "-u", "-m", "open")
        git(repo, "update-ref", "refs/remotes/origin/main", "main")
        kept, landed = git(repo, "stash", "list", "--format=%H").stdout.split()
        found = maintain.check_stashes(self.cfg, False)
        self.assertEqual([False, True], [p.fixable for p in found])
        for _ in range(2):
            quiet(maintain.report, maintain.check_stashes(self.cfg, True), True)
        self.assertEqual([kept], git(repo, "stash", "list", "--format=%H").stdout.split())
        bundle = self.home / "backups" / "stashes" / f"app-{landed[:12]}.bundle"
        self.assertIn(landed, git(repo, "bundle", "list-heads", str(bundle)).stdout)
        (line,) = [i["step"] for i in cmd_owner.open_items()]
        for part in ("app", kept[:8], "new.txt"):
            self.assertIn(part, line)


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
        return committed_repo(self.root / "app")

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
        started(self, mock.patch.dict(os.environ, {"OLIVERCODE_LOCAL_CONFIG": str(self.settings)}))

    def test_a_user_install_runs_no_suite_and_health_asks_for_no_result(self):  # #1596
        self.settings.write_text("{}")
        with mock.patch.object(maintain, "run_clean_clone_suite") as run:
            self.assertEqual([], maintain.check_suite(True, record=self.record))
        run.assert_not_called()
        self.assertEqual(((0, 0, 0), ""), self.health(maintain.suite_record(1, SUITE_FAIL)))

    def test_a_green_run_records_its_commit_exit_code_and_test_count(self):
        self.assertEqual({"commit": "abc123", "exit": 0, "tests": 40, "failed": []}, {k: v for k, v in maintain.suite_record(0, SUITE_PASS).items() if k != "at"})

    def test_a_suite_past_its_limit_is_stopped_and_recorded_as_a_timed_out_failure(self):  # #2290
        root = temp_dir(self)
        (root / "scripts").mkdir()
        (root / "scripts" / "run-tests.sh").write_text("sleep 30 & wait\n")  # a hung test with a child process
        with mock.patch.object(maintain, "SUITE_LIMIT", 0.5):
            result = maintain.run_clean_clone_suite(root)
        self.assertEqual(1, result["exit"])
        self.assertIn("timed out", result["note"])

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
        record = json.loads(self.record.read_text())
        self.assertEqual((1, 40), (record["exit"], record["tests"]))

    def test_health_reads_the_suite_record_by_its_result_age_and_commit(self):
        old, near = maintain.suite_record(0, SUITE_PASS), maintain.suite_record(0, SUITE_PASS)
        old["at"] -= 2 * 86400 + 60  # a minute past two days
        near["at"] -= 2 * 86400 - 60  # a minute inside two days
        cases = (
            ("a failed run", maintain.suite_record(1, SUITE_FAIL), "", (0, 1, 0), ("[FAIL]", "test_maintain, test_policy")),
            ("a record a minute past two days", old, "", (0, 1, 0), ("2.0 days ago",)),
            ("a record a minute inside two days", near, "", (1, 0, 0), ("[OK]",)),
            ("a record for another commit", {**maintain.suite_record(1, SUITE_FAIL), "commit": "a" * 40}, "b" * 40, (0, 0, 1), ("[INFO]", "aaaaaaaa")),
            ("a fresh green record", maintain.suite_record(0, SUITE_PASS), "", (1, 0, 0), ("[OK]",)),
        )
        for name, record, head, result, words in cases:
            with self.subTest(name):
                got, out = self.health(record, head=head)
                self.assertEqual(result, got)
                for word in words:
                    self.assertIn(word, out)


class TestDailyRow(unittest.TestCase):
    """The daily run keeps one run-log row of what health found, and on a maintainer's install what the suite found (#1607, #1732)."""

    HEALTH = "  [OK] fine\n  [WARN] gh is signed out\n  [FAIL] a link is broken\n  [FAIL] the suite failed\n  [INFO] note\n"

    def setUp(self):
        self.home = temp_dir(self)
        settings = self.home / "local.json"
        settings.write_text('{"engineBranch": "staging"}')
        record = maintain.suite_record(1, SUITE_FAIL)

        def health(**_):
            print(self.HEALTH)
            return 1

        for patch in (mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(self.home), "OLIVERCODE_LOCAL_CONFIG": str(settings)}),
                      mock.patch.multiple(maintain, **Base.stub_checks(keep=("check_health", "check_suite"))),  # these two run for real: the row holds their results
                      mock.patch.object(maintain.placement, "config"),
                      mock.patch.object(health_machine, "_sysctl_text", lambda: ""),
                      mock.patch.object(maintain, "run_clean_clone_suite", return_value=record),
                      mock.patch.object(maintain.repo_repair, "check", return_value=[]),
                      mock.patch("lib.cmd_health.command_health", health)):
            started(self, patch)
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
            setattr(self, name, started(self, patch))
        self.mine = self.clone()
        for key, value in (("user.email", "test@example.invalid"), ("user.name", "Test")):
            git(self.mine, "config", key, value)

    def clone(self):
        origin, self.work = self.origin_and_work("QUALITY_BASELINE.md", "standards\n")
        mine = self.root / "mine"
        git(self.root, "clone", "-q", str(origin), str(mine))
        return mine

    def push_one_more(self):
        (self.work / "a.txt").write_text("b")
        git(self.work, "add", "."); git(self.work, "commit", "-q", "-m", "two"); git(self.work, "push", "-q", "origin", "main")

    def head(self, repo):
        return git(repo, "rev-parse", "HEAD").stdout.strip()

    def files(self, repo):
        return tree_bytes(repo)

    def checked_unchanged(self, fix=True):
        """Run the repair check, which must leave the clone's head and files where they were; returns its problems."""
        before, files = self.head(self.mine), self.files(self.mine)
        problems = repo_repair.check(self.cfg, fix)
        self.assertEqual((before, files), (self.head(self.mine), self.files(self.mine)))
        return problems


class TestRepoRepair(RepoRepairCase):
    """Daily maintenance brings each adopted repo level with its remote and files one repair story for its setup gaps (#1643)."""

    GAP = [health_standards.Gap("validation", "it has no validation command", "olivercode bootstrap mine", ("scripts/validate.sh",))]

    def setUp(self):
        super().setUp()
        self.gaps = started(self, mock.patch.object(health_standards, "file_gaps", return_value=[]))
        started(self, mock.patch.object(cmd_fleet, "hook_plan", return_value=cmd_fleet.HookPlan(False, False, False, [])))  # hooks are TestHookRepair's

    def test_a_clean_checkout_behind_its_remote_is_named_without_fix_and_fast_forwarded_with_it(self):
        self.push_one_more()
        for fix, text in ((False, "behind origin/main"), (True, "fast-forwarded")):  # in order: the check-only row moves nothing, then the fix moves it
            with self.subTest(fix=fix):
                problems = self.checked_unchanged(False) if not fix else repo_repair.check(self.cfg, True)
                self.assertEqual([("repair", True, fix)], [(p.step, p.fixable, p.fixed) for p in problems])
                self.assertIn(text, problems[0].text)
        self.assertEqual(git(self.mine, "rev-parse", "origin/main").stdout.strip(), self.head(self.mine))

    def test_the_daily_job_writes_to_repos_and_github_only_with_daily_repo_changes_on(self):  # #1832
        self.push_one_more()
        before, gone = self.head(self.mine), temp_dir(self) / "gone"
        self.gaps.return_value = self.GAP
        settings = temp_dir(self) / "local.json"
        with mock.patch.multiple(maintain, **Base.stub_checks(keep=("check_repos", "check_worktrees"))), \
                mock.patch.object(maintain.placement, "config", return_value=self.cfg), \
                mock.patch.object(health_machine, "memory_pressure", return_value=None), \
                mock.patch.dict(os.environ, {"OLIVERCODE_LOCAL_CONFIG": str(settings)}):
            for on in (False, True):
                with self.subTest(on=on):
                    settings.write_text(json.dumps({"dailyRepoChanges": on}))
                    git(self.mine, "worktree", "add", "-q", "--detach", str(gone))
                    shutil.rmtree(gone)
                    code, out = quiet(maintain.command_maintain, ["--fix"])
                    report = (failure_log.home() / "maintenance.log").read_text().split("OliverCode maintain ")[-1]
                    self.assertNotIn("gone", git(self.mine, "worktree", "list").stdout)  # machine upkeep runs either way
                    self.assertEqual((on, on), (self.head(self.mine) != before, self.file.called))
                    self.assertEqual(not on, "set dailyRepoChanges" in report)
                    if not on:
                        self.assertEqual(0, code)
                        self.assertIn("[REPORTED] held:", out)  # the held line prints (#2047)
                        for words in ("behind origin/main and clean", "a repair story would be filed in Backlog. To turn this on",
                                      "set dailyRepoChanges to true"):
                            self.assertIn(words, report)
                    else:
                        self.assertNotIn("held:", out)  # nothing held: the report prints nothing for it (#2047)

    def test_an_edited_or_off_main_checkout_is_left_as_it_is_and_the_report_says_why(self):
        self.push_one_more()
        cases = (("edited", lambda: (self.mine / "QUALITY_BASELINE.md").write_text("edited\n")),
                 ("off main", lambda: git(self.mine, "checkout", "-q", "-b", "topic")))
        for text, unfit in cases:
            with self.subTest(text):
                git(self.mine, "checkout", "-q", "-f", "main")  # each row starts from a clean checkout on main
                unfit()
                problems = self.checked_unchanged()
                self.assertEqual([("repair", False, False)], [(p.step, p.fixable, p.fixed) for p in problems])
                self.assertIn(text, problems[0].text)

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
        self.assertIn("already open", again[0].text)
        self.opened.return_value = []
        self.epic.return_value = ("owner/mine", 900, "closed")
        repo_repair.check(self.cfg, True)
        self.assertEqual(2, self.file.call_count)
        self.assertIn("Epic: #900", self.file.call_args.args[3])

    def test_a_check_only_run_names_the_story_it_would_file_and_files_none(self):
        self.gaps.return_value = self.GAP
        problems = repo_repair.check(self.cfg, False)
        self.file.assert_not_called()
        self.assertEqual([("repair", True, False)], [(p.step, p.fixable, p.fixed) for p in problems])
        self.assertIn("would be filed", problems[0].text)

    def test_a_repo_with_a_gap_and_no_epic_files_nothing_and_names_the_config_key(self):
        self.gaps.return_value = self.GAP
        self.epic.return_value = ("owner/mine", 900, "gone")
        problems = repo_repair.check(self.cfg, True)
        self.file.assert_not_called()
        self.assertIn("no errorEpic", problems[0].text)

    def test_a_repo_oliver_code_may_not_write_in_files_nothing_and_says_why_without_asking_for_the_key(self):  # #1744
        def refused(where, root, asked):
            asked["owner/mine", where] = "this account cannot push to owner/mine"
            return "owner/mine", 900, "refused"

        self.gaps.return_value = self.GAP
        self.epic.side_effect = refused
        problems = repo_repair.check(self.cfg, True)
        self.file.assert_not_called()
        self.assertIn("cannot push to owner/mine", problems[0].text)
        self.assertNotIn("errorEpic", problems[0].text)

    def test_a_repo_left_unrepaired_is_tried_again_on_the_next_run_and_queues_no_owner_line(self):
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
        for name, value in (("skipped", True), ("other", False)):
            with self.subTest(name=name), mock.patch.object(repo_state, "skipped", return_value=value), \
                    mock.patch.object(placement, "belongs_to_other_device", return_value=name == "other"):
                self.assertEqual([], repo_repair.check(self.cfg, True))
        (self.mine / "QUALITY_BASELINE.md").unlink()
        self.assertEqual([], self.checked_unchanged())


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
        started(self, mock.patch.object(local_config, "OC_ROOT", self.oc))
        git(self.mine, "config", "core.hooksPath", ".git/hooks")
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

    def run_untouched(self, *wanted, fix=True):
        """Run the repair, which must name each of WANTED and leave the clone as it was; returns the report."""
        before = self.head(self.mine)
        text = self.run_repair(fix)
        for part in wanted:
            self.assertIn(part, text)
        self.assertEqual(before, self.head(self.mine))
        self.assertFalse((self.mine / "scripts").exists())
        self.assertFalse((self.mine / ".olivercode").exists())
        return text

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
        self.assertEqual({"validation", "tests"}, {gap.requirement for gap in health_standards.file_gaps(self.mine, self.oc)})
        self.assertIn("citing #42", text)

    def test_a_check_only_run_names_the_repair_and_writes_nothing(self):
        self.run_untouched("would be repaired", fix=False)

    def test_uncommitted_work_in_a_file_to_repair_leaves_the_repo_as_it_is(self):
        (self.mine / ".gitignore").write_text(".env\nmine\n")
        self.run_untouched("uncommitted work")
        self.assertEqual(".env\nmine\n", (self.mine / ".gitignore").read_text())

    def test_a_changed_managed_file_stays_and_is_named(self):
        self.publish({"QUALITY_BASELINE.md": "our own check\n"})
        text = self.run_repair()
        self.assertIn("QUALITY_BASELINE.md", text)
        self.assertEqual("our own check\n", (self.mine / "QUALITY_BASELINE.md").read_text())
        self.assertNotIn("QUALITY_BASELINE.md", git(self.mine, "show", "--name-only", "--format=", "HEAD").stdout)

    def test_a_refused_commit_puts_the_files_back_and_says_why(self):
        hook = self.mine / ".git" / "hooks" / "pre-commit"
        self.write(self.mine, {".git/hooks/pre-commit": "#!/bin/sh\necho no entry >&2\nexit 1\n"})
        hook.chmod(0o755)
        self.run_untouched("gates refused it")
        self.assertEqual("", git(self.mine, "status", "--porcelain", "--untracked-files=all").stdout)
        self.assertEqual("standards\n", (self.mine / "QUALITY_BASELINE.md").read_text())

    def test_an_unpushed_repair_is_named_and_no_second_one_is_made(self):
        self.run_repair()
        waiting = git(self.mine, "rev-parse", "--short", "HEAD").stdout.strip()
        git(self.mine, "rm", "-q", ".olivercode/policy.json"); git(self.mine, "commit", "-q", "-m", "drop")
        before = self.head(self.mine)
        self.assertIn(waiting, self.run_repair())
        self.assertEqual(before, self.head(self.mine))
        self.assertFalse((self.mine / ".olivercode" / "policy.json").exists())

    def test_a_checkout_that_is_not_level_or_has_no_story_to_cite_is_not_repaired(self):
        self.epic.return_value = ("owner/mine", 900, "gone")
        self.run_untouched("no repair story")
        self.epic.return_value = ("owner/mine", 900, "open")
        git(self.mine, "commit", "-q", "--allow-empty", "-m", "local")
        self.run_untouched("not level")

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
        lines = [f"mine: {requirement}: short. Fix: x" for requirement in ("managed-files", "permission-policy", "ignore")]

        def health(**_):
            print("\n".join(f"  [FAIL] {line}" for line in [*lines, "mine: hooks: core.hooksPath is unset. Fix: x"]))
            return 1

        with mock.patch("lib.cmd_health.command_health", health):
            _, out = quiet(maintain.report, maintain.check_health(), True)
        for line in lines:
            self.assertIn(f"[REPORTED] repair: {line}", out)
        self.assertEqual(1, len([item for item in cmd_owner.items() if item["status"] == "open"]))
        self.assertIn("mine (`x`)", [item["step"] for item in cmd_owner.items() if item["status"] == "open"][0])


class TestHookRepair(RepoRepairCase):
    """Daily maintenance updates an adopted repo's hook files and test runner copy, citing its repair story, when no check would go (#1645).
    The fake OliverCode ships a hook template for each hook that names one check, and the real runner as its current copy."""

    HOOKS = ("pre-commit", "pre-commit-private", "pre-push", "commit-msg")
    CURRENT = REPO_ROOT / "scripts" / "lib" / "smoke_runner.py"

    def setUp(self):
        super().setUp()
        started(self, mock.patch.object(health_standards, "file_gaps", return_value=[]))
        self.oc = scratch_repo(temp_dir(self, resolve=True) / "oc")
        templates = self.oc / "core" / "templates" / "project"
        templates.mkdir(parents=True)
        for name in self.HOOKS:
            (templates / name).write_text(f"#!/bin/sh\n# Generated by the repo's hook generator\nGATE_NAME=\"{name}\"\nexit 0\n")
            (templates / name).chmod(0o755)
        git(self.oc, "add", "."); git(self.oc, "commit", "-q", "-m", "ship the hooks")
        started(self, mock.patch.object(local_config, "OC_ROOT", self.oc))

    def install_current(self, repo):
        """The hooks a sync writes for a private repo, committed."""
        cmd_fleet._install_hook_pair(repo, self.oc / "core" / "templates" / "project", private_repo=True)
        git(repo, "add", ".githooks"); git(repo, "commit", "-q", "--no-verify", "-m", "Add the hooks")

    def commit_runner(self, text):
        copy = self.mine / "scripts" / "smoke_runner.py"
        copy.parent.mkdir(exist_ok=True)
        copy.write_text(text)
        git(self.mine, "add", "scripts/smoke_runner.py"); git(self.mine, "commit", "-q", "--no-verify", "-m", "Add the runner")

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
        text = self.text(self.checked_unchanged())
        self.assertIn('the check "Size ratchet" would go', text)
        self.assertIn("nothing was written", text)
        self.file.assert_not_called()

    def test_a_repo_whose_visibility_cannot_be_read_is_left_as_it_is(self):
        with mock.patch.object(cmd_fleet, "repo_visibility", return_value=("public", "gh could not read the repo's visibility")):
            problems = self.checked_unchanged()
        self.assertIn("visibility cannot be read", self.text(problems))
        self.assertFalse((self.mine / ".githooks").exists())
        self.file.assert_not_called()

    def test_uncommitted_hook_work_skips_the_repo_before_any_write(self):
        (self.mine / ".githooks").mkdir()
        (self.mine / ".githooks" / "pre-push").write_text("#!/bin/sh\nexit 0\n")
        problems = self.checked_unchanged()
        self.assertIn(".githooks/pre-push", self.text(problems))
        self.file.assert_not_called()

    def test_a_refused_hook_commit_puts_every_file_its_mode_and_the_hooks_path_back(self):
        (self.mine / ".githooks").mkdir()
        (self.mine / ".githooks" / "pre-push").write_text("#!/bin/sh\n# Generated by the repo's hook generator\nexit 0\n")
        (self.mine / ".githooks" / "pre-push").chmod(0o755)
        git(self.mine, "add", ".githooks"); git(self.mine, "commit", "-q", "--no-verify", "-m", "Add an old pre-push")
        before, head = self.files(self.mine), self.head(self.mine)
        with refusing_git("commit", 1, "[commit-msg] BLOCKED: refused\n"):
            problems = repo_repair.check(self.cfg, True)
        self.assertIn("gates refused it", self.text(problems))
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
        self.assertEqual([], self.checked_unchanged())
        self.assertFalse((self.mine / ".githooks").exists())

    def test_check_only_names_the_hook_update_and_writes_nothing(self):
        text = self.text(self.checked_unchanged(False))
        self.assertIn("would be updated", text)
        self.assertIn("would be filed", text)
        self.assertFalse((self.mine / ".githooks").exists())
        self.file.assert_not_called()

    def test_an_earlier_shipped_runner_is_updated_and_committed_alone_citing_the_repair_story(self):
        self.install_current(self.mine)
        ship_earlier_runner(self.oc, self.CURRENT, "# an earlier runner\n")
        self.commit_runner("# an earlier runner\n")
        before = self.head(self.mine)
        text = self.text(repo_repair.check(self.cfg, True))
        self.file.assert_called_once()
        self.assertIn("scripts/smoke_runner.py", text)
        self.assertEqual(["scripts/smoke_runner.py"], git(self.mine, "show", "--name-only", "--format=", "HEAD").stdout.split())
        self.assertEqual(before, git(self.mine, "rev-parse", "HEAD~1").stdout.strip())
        self.assertIn("(#42)", git(self.mine, "log", "-1", "--format=%s").stdout)
        self.assertEqual(self.CURRENT.read_bytes(), (self.mine / "scripts" / "smoke_runner.py").read_bytes())
        self.assertEqual("", git(self.mine, "status", "--porcelain").stdout)

    def test_a_runner_copy_that_matches_no_shipped_version_is_left_and_named(self):
        self.install_current(self.mine)
        ship_earlier_runner(self.oc, self.CURRENT, "# an earlier runner\n")
        self.commit_runner("# the owner's own runner\n")
        self.assertIn("matches no shipped copy", self.text(self.checked_unchanged()))
        self.assertEqual("# the owner's own runner\n", (self.mine / "scripts" / "smoke_runner.py").read_text())
        self.file.assert_not_called()
        with self.subTest("history cannot be read"):
            shutil.rmtree(self.oc / ".git")
            self.assertIn("matches no shipped copy", self.text(self.checked_unchanged()))


class TestHeldPull(RepoRepairCase):
    """The daily fast-forward stays where it is when the incoming hook files would drop a check or cannot be compared (#1724)."""

    BUILT = "#!/bin/sh\n# Generated by the repo's hook generator\n"

    def setUp(self):
        super().setUp()
        started(self, mock.patch.object(health_standards, "file_gaps", return_value=[health_standards.Gap("ignore", "lines missing", "fix", ("x.log",))]))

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
        with mock.patch.object(cmd_fleet, "repair_hooks") as commit_hooks:
            problems = self.checked_unchanged()
        text = " | ".join(p.text for p in problems)
        for part in (*wanted, f"To accept it, run `git -C {self.mine} pull --ff-only`"):
            self.assertIn(part, text)
        self.assertNotIn("delete", text)
        self.assertEqual("", git(self.mine, "status", "--porcelain").stdout)
        commit_hooks.assert_not_called()
        self.assertEqual({repo_repair.STEP}, {p.step for p in problems})  # a report-only step, so no owner line
        return text

    def test_an_incoming_change_that_drops_checks_names_each_one(self):
        self.adopt(pre_commit=("Secrets", "Size ratchet", "Style"))
        self.hook("pre-commit", "Secrets")
        self.publish()
        text = " | ".join(p.text for p in self.checked_unchanged(False))
        self.assertIn('the check "Style" would go', text)  # check-only names the check too
        self.assertNotIn("behind origin/main and clean", text)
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

    def test_a_changed_hook_whose_checks_cannot_be_compared_holds_the_pull(self):
        # The local row runs first: with no incoming pre-commit it has nothing to compare against, which the pre-commit row would change.
        for name, wanted in (("pre-commit.local", ".githooks/pre-commit.local cannot be compared"),
                             ("pre-commit", "its checks cannot be listed")):
            with self.subTest(name):
                self.hook(name, text="#!/bin/sh\nrun-my-checks\n")
                self.publish()
                git(self.mine, "pull", "-q", "--ff-only")
                self.hook(name, text="#!/bin/sh\nexit 0\n")
                self.publish()
                self.assert_held(wanted)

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
        with refusing_git("diff-tree", 124, "did not finish"):
            self.assert_held("the incoming hook files cannot be compared")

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
        started(self, mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(self.home), "OLIVERCODE_FAILURE_LOG": str(self.home / "failures.log")}))

    def test_the_same_gate_failure_three_times_is_reported_and_no_candidate_is_written(self):
        """#1275: three identical failures, then the nightly run: the repeat is reported and nothing is filed or listed."""
        for _ in range(3):
            failure_log.record("gate 4", "land interrupted", "r")
        with mock.patch("subprocess.run") as gh:
            problems = maintain.check_failure_gaps(True)
            self.assertEqual([], maintain.check_failure_gaps(False))
        self.assertTrue(any("blocked 3 times" in p.text for p in problems))
        gh.assert_not_called()
        self.assertEqual([False], [p.fixable for p in problems])  # reported once, with nothing for --fix to act on
        self.assertEqual(3, len(failure_log.entries()))  # the run adds no finding to the log it reads
        self.assertEqual([], sorted(p.name for p in self.home.iterdir() if "candidate" in p.name or "outbox" in p.name))

    def test_a_repeat_gate_block_is_reported_with_its_count_and_time_and_queues_no_owner_step(self):
        """#1569: a gate blocked 3 or more times stays in the maintenance report, and the owner queue holds only owner steps."""
        problem = maintain.Problem("blocker", "gate 4: land interrupted blocked 3 times, latest 2026-11-28T06:00:00Z", fixable=False)
        for _ in range(2):
            code, _ = quiet(maintain.report, [problem], True)
        self.assertEqual(1, code)
        self.assertEqual([], [i for i in cmd_owner.items() if i["status"] == "open"])
        log = (self.home / "maintenance.log").read_text()
        self.assertIn("[REPORTED] blocker", log)
        self.assertIn("blocked 3 times", log)
        self.assertNotIn("NEEDS A DECISION", log)

    def test_a_maintain_problem_that_needs_a_decision_still_queues_an_owner_step(self):
        quiet(maintain.report, [maintain.Problem("placement", "repo out of place: /x. move it", fixable=False)], True)
        self.assertIn("repo out of place", [i["step"] for i in cmd_owner.open_items()][0])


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
        found = maintain_state.check_state(False, self.home, self.LIMITS)
        self.assertEqual(["state"], [p.step for p in found])
        self.assertIn("1 lock file(s)", found[0].text)
        self.assertTrue(stale.exists())
        found = maintain_state.check_state(True, self.home, self.LIMITS)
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
            self.assertIsInstance(maintain_state.check_state(False, self.home, self.LIMITS), list)

    def test_the_slot_folder_the_test_runner_holds_is_left_in_place(self):
        """#1639: removing it would free the slots running validations hold."""
        with mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(self.home), "OLIVERCODE_VALIDATE_JOBS": "2"}), smoke_runner.share():
            self.assertEqual([], maintain_state.check_state(True, self.home, self.LIMITS))
            self.assertEqual(2, smoke_runner.held(self.home / "validate-slots"))

    def test_output_of_a_removed_job_is_removed_and_a_retired_name_is_not_named(self):
        dead = self.home / "idle-sessions.out"
        retired = [self.home / name for name in ("burndown.json", "work-map-state.json", "city.html", "city-github.json")]
        live = self.home / "maintain.out"
        for path in [dead, *retired, live]:
            path.write_text("x")
        self.assertFalse(maintain_state.check_state(False, self.home, self.LIMITS)[0].fixed)
        self.assertTrue(dead.exists())
        found = maintain_state.check_state(True, self.home, self.LIMITS)
        self.assertIn("output file(s)", found[0].text)
        self.assertTrue(found[0].fixed)
        self.assertFalse(dead.exists())
        self.assertTrue(all(p.exists() for p in [*retired, live]))  # no retired name is named or removed

    def test_old_markers_and_dead_files_are_named_by_a_check_and_removed_and_counted_by_fix(self):  # #1726
        old = self.home / "owner-shown-400"  # a root-level marker that an old install may hold
        digest = self.home / "status-digest.md"  # the digest a release before the retirement left in the home
        old.write_text("x")
        digest.write_text("x")
        (self.home / "marks").mkdir()
        retired = [self.home / name for name in ("hook-fires", "long-thread-s1", "validate-runs.jsonl", "validate-timings.json")]  # no code writes these now
        kept = [*retired, self.home / "validate-timings-shop-1a2b3c4d.json", self.home / "marks" / "long-thread-s2", self.home / "marks" / "owner-shown-401"]
        for path in kept:
            path.write_text("x")
        found = maintain_state.check_state(False, self.home, self.LIMITS)
        self.assertEqual(["2 file(s) no code reads: owner-shown-400, status-digest.md"], [p.text for p in found])
        self.assertFalse(found[0].fixed)
        self.assertTrue(old.exists() and digest.exists())
        found = maintain_state.check_state(True, self.home, self.LIMITS)
        self.assertTrue(found[0].fixed)
        self.assertEqual("2 file(s) no code reads: owner-shown-400, status-digest.md", found[0].removed)
        self.assertFalse(old.exists())
        self.assertFalse(digest.exists())
        self.assertTrue(all(p.exists() for p in kept))
        aged = self.home / "marks" / "spend-shown-2020-01-01"
        aged.write_text("x")
        os.utime(aged, (1, 1))
        maintain_state.check_state(True, self.home, self.LIMITS)  # a marker past MARK_DAYS goes and a fresh one stays
        self.assertFalse(aged.exists())
        self.assertTrue(all(p.exists() for p in kept))
        near, past = self.home / "marks" / "spend-shown-near", self.home / "marks" / "spend-shown-past"
        for path, age in ((near, 30 * 86400 - 60), (past, 30 * 86400 + 60)):  # a minute either side of 30 days
            path.write_text("x")
            os.utime(path, (time.time() - age,) * 2)
        maintain_state.check_state(True, self.home, self.LIMITS)
        self.assertTrue(near.exists())
        self.assertFalse(past.exists())

    def test_a_log_over_its_limit_is_cut_to_its_newest_whole_lines(self):
        log = self.home / "maintenance.log"
        lines = [f"line {n:03d}\n" for n in range(40)]  # 9 bytes each, so 11 whole lines fit in 100 bytes
        log.write_text("".join(lines))
        os.utime(log, (1, 1))  # quiet for a long time, so a run may cut it
        found = maintain_state.check_state(False, self.home, self.LIMITS)
        self.assertIn("1 log(s) over 100 bytes", found[0].text)
        found = maintain_state.check_state(True, self.home, self.LIMITS)
        self.assertTrue(found[0].fixed)
        self.assertEqual(lines[-11:], log.read_text().splitlines(keepends=True))

    def test_a_failure_log_cut_keeps_the_lines_it_removes_under_a_new_name_each_time(self):
        log = self.home / "failures.log"
        lines = [f"line {n:03d}\n" for n in range(40)]
        log.write_text("".join(lines))
        os.utime(log, (1, 1))
        found = maintain_state.check_state(True, self.home, self.LIMITS)
        self.assertTrue(found[0].fixed)
        self.assertEqual(lines[-11:], log.read_text().splitlines(keepends=True))
        saved = list((self.home / "backups").iterdir())
        self.assertEqual(["".join(lines[:-11])], [p.read_text() for p in saved])
        log.write_text("".join(lines))
        os.utime(log, (1, 1))
        maintain_state.check_state(True, self.home, self.LIMITS)
        self.assertEqual(2, len(list((self.home / "backups").iterdir())))
        self.assertIn(saved[0], (self.home / "backups").iterdir())

    def test_a_failure_log_that_cannot_keep_its_cut_lines_is_left_whole_and_stays_unfixed(self):
        log = self.home / "failures.log"
        text = "".join(f"line {n:03d}\n" for n in range(40))
        log.write_text(text)
        os.utime(log, (1, 1))
        (self.home / "backups").write_text("not a folder")
        found = maintain_state.check_state(True, self.home, self.LIMITS)
        self.assertEqual(1, len(found))
        self.assertFalse(found[0].fixed)
        self.assertEqual(text, log.read_text())

    def test_a_log_written_within_the_last_hour_is_left_and_a_clean_home_reports_nothing(self):
        log = self.home / "maintenance.log"
        log.write_text("short\n")
        self.assertEqual([], maintain_state.check_state(True, self.home, self.LIMITS))
        log.write_text("".join(f"line {n:03d}\n" for n in range(40)))
        self.assertEqual([], maintain_state.check_state(True, self.home, self.LIMITS))
        self.assertEqual(360, log.stat().st_size)
        os.utime(log, (time.time() - 3600 + 60,) * 2)  # a minute short of an hour: a writer may still be at it
        self.assertEqual([], maintain_state.check_state(True, self.home, self.LIMITS))
        os.utime(log, (time.time() - 3600 - 60,) * 2)  # a minute past
        self.assertIn("1 log(s) over 100 bytes", maintain_state.check_state(True, self.home, self.LIMITS)[0].text)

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
        daily = quiet(health_checks._check_state_folder, self.home, {**self.LIMITS, "stateEntries": 2}, False)[1]
        self.assertNotIn("maintain --fix", daily)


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
        found = maintain_state.check_run_folders(False, str(self.tmp))
        self.assertIn("left by a crashed run", found[0].text)
        self.assertFalse(found[0].fixed)
        self.assertTrue(dead.exists())
        found = maintain_state.check_run_folders(True, str(self.tmp))
        self.assertIn("removed", found[0].text)
        self.assertTrue(found[0].fixed)
        self.assertFalse(dead.exists())
        self.assertEqual([], maintain_state.check_run_folders(True, str(self.tmp)))

    def test_a_live_runners_folder_stays_whether_it_is_this_process_or_a_child(self):
        mine = self.tmp / f"oc-run-{os.getpid()}-abc"
        mine.mkdir()
        child = subprocess.Popen(["sleep", "60"])
        self.addCleanup(lambda: (child.kill(), child.wait()))
        theirs = self.tmp / f"oc-run-{child.pid}-def"
        theirs.mkdir()
        self.assertEqual([], maintain_state.check_run_folders(True, str(self.tmp)))
        self.assertTrue(mine.exists())
        self.assertTrue(theirs.exists())

    def test_other_temp_files_and_folders_with_no_pid_are_never_removed(self):
        kept = [self.tmp / "com.apple.thing", self.tmp / "oc-run-nopid", self.tmp / f"oc-run-{self.dead_pid()}-log.txt"]
        kept[0].mkdir()
        kept[1].mkdir()
        kept[2].write_text("x")  # a file, not a run folder, though its pid is gone
        self.assertEqual([], maintain_state.check_run_folders(True, str(self.tmp)))
        self.assertTrue(all(p.exists() for p in kept))

    def test_the_daily_report_lists_a_temp_warning_with_no_owner_line_and_no_failure(self):
        (self.tmp / "one").write_text("x")

        def health(**_):
            print("  [WARN] gh is signed out")
            health_checks._check_temp_folder(str(self.tmp))
            return 0

        with mock.patch.object(run_scope, "TEMP_ENTRIES", 0), mock.patch("lib.cmd_health.command_health", health):
            problems = maintain.check_health()
        code, out = quiet(maintain.report, problems, True)
        self.assertEqual((["temp"], 0, ""), ([p.step for p in problems], code, out))
        self.assertIn("[REPORTED] temp", (self.home / "maintenance.log").read_text())
        self.assertEqual(([], []), (cmd_owner.open_items(), failure_log.entries()))


class TestTempSweep(Base):
    """The daily run removes this user's old test leftovers, and nothing else (#1638). Each test sweeps
    only folders it built. A faked clock makes what it just made 4 days old, and a fake holder check stands in for lsof unless the test starts a holder."""

    def setUp(self):
        super().setUp()
        self.tmp = temp_dir(self, resolve=True)
        self.later = time.time() + 4 * 86400
        self.clock = mock.patch.object(maintain_state, "time", mock.Mock(time=lambda: self.later))
        started(self, self.clock)
        self.held = started(self, mock.patch.object(run_scope, "held", return_value=set()))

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
        [problem] = maintain_state.sweep_test_leftovers(True, [str(self.tmp)])
        self.assertEqual([], self.names())
        self.assertTrue(problem.fixed)
        self.assertIn("olivercode-test-home-ab_9cd0e", problem.text)
        self.assertIn("olivercode-gates-12345678", problem.removed)
        self.assertEqual([], maintain_state.sweep_test_leftovers(True, [str(self.tmp)]))

    def test_young_entries_stay_and_so_does_a_folder_with_one_young_part(self):
        self.young(self.folder("olivercode-test-aaaaaaaa"))
        deep = self.folder("inner", self.folder("olivercode-test-bbbbbbbb"))
        self.young(deep / "file")
        self.assertEqual([], maintain_state.sweep_test_leftovers(True, [str(self.tmp)]))
        self.assertEqual(["olivercode-test-aaaaaaaa", "olivercode-test-bbbbbbbb"], self.names())
        os.utime(self.folder("olivercode-test-cccccccc"), (self.later - 3 * 86400 + 60,) * 2)  # a minute short of 3 days: stays
        os.utime(self.folder("olivercode-test-dddddddd"), (self.later - 3 * 86400 - 60,) * 2)  # a minute past: removed
        [problem] = maintain_state.sweep_test_leftovers(True, [str(self.tmp)])
        self.assertIn("olivercode-test-dddddddd", problem.text)
        self.assertEqual(["olivercode-test-aaaaaaaa", "olivercode-test-bbbbbbbb", "olivercode-test-cccccccc"], self.names())

    def test_an_entry_just_made_with_an_old_modification_time_stays(self):
        self.clock.stop()
        path = self.folder("olivercode-test-aaaaaaaa")
        for part in (path / "file", path):
            os.utime(part, (1, 1))
        self.assertEqual([], maintain_state.sweep_test_leftovers(True, [str(self.tmp)]))
        self.assertTrue(path.exists())
        self.clock.start()

    def test_any_other_name_stays(self):
        names = ["olivercode-abcdefgh", "olivercode-test-abcdefg", "olivercode-test-abcdefghi", "olivercode-test-ABCDEFGH", "olivercode-test-abcdefgh.log",
                 "my-olivercode-test-abcdefgh", "oc-run-abcdefgh", "oc-wip-abcdefgh", "tmpabcdefgh"]
        for name in names:
            self.folder(name)
        self.assertEqual([], maintain_state.sweep_test_leftovers(True, [str(self.tmp)]))
        self.assertEqual(sorted(names), self.names())

    def test_another_users_entry_stays(self):
        self.folder("olivercode-test-aaaaaaaa")
        with mock.patch.object(maintain_state.os, "getuid", return_value=os.getuid() + 1):
            self.assertEqual([], maintain_state.sweep_test_leftovers(True, [str(self.tmp)]))
        self.assertEqual(["olivercode-test-aaaaaaaa"], self.names())

    def test_a_link_stays_and_no_link_is_followed(self):
        outside = temp_dir(self, resolve=True)
        kept = self.folder("olivercode-test-outside1", outside)
        (self.tmp / "olivercode-test-linklink").symlink_to(kept)
        (self.folder("olivercode-test-aaaaaaaa") / "way-out").symlink_to(outside)
        maintain_state.sweep_test_leftovers(True, [str(self.tmp)])
        self.assertEqual(["olivercode-test-linklink"], self.names())
        self.assertEqual(["file"], self.names(kept))

    def test_a_held_entry_stays(self):
        busy, free = self.folder("olivercode-test-busybusy"), self.folder("olivercode-test-freefree")
        self.held.side_effect = lambda paths: {p for p in paths if p == busy}
        [problem] = maintain_state.sweep_test_leftovers(True, [str(self.tmp)])
        self.assertIn("olivercode-test-freefree", problem.text)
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
        [problem] = maintain_state.sweep_test_leftovers(True, [str(self.tmp)])
        self.assertIn("olivercode-test-aaaaaaaa", problem.text)
        self.assertEqual([False, True, True], [p.exists() for p in (first, held_late, changed)])

    def test_a_failed_holder_check_removes_nothing_and_the_report_says_why(self):
        self.folder("olivercode-test-aaaaaaaa")
        self.held.side_effect = OSError("lsof exited 1")
        for fix in (True, False):
            problems = maintain_state.sweep_test_leftovers(fix, [str(self.tmp)])
            self.assertIn("kept", problems[0].text)
            self.assertIn("lsof exited 1", problems[0].text)
            self.assertEqual([False], [p.fixed for p in problems])
        self.assertEqual(["olivercode-test-aaaaaaaa"], self.names())
        self.assertIn("failed: lsof exited 1", quiet(maintain.report, problems, False)[1])

    def test_a_holder_check_that_fails_part_way_reports_what_went_and_why_the_rest_stayed(self):
        self.folder("olivercode-test-aaaaaaaa")
        self.folder("olivercode-test-bbbbbbbb")
        self.held.side_effect = [set(), set(), OSError("lsof exited 1")]
        problems = maintain_state.sweep_test_leftovers(True, [str(self.tmp)])
        self.assertEqual([True, False], [p.fixed for p in problems])
        self.assertIn("kept", problems[1].text)
        self.assertEqual(["olivercode-test-bbbbbbbb"], self.names())

    def test_an_entry_that_cannot_be_removed_is_named(self):
        self.folder("olivercode-test-aaaaaaaa")
        with mock.patch.object(run_scope, "remove"):
            [problem] = maintain_state.sweep_test_leftovers(True, [str(self.tmp)])
        self.assertFalse(problem.fixed)
        self.assertIn("could not be removed", problem.text)
        self.assertIn("olivercode-test-aaaaaaaa", problem.text)

    def test_check_only_names_the_count_and_removes_nothing(self):
        self.folder("olivercode-test-aaaaaaaa")
        self.folder("olivercode-test-bbbbbbbb")
        [problem] = maintain_state.sweep_test_leftovers(False, [str(self.tmp)])
        self.assertTrue(problem.fixable)
        self.assertFalse(problem.fixed)
        self.assertIn("olivercode-test-bbbbbbbb", problem.text)
        self.assertEqual(2, len(self.names()))

    def test_only_the_real_daily_run_sweeps_the_user_temp_folder_and_the_run_folder_base(self):
        user = temp_dir(self, resolve=True)
        self.folder("olivercode-test-useruser", user)
        self.folder("olivercode-test-basebase")
        with mock.patch.object(run_scope, "BASE", str(self.tmp)), mock.patch.object(run_scope, "user_temp", return_value=str(user)):
            self.assertEqual([], maintain_state.check_state(True, self.home, {"stateLogBytes": 0}))
            self.assertEqual(1, len(self.names()))
            with mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(self.home)}):
                problems = maintain_state.check_state(True, limits={"stateLogBytes": 0})
        self.assertEqual(["temp sweep"], [p.step for p in problems])
        self.assertEqual([], self.names())
        self.assertEqual([], self.names(user))


class TestHealthStep(Base):
    """maintain runs `olivercode health` without a TypeError and names each stale worktree once (#1499)."""

    def setUp(self):
        super().setUp()
        for name in ("_sysctl_text", "_top_text", "_names_text", "_ps_text", "_pmset_text"):  # health reads no live process, memory or sleep figure
            started(self, mock.patch.object(health_machine, name, lambda: ""))
        started(self, mock.patch.object(health_machine.launchd, "loaded", lambda label: True))  # no launchctl: every job counts as loaded
        # live readings of /tmp and each origin, which no assertion here reads
        names = ("_check_temp_folder", "_check_remotes_resolve")
        stubs = {n: mock.Mock(return_value=(0, 0, 0)) for n in names}
        started(self, mock.patch.multiple(cmd_health, **stubs))

    def test_maintain_runs_health_and_reports_a_misplaced_checkout_once(self):
        finding = mock.Mock(kind="checkout", path="/x/repo", fix="Move it")
        with mock.patch.object(maintain.placement, "findings", return_value=[finding]), \
                mock.patch.object(maintain.placement, "_read_worktrees", return_value=[]) as read, \
                mock.patch.object(cmd_health, "_claude_dir", lambda: self.claude):
            problems, _ = quiet(maintain.run, False, self.cfg)
        self.assertEqual(["placement"], [p.step for p in problems if "checkout out of place: /x/repo" in p.text])
        self.assertEqual(1, read.call_count)  # the tidy, the hook checks and health's spent lines share one reading

    def test_a_stale_worktree_is_named_once(self):
        repo = scratch_repo(temp_dir(self) / "widget")
        wt = mock.Mock(path=repo)
        with mock.patch.object(maintain.placement, "worktrees", return_value=[wt]), \
                mock.patch("lib.health_standards.stale_hook", return_value="hooks.py changed on origin/main"):
            problems = maintain.check_worktree_hooks(self.cfg)
        self.assertEqual(1, len(problems))
        self.assertTrue(problems[0].text.startswith(str(repo)))


class TestQueues(Base):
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


if __name__ == "__main__":
    unittest.main()
