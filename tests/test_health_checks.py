"""Tests for `olivercode health`: the checks in health_checks, health_chat, health_machine, health_standards and health_topology, and
the lines and summary cmd_health adds.

A check that reads outside this repo must degrade to a skip or a warning when that context is missing, and fail only on a real problem.
"""

import importlib
import json
import os
import plistlib
import shutil
import subprocess
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from _fleet_case import ScratchHome
from _support import REPO_ROOT, clean_compact_env, git, load_script, looked, scratch_repo, quiet, temp_dir

health = load_script("scripts/lib/health_checks.py", "health_checks")
from lib import backlog_setup, gh_budget, health_chat, health_machine, health_standards, health_topology, run_scope  # noqa: E402
from lib import cmd_health, context_budget, placement, repo_gates  # noqa: E402
from lib import cli, cmd_guide, limits, local_config, repo_state  # noqa: E402
from lib.limits import LIMITS_FILE  # noqa: E402
from lib.health_report import print_report, row  # noqa: E402
from lib.repo_state import Problem  # noqa: E402


class HealthBase(unittest.TestCase):
    def setUp(self):
        self.root = temp_dir(self, resolve=True)


class VaultSkillLinks(HealthBase):
    def setUp(self):
        super().setUp()
        self.skills = self.root / "skills-folder"
        self.linked = self.root / "home" / ".claude" / "skills"
        env = mock.patch.dict(os.environ, {"HOME": str(self.root / "home")})
        env.start()
        self.addCleanup(env.stop)

    def skill(self, rel):
        folder = self.skills / rel
        folder.mkdir(parents=True)
        (folder / "SKILL.md").write_text("---\nname: x\n---\n")
        return folder

    def check(self):
        return looked(health._check_vault_skill_links, self.skills)[0]


class RemotesResolve(HealthBase):
    def repo(self, name, origin=None):
        path = self.root / name
        scratch_repo(path)
        if origin:
            git(path, "remote", "add", "origin", origin)
        return path

    def check(self, repos, stderr=None, code=128, signed_in=True):
        """The result with `gh auth status` faked and, when `stderr` is given, every ls-remote answering it. `self.probed` holds the URLs asked."""
        real_run, self.probed = subprocess.run, []

        def fake_run(cmd, *args, **kwargs):
            if cmd[:2] == ["gh", "auth"]:
                return subprocess.CompletedProcess(cmd, 0 if signed_in else 1, stdout="", stderr="")
            if "ls-remote" in cmd:
                self.probed.append(cmd[-1])
                if stderr is not None:
                    return subprocess.CompletedProcess(cmd, code, stdout="", stderr=stderr)
            return real_run(cmd, *args, **kwargs)

        with mock.patch.object(subprocess, "run", fake_run):
            return looked(health_topology._check_remotes_resolve, repos)[0]


class ClaudeAuth(unittest.TestCase):
    def check(self, status=None, missing=False):
        """(counts, text) of the Claude login check, with `claude auth status --json` faked to print `status`, or to be missing."""
        def runner():
            if missing:
                raise FileNotFoundError("claude")
            return subprocess.CompletedProcess(["claude"], 0, stdout=json.dumps(status), stderr="")
        return looked(health_topology._check_claude_auth, runner)

    def test_a_login_that_expires_within_seven_days_warns_with_the_date_and_no_account_detail(self):
        expiry = datetime.now(timezone.utc) + timedelta(days=3)
        counts, text = self.check({"loggedIn": True, "loginExpiresAt": expiry.isoformat(), "email": "owner@example.com"})
        self.assertEqual(counts, (0, 0, 0, 1))
        self.assertIn(expiry.date().isoformat(), text)
        self.assertIn("claude auth login", text)
        self.assertNotIn("owner@example.com", text)

    def test_a_signed_out_login_warns_and_names_the_login_command(self):
        counts, text = self.check({"loggedIn": False, "loginExpiresAt": None})
        self.assertEqual(counts, (0, 0, 0, 1))
        self.assertIn("claude auth login", text)

    def test_a_later_date_no_date_or_a_missing_command_neither_warns_nor_fails(self):
        later = datetime.now(timezone.utc) + timedelta(days=60)
        self.assertEqual(self.check({"loggedIn": True, "loginExpiresAt": later.isoformat()})[0], (1, 0, 0, 0))
        self.assertEqual(self.check({"loggedIn": True, "loginExpiresAt": None})[0], (1, 0, 0, 0))
        self.assertEqual(self.check(missing=True)[0], (0, 0, 1, 0))


class BranchRules(HealthBase):
    def repo(self, name, origin=None):
        path = scratch_repo(self.root / name)
        if origin:
            git(path, "remote", "add", "origin", origin)
        return path

    def check(self, repos, rules, code=0):
        def runner(args, stdin=None):
            if code:
                return code, "", "HTTP 403: Upgrade to GitHub Pro"
            return 0, json.dumps({"default_branch": "main"} if args[-1].count("/") == 2 else [{"type": t} for t in rules]), ""
        with mock.patch.object(backlog_setup.board_api, "default_runner", runner), mock.patch.object(gh_budget, "refusal", return_value=""):
            return looked(health_topology._check_branch_rules, repos)

    def test_a_gone_rule_names_the_repo_and_the_command_that_restores_it(self):
        work = self.repo("work", origin="https://github.com/acme/work.git")
        self.assertEqual((1, 0, 0, 0), self.check([("work", work)], ["deletion", "non_fast_forward", "pull_request"])[0])
        result, out = self.check([("work", work)], [])
        self.assertEqual((0, 0, 0, 1), result)
        self.assertIn("work:", out)
        self.assertIn("olivercode backlog-setup", out)
        self.assertEqual((0, 0, 0, 1), self.check([("work", work)], ["deletion"])[0])

    def test_a_refusal_warns_once_and_a_repo_with_no_github_origin_is_passed_over(self):
        one, two = (self.repo(n, origin=f"https://github.com/acme/{n}.git") for n in ("one", "two"))
        result, out = self.check([("local", self.repo("local")), ("one", one), ("two", two)], [], code=1)
        self.assertEqual((0, 0, 0, 1), result)
        self.assertEqual(1, out.count("not checked"))


class OversizedTracked(HealthBase):
    def repo(self, name, files):
        path = self.root / name
        scratch_repo(path)
        for rel, size in files.items():
            (path / rel).write_bytes(b"x" * size)
        git(path, "add", ".")
        return path

    def check(self, repos):
        with mock.patch.object(health_topology, "GITHUB_FILE_LIMIT", 100):
            return looked(health_topology._check_oversized_tracked, repos)

    def test_a_tracked_file_over_the_limit_fails_its_repo(self):
        big = self.repo("big", {"small.txt": 10, "huge.bin": 101})
        ok = self.repo("ok", {"small.txt": 100})
        (result, out) = self.check([("big", big), ("ok", ok)])
        self.assertEqual((0, 1, 0, 0), result)
        self.assertIn("big: huge.bin", out)

        real_stat = Path.stat

        def stat(p, *args, **kwargs):
            if p.name == "small.txt":
                raise OSError("unreadable")
            return real_stat(p, *args, **kwargs)

        with mock.patch.object(Path, "stat", stat):
            (result, out) = self.check([("ok", ok)])
        self.assertEqual((0, 0, 0, 1), result)
        self.assertIn("cannot stat small.txt", out)


class GitHubStandards(HealthBase):
    """The board and delete-on-merge checks (#1834). GitHub is faked: `gh` answers from the test, and the board's fields are never read live."""

    def setUp(self):
        super().setUp()
        self.repo = self.root / "adopted"
        scratch_repo(self.repo)
        git(self.repo, "remote", "add", "origin", "https://github.com/owner/adopted.git")
        (self.repo / "docs").mkdir()
        (self.repo / "docs" / "backlog-config.json").write_text(json.dumps(
            {"repoOwner": "owner", "repoName": "adopted", "projectOwner": "owner", "projectNumber": 3}), encoding="utf-8")

    def run_checks(self, merge="true", problems=(), stop="", board_error=None):
        """(the gaps, the subprocess mock, the board read mock) with `gh api` answering `merge` and the board differing by `problems`."""
        real_run = subprocess.run

        def fake_run(cmd, *args, **kwargs):
            if cmd[0] == "gh":
                return subprocess.CompletedProcess(cmd, 0, stdout=f"{merge}\n", stderr="")
            return real_run(cmd, *args, **kwargs)

        with mock.patch.object(subprocess, "run", side_effect=fake_run) as run, \
                mock.patch.object(backlog_setup.kanban, "read_fields_from_gh", side_effect=board_error, return_value={}) as read, \
                mock.patch.object(backlog_setup.kanban, "check_baseline", return_value=list(problems)):
            gaps = health_standards._github_gaps(self.repo, {"why": stop})
        return gaps, run, read

    def test_a_board_that_differs_and_a_kept_branch_each_fail_with_their_fix(self):
        gaps, _, _ = self.run_checks(merge="false", problems=["Status: missing option Done. Fix: add Done to the Status field."])
        by = {gap.requirement: gap for gap in gaps}
        self.assertEqual(set(by), {"board", "delete-on-merge"})
        self.assertIn("missing option Done", by["board"].why)
        self.assertIn("olivercode backlog-setup", by["board"].fix)
        self.assertTrue(by["board"].fix.endswith("--apply"))
        self.assertEqual(by["delete-on-merge"].fix, "gh repo edit owner/adopted --delete-branch-on-merge")
        self.assertFalse(any(gap.warn for gap in gaps))


class StandardsTally(HealthBase):
    """The repo standards tally (#2481): a repo whose gaps are all excepted passes, and a held run reads a repo as public with no GitHub call."""

    def setUp(self):
        super().setUp()
        self.oc = self.root / "oc"
        self.oc.mkdir()
        self.repo = self.root / "adopted"
        scratch_repo(self.repo)
        (self.repo / "QUALITY_BASELINE.md").write_text("")
        (self.repo / "docs").mkdir()
        self.gap = health_standards.Gap("ignore", "git does not ignore build", "fix it", (".gitignore",))

    def check(self, stopped=None, held=False, visibility="private"):
        """(result, printed text, the stopped_hook mock, the repo_visibility mock) of the standards check, with GitHub on hold when `held`."""
        with mock.patch.object(health_standards, "install_linked", return_value=True), \
                mock.patch.object(health_standards, "file_gaps", return_value=[self.gap]), \
                mock.patch.object(repo_state, "repos_under_root", return_value=[self.repo]), \
                mock.patch.object(health_standards, "stopped_hook", return_value=stopped) as hook, \
                mock.patch.object(gh_budget, "blocked_until", return_value=1e12 if held else 0.0), \
                mock.patch.object(repo_state, "repo_visibility", return_value=(visibility, "")) as seen:
            result, text = looked(lambda: health_standards._check_standards(self.oc, {}))
        return result, text, hook, seen

    def test_an_untagged_repo_asks_github_nothing(self):
        _, _, hook, seen = self.check(stopped=None)
        self.assertEqual((0, [False]), (seen.call_count, [call.args[2] for call in hook.call_args_list]))

    def test_a_second_oliver_code_checkout_with_the_installed_origin_is_skipped(self):
        """A separate clone of OliverCode at another path is not checked as an adopted repo when its origin matches the engine's."""
        second = self.root / "OliverCode-alt"
        scratch_repo(second)
        (second / "QUALITY_BASELINE.md").write_text("")
        oc_origin = "acme/OliverCode"

        def mock_origin(p, **kwargs):
            if p == self.oc or p == second:
                return oc_origin
            return None

        with mock.patch.object(health_standards, "install_linked", return_value=True), \
                mock.patch.object(health_standards, "file_gaps", return_value=[self.gap]), \
                mock.patch.object(repo_state, "repos_under_root", return_value=[second]), \
                mock.patch.object(health_standards, "stopped_hook", return_value=None), \
                mock.patch.object(repo_state, "origin", side_effect=mock_origin), \
                mock.patch.object(gh_budget, "blocked_until", return_value=0.0), \
                mock.patch.object(health_standards, "_github_gaps", return_value=[]):
            result, text = looked(lambda: health_standards._check_standards(self.oc, {}))
        self.assertEqual((0, 0, 0, 0), result)
        self.assertEqual("", text)

    def test_a_repo_with_a_different_origin_still_reports_missing_files(self):
        """A repo with a different origin than OliverCode gets checked normally, so a gap is reported."""
        adopted = self.root / "adopted"
        scratch_repo(adopted)
        (adopted / "QUALITY_BASELINE.md").write_text("")
        oc_origin = "acme/OliverCode"
        adopted_origin = "user/my-repo"

        def mock_origin(p, **kwargs):
            if p == self.oc:
                return oc_origin
            elif p == adopted:
                return adopted_origin
            return None

        with mock.patch.object(health_standards, "install_linked", return_value=True), \
                mock.patch.object(health_standards, "file_gaps", return_value=[self.gap]), \
                mock.patch.object(repo_state, "repos_under_root", return_value=[adopted]), \
                mock.patch.object(health_standards, "stopped_hook", return_value=None), \
                mock.patch.object(repo_state, "origin", side_effect=mock_origin), \
                mock.patch.object(gh_budget, "blocked_until", return_value=0.0), \
                mock.patch.object(health_standards, "_github_gaps", return_value=[]):
            result, text = looked(lambda: health_standards._check_standards(self.oc, {}))
        self.assertEqual((0, 1, 0, 0), result)
        self.assertIn("ignore", text)

    def test_a_repo_with_no_origin_still_reports_missing_files(self):
        """A repo with no GitHub origin (local only) gets checked normally, so a gap is reported."""
        adopted = self.root / "adopted"
        scratch_repo(adopted)
        (adopted / "QUALITY_BASELINE.md").write_text("")
        oc_origin = "acme/OliverCode"

        def mock_origin(p, **kwargs):
            if p == self.oc:
                return oc_origin
            return None

        with mock.patch.object(health_standards, "install_linked", return_value=True), \
                mock.patch.object(health_standards, "file_gaps", return_value=[self.gap]), \
                mock.patch.object(repo_state, "repos_under_root", return_value=[adopted]), \
                mock.patch.object(health_standards, "stopped_hook", return_value=None), \
                mock.patch.object(repo_state, "origin", side_effect=mock_origin), \
                mock.patch.object(gh_budget, "blocked_until", return_value=0.0), \
                mock.patch.object(health_standards, "_github_gaps", return_value=[]):
            result, text = looked(lambda: health_standards._check_standards(self.oc, {}))
        self.assertEqual((0, 1, 0, 0), result)
        self.assertIn("ignore", text)


class OneLinePerCause(HealthBase):
    """health_report.lines gives one line for each cause with its repos and fix, and every problem counts at its own level."""

    def test_a_cause_with_a_different_why_keeps_its_own_line(self):
        found = [Problem("hooks", why, repo=name, path=f"/r/{name}", fix=f"sync /r/{name}") for name, why in (("a", "x"), ("b", "y"))]
        self.assertEqual(2, len(looked(list, found)[1].splitlines()))

    def test_one_repo_keeps_its_own_path_in_the_fix(self):
        self.assertIn("Fix: sync /r/a\n", looked(list, [Problem("hooks", "x", repo="a", path="/r/a", fix="sync /r/a")])[1])


class PathCheckout(HealthBase):
    def setUp(self):
        super().setUp()
        self.main = self.root / "main"
        self.staging = self.root / "staging"
        for checkout in (self.main, self.staging):
            (checkout / "scripts").mkdir(parents=True)
            (checkout / "scripts" / "olivercode").write_text("#!/usr/bin/env python3\n")
        (self.staging / "CLAUDE.md").write_text("rules\n")
        self.claude_md = self.root / "home" / "CLAUDE.md"
        self.claude_md.parent.mkdir()
        self.claude_md.symlink_to(self.staging / "CLAUDE.md")

    def check(self, which_path):
        with mock.patch.object(shutil, "which", return_value=which_path):
            return looked(health_topology._check_path_checkout, self.claude_md)


class ManagedHooksOnly(HealthBase):
    """Claude Code ignores ~/.claude/settings.json hooks when managed settings set allowManagedHooksOnly."""

    def managed(self, content=None):
        path = self.root / "managed-settings.json"
        if content is not None:
            path.write_text(json.dumps(content))
        return path

    def check(self, path):
        return looked(health_standards._check_managed_hooks_only, path)


class SourceRepoTemplates(HealthBase):
    def test_the_repo_holding_the_manifest_is_not_asked_for_its_templates_and_an_adopted_repo_still_is(self):
        manifest = (REPO_ROOT / "shared" / "project-bootstrap-manifest.json").read_text(encoding="utf-8")
        source = scratch_repo(self.root / "OliverCode", files={"shared/project-bootstrap-manifest.json": manifest})
        gaps = [g for g in health_standards.file_gaps(source, REPO_ROOT) if g.requirement == "managed-files"]
        adopted = [g for g in health_standards.file_gaps(scratch_repo(self.root / "adopted"), REPO_ROOT) if g.requirement == "managed-files"]
        self.assertEqual([], gaps)
        self.assertIn("QUALITY_BASELINE.md", adopted[0].why)


class MemoryPressure(unittest.TestCase):
    """#1637: low memory and a process that holds too much are warned about by footprint, with suggested actions that nothing performs.
    Fake `top`, `sysctl` and `ps` readers stand in, so the live machine is never read and no process is signalled."""

    # pid: (parent, group, footprint, program, command). 20 is a shell that started the land 30, which runs 40.
    MACHINE = {1: (0, 1, "20M", "/sbin/launchd", "/sbin/launchd"),
               10: (1, 10, "3G", "/System/Library/CoreServices/WindowServer", "WindowServer -daemon"),
               20: (1, 20, "2G", "/bin/zsh", "/bin/zsh -l"),
               30: (20, 30, "1500M", "/usr/bin/python3", "/usr/bin/python3 /x/olivercode land w 1"),
               40: (30, 30, "1200M", "/opt/bin/helper", "/opt/bin/helper --token=hunter2"),
               50: (1, 50, "1100M", "/Applications/Editor.app/Contents/MacOS/editor", "editor --secret=hunter2"),
               60: (1, 60, "900M", "claude", "claude --resume hunter2")}

    def setUp(self):
        from lib import process_table
        self.machine = dict(self.MACHINE)
        self.level, self.swap = 2, "2048.00M"
        for patch in (
            mock.patch.object(process_table, "_ps", self.work_ps),
            mock.patch.object(health_machine, "_pid_path", lambda pid: ""),
            mock.patch("os.kill", side_effect=AssertionError("no process is ended"))
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def sysctl(self):
        return (f"kern.memorystatus_vm_pressure_level: {self.level}\nvm.swapusage: total = 3072.00M  used = {self.swap}  free = 1024.00M  (encrypted)\n"
                f"hw.memsize: {16 * 1024 ** 3}\n")

    def top(self):
        return "Processes: 7 total\n2026/11/29 10:20:46\n\nPID    MEM\n" + "".join(f"{pid}    {m[2]}\n" for pid, m in self.machine.items())

    def names(self):
        return "".join(f"{pid} 1024 {m[3]}\n" for pid, m in self.machine.items())

    def work_ps(self, *args):
        if args[-1] == "pid=,command=":
            return "".join(f"{pid} {m[4]}\n" for pid, m in self.machine.items())
        return "".join(f"{pid} {m[0]} {m[1]} S {m[3]}\n" for pid, m in self.machine.items())

    def run_check(self, top=None, ps=None):
        return looked(health_machine._check_pressure, "darwin", self.sysctl, top or self.top, ps or self.names)

    def line(self, out, start):
        [found] = [l.strip() for l in out.splitlines() if l.strip().startswith(start)]
        return found

    def test_memory_is_low_warns_naming_the_level_and_swap_with_no_secret_from_a_process_title(self):
        result, out = self.run_check()
        self.assertEqual(result, (0, 0, 0, 1))
        self.assertIn("memory is low: memory pressure warning with swap in use 2.0 GB. Largest by footprint: WindowServer (process 10) 3.0 GB", out)
        self.assertNotIn("hunter2", out)
        self.assertNotIn("[FAIL]", out)
        self.level = 4
        self.assertIn("memory pressure critical", self.run_check()[1])

    def test_a_process_in_use_by_a_running_land_is_never_told_to_quit_or_restart(self):
        _, out = self.run_check()
        rows = [l.strip() for l in out.splitlines() if l.strip().startswith("- ")]
        for row in rows[1:4]:  # what started the land, the land itself and what runs under it
            self.assertIn("in use by olivercode land, leave it running", row)
            self.assertNotRegex(row, "quit|close|restart")
        self.assertIn("quit and reopen it", rows[4])  # an unrelated app still gets the ordinary fix

    def test_when_the_work_list_cannot_be_read_nothing_is_told_to_quit(self):
        from lib import process_table
        self.machine[10] = (1, 10, "5G", *self.MACHINE[10][3:])
        with mock.patch.object(process_table, "_ps", side_effect=OSError("ps")):
            _, out = self.run_check()
        self.assertIn("unknown whether in use, leave it running", self.line(out, "- editor"))
        self.assertNotIn("quit", out)
        service = self.line(out, "- WindowServer")
        self.assertIn("unknown whether in use; restart the computer", service)
        self.assertIn("wait until any running work ends before restarting", service)

    def test_a_process_over_the_limit_at_normal_pressure_warns_with_its_fix(self):
        self.level = 1
        self.machine = {1: self.MACHINE[1], 10: (1, 10, "5G", *self.MACHINE[10][3:]), 50: (1, 50, "4500M", *self.MACHINE[50][3:])}
        result, out = self.run_check()
        self.assertEqual(result, (0, 0, 0, 2))
        self.assertIn("WindowServer (process 10) holds 5.0 GB by footprint, more than 4.0 GB. Fix: restart the computer, which also ends a heads down run, "
                      "since it is a system service. OliverCode ends no process", out)
        self.assertIn("editor (process 50) holds 4.4 GB by footprint, more than 4.0 GB. Fix: quit and reopen it", out)
        self.assertNotIn("Suggested", out)

    def test_a_restart_is_required_only_for_low_memory_full_swap_and_a_service_over_the_limit(self):  # #2157
        self.machine[10] = (1, 10, "5G", *self.MACHINE[10][3:])
        for level, swap, required in ((2, "2900.00M", True), (2, "2048.00M", False), (1, "2900.00M", False)):
            with self.subTest(level=level, swap=swap):
                self.level, self.swap = level, swap
                found = health_machine.restart_text(health_machine.memory_report("darwin", self.sysctl, self.top, self.names)[0])
                self.assertEqual(required, bool(found))
        self.level, self.swap = 2, "2900.00M"
        found = health_machine.restart_text(health_machine.memory_report("darwin", self.sysctl, self.top, self.names)[0])
        for figure in ("WindowServer (process 10)", "Stop any run first"):
            self.assertIn(figure, found)
        self.machine[10] = (1, 10, "3G", *self.MACHINE[10][3:])  # a service under the limit, and an app over it, need no restart
        self.machine[50] = (1, 50, "5G", *self.MACHINE[50][3:])
        self.assertEqual("", health_machine.restart_text(health_machine.memory_report("darwin", self.sysctl, self.top, self.names)[0]))


class StaleWorktreeHook(HealthBase):
    """#902: a worktree branched before main removed a gate still runs that gate, so its hook is named as stale."""

    def setUp(self):
        super().setUp()
        self.repo = scratch_repo(self.root / "app", branch="main")
        (self.repo / "core" / "hooks" / "gates").mkdir(parents=True)
        (self.repo / "core" / "hooks" / "gates" / "duplicate.sh").write_text("# Duplicate text gate\n")
        (self.repo / "core" / "templates" / "project").mkdir(parents=True)
        (self.repo / "core" / "templates" / "project" / "pre-commit").write_text("#!/bin/bash\n")
        (self.repo / ".githooks").mkdir()
        os.symlink("../core/templates/project/pre-commit", self.repo / ".githooks" / "pre-commit")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "Base (#1)")
        self.wt = self.root / "app-1"
        git(self.repo, "worktree", "add", "-q", str(self.wt), "-b", "story/1")
        git(self.repo, "rm", "-q", "core/hooks/gates/duplicate.sh")  # main drops the gate, as #619 did
        git(self.repo, "commit", "-qm", "Drop the duplicate gate (#619)")
        git(self.repo, "update-ref", "refs/remotes/origin/main", "HEAD")


class WeakenedCommitGate(HealthBase):
    """#1753: a commit hook that is deleted, edited, or left different by a checkout behind origin/main fails health."""

    def setUp(self):
        super().setUp()
        self.repo = scratch_repo(self.root / "app", branch="main")
        hooks = self.repo / ".githooks"
        hooks.mkdir()
        for name in health_standards.COMMIT_HOOKS:
            (hooks / name).write_text(f"#!/bin/sh\n# {name} gate\n")
            (hooks / name).chmod(0o755)
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "Hooks (#1)")
        git(self.repo, "update-ref", "refs/remotes/origin/main", "HEAD")

    def drift(self, **kwargs):
        return " ".join(health_standards.hook_drift(self.repo, **kwargs))

    def stronger(self):
        (self.repo / ".githooks" / "commit-msg").write_text("#!/bin/sh\n# stronger gate\n")
        git(self.repo, "commit", "-qam", "Stronger commit gate (#2)")

    def test_an_uncommitted_edit_to_a_hook_differs_from_main(self):
        (self.repo / ".githooks" / "pre-push").write_text("#!/bin/sh\nexit 0\n")
        self.assertIn("pre-push differs from origin/main", self.drift())


class Transcripts(HealthBase):
    """Local chat transcripts written after SET_AT, for the checks that read them."""

    SET_AT = 1_700_000_000  # before any file this test writes

    def setUp(self):
        super().setUp()
        self.claude = self.root / ".claude"
        self.claude.mkdir()
        self.set_window(250000)
        home = self.root / "oc-home"
        home.mkdir()
        self.record = home / health_chat.AUTO_COMPACT_RECORD
        self.record.write_text(json.dumps({"window": 250000, "at": self.SET_AT}))
        for patch in (mock.patch.dict(os.environ, {**clean_compact_env(), "OLIVERCODE_HOME": str(home)}, clear=True),
                      mock.patch.object(health_chat, "MANAGED_SETTINGS", self.root / "managed.json")):
            patch.start()
            self.addCleanup(patch.stop)

    def set_window(self, window):
        (self.claude / "settings.json").write_text(json.dumps({"autoCompactWindow": window}))

    def row(self, **row):
        stamp = datetime.fromtimestamp(self.SET_AT + 60, timezone.utc).isoformat().replace("+00:00", "Z")
        return {"timestamp": stamp, **row}

    def reply(self, tokens, mid="m1", **row):
        usage = {"input_tokens": 10, "cache_read_input_tokens": tokens - 30, "cache_creation_input_tokens": 20, "output_tokens": 999_999}
        return self.row(type="assistant", message={"id": mid, "usage": usage, "content": "secret chat text"}, **row)

    def summary(self, tokens, trigger="auto", uuid="u1", **row):
        return self.row(type="system", subtype="compact_boundary", uuid=uuid, compactMetadata={"preTokens": tokens, "trigger": trigger}, **row)

    def chat(self, name, *rows):
        path = self.claude / "projects" / "repo" / f"{name}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(json.dumps(r) + "\n" for r in rows) + "not json \"usage\"\n")


class AutoCompact(Transcripts):
    """After install set the window, health counts the chats summarized and the ones that grew past 300,000 tokens unsummarized (#1749, #1758)."""

    def check(self):
        return looked(health_chat._check_auto_compact, self.claude)

    def test_each_chat_past_the_limit_with_no_summary_is_counted_in_one_warning(self):
        now = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        stale = (datetime.now(timezone.utc) - timedelta(days=2)).isoformat().replace("+00:00", "Z")
        self.chat("old", self.summary(117_000, uuid="o", timestamp=now))  # a running chat at the old limit
        self.chat("near", self.summary(167_000, uuid="n", timestamp=now))
        self.chat("day", self.summary(117_000, uuid="d2", timestamp=stale))  # older than a day
        self.chat("a", self.reply(260_000, "a"), self.reply(310_000, "a2"))
        self.chat("b", self.summary(960_000, uuid="b"))  # summarized far past the window, so it has a summary
        self.chat("c", self.summary(310_000, uuid="d"))  # a marker alone is no call past the window
        self.chat("asked", self.summary(120_000, trigger="manual", uuid="c"))
        self.chat("side", self.reply(400_000, "s", isSidechain=True))
        self.chat("headless", self.reply(400_000, "h", entrypoint="sdk-cli"))
        self.chat("repo/subagents/agent", self.reply(400_000, "g"))
        result, out = self.check()
        self.assertEqual((1, 0, 0, 2), result)
        self.assertIn("[WARN] 1 chat(s) passed 300,000 tokens", out)
        self.assertIn("[WARN] 1 chat(s) were summarized automatically in the last day, the smallest at 117,000 tokens", out)
        self.assertIn("Quit and reopen Claude: /clear keeps the old limit", out)
        self.assertIn("[OK] 2 chat(s) summarized automatically", out)


class ChatStart(Transcripts):
    """Health reports the median tokens a recent chat starts at, warns past 40% of the compact point and names the tool servers, and
    counts a summary within a chat's first calls (#1756)."""

    def check(self):
        return looked(health_chat._check_chat_start, self.claude, self.SET_AT - 1)


class TempFolder(HealthBase):
    """The temp-folder health line counts entries and bytes against their limits and gives each folder its own line (#1638)."""

    def test_over_the_entry_or_byte_limit_warns_with_the_fix_and_under_it_passes(self):
        for n in range(3):
            (self.root / f"oc-run-{n}-x").write_text("x")
        with mock.patch.object(run_scope, "TEMP_ENTRIES", 2):
            over, out = looked(health._check_temp_folder, str(self.root))
        self.assertEqual((0, 0, 0, 1), over)
        self.assertIn("maintain --fix", out)
        self.assertEqual((1, 0, 0, 0), looked(health._check_temp_folder, str(self.root))[0])
        with mock.patch.object(run_scope, "TEMP_BYTES", 1):
            self.assertEqual((0, 0, 0, 1), looked(health._check_temp_folder, str(self.root))[0])


class TestMemoryAndVersion(unittest.TestCase):
    def setUp(self):
        self.home = temp_dir(self)
        patcher = mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(self.home), "OLIVERCODE_FAILURE_LOG": str(self.home / "failures.log")})
        patcher.start()
        self.addCleanup(patcher.stop)

    def make(self, text):
        root = temp_dir(self)
        (root / ".claude-optimization" / "memory").mkdir(parents=True)
        (root / ".claude-optimization" / "memory" / "MEMORY.md").write_text(text)
        return root

    def test_memory_over_budget_fails_and_names_the_largest_file(self):
        root = self.make("word " * 5001)
        out = looked(health_chat._check_memory, root)
        self.assertEqual(out[0][1], 1)
        self.assertIn("MEMORY.md (5001)", out[1])

    def test_a_stale_path_is_listed_and_nothing_is_deleted(self):
        root = self.make("See `" + "scripts/" + "gone.py` for details.")
        (root / "scripts").mkdir()
        (root / "scripts" / "here.py").write_text("")
        result, text = looked(health_chat._check_memory, root)
        self.assertIn("scripts/gone.py", text)
        self.assertEqual(result[3], 1)
        self.assertTrue((root / ".claude-optimization" / "memory" / "MEMORY.md").exists())


class StateLimits(unittest.TestCase):
    def test_a_log_over_its_own_cap_and_an_unreadable_owner_file_are_named_and_nothing_moves(self):
        home = temp_dir(self)
        (home / "logs").mkdir()
        (home / "logs" / "drain.log").write_text("x" * 101)
        (home / "run-log.jsonl").write_text("x" * 101)  # 32 times the cap, so within its own
        (home / "fleet").mkdir()
        (home / "fleet" / "repo-profiles.json").write_text("not json")
        wanted = {"stateEntries": None, "stateBytes": None, "stateLogBytes": 100}
        with mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(home)}):
            state = health._check_state_folder(home, wanted)[0]
            owner = health._check_owner_files()[0]
        self.assertIn("over its own cap: logs/drain.log", state.text)
        self.assertNotIn("run-log", state.text)
        self.assertIn("repo-profiles.json cannot be read", owner.text)
        self.assertEqual("not json", (home / "fleet" / "repo-profiles.json").read_text())


class InstallSettings(HealthBase):
    def run_check(self, branch, engine=None):
        with mock.patch.object(health, "is_maintainer", return_value=bool(engine)), \
                mock.patch.object(health.gitfiles, "out", return_value=branch + "\n"), \
                mock.patch.object(health, "_canary_landing", return_value=[row("OK", "this computer can land")]), \
                mock.patch.object(health, "_check_maintainer", side_effect=lambda landing: landing):
            return looked(health._check_install_settings)


class UndeclaredKind(HealthBase):
    def repo_of(self, name, *tracked):
        repo = self.root / name
        scratch_repo(repo)
        for rel in tracked:
            path = repo / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("x")
        git(repo, "add", "-A")
        git(repo, "commit", "-m", "x", "--quiet")
        return repo

    def test_a_mostly_skill_or_document_repo_with_no_declared_kind_is_named_and_changes_nothing(self):  # #2948
        skills_repo = self.repo_of("skills-repo", "skills/a/SKILL.md", "skills/b/SKILL.md", "skills/c/SKILL.md", "README.md")
        before = (skills_repo / "skills" / "a" / "SKILL.md").read_bytes()
        out = looked(health._check_undeclared_kind, [("skills-repo", skills_repo)])[1]
        self.assertIn("skills-repo looks like a skills repo", out)
        self.assertIn("kind not declared", out)
        self.assertIn('"kind": "skills"', out)
        self.assertEqual(before, (skills_repo / "skills" / "a" / "SKILL.md").read_bytes())  # nothing changed

        files_repo = self.repo_of("files-repo", "one.md", "two.md", "three.md", "code.py")
        out = looked(health._check_undeclared_kind, [("files-repo", files_repo)])[1]
        self.assertIn("files-repo looks like a files repo", out)
        self.assertIn('"kind": "files"', out)

        (files_repo / ".olivercode").mkdir()
        (files_repo / ".olivercode" / "policy.json").write_text(json.dumps({"kind": "files"}))
        code_repo = self.repo_of("code-repo", "a.py", "b.py", "c.py", "README.md")
        # A declared kind and a repo that looks like code are each passed over with no line naming it.
        for label, repo in (("files-repo", files_repo), ("code-repo", code_repo)):
            result, out = looked(health._check_undeclared_kind, [(label, repo)])
            self.assertNotIn(label, out)
            self.assertEqual((1, 0, 0, 0), result)
        self.assertEqual((0, 0, 0, 0), looked(health._check_undeclared_kind, [])[0])


class BudgetLine(ScratchHome):
    def health(self, within, text):
        still = ("_check_remotes_resolve", "_check_branch_rules","_check_long_claude", "_check_pressure", "_check_temp_folder", "_check_sleep", "_check_gh_version")  # live machine readings
        with mock.patch.object(cmd_health, "_claude_dir", lambda: self.home / ".claude"), \
                mock.patch.object(context_budget, "report", return_value=(within, text)), \
                mock.patch.multiple(cmd_health, **{name: mock.Mock(return_value=[]) for name in still}):
            return quiet(cmd_health.command_health)[1]

    def test_an_over_budget_report_fails_and_names_the_largest_files(self):
        over = (f"Over budget: a session loads 500 words, 50 past the recorded 450. Largest files:\n"
                f"   300 words  {self.home}/VOICE.md\n"
                f"Trim the growth, or raise the record in {self.home}/context-words.json with the reason on the story.")
        out = self.health(False, over)
        self.assertIn("Over budget", out)
        self.assertIn(f"{self.home}/VOICE.md", out)


class SilenceUnlessTheOwnerDecides(unittest.TestCase):
    """print_report prints only a failure the owner must settle, for an included repo or the machine."""

    def report(self, *rows):
        with mock.patch("lib.local_config.included_repos", return_value=["mine"]):
            return quiet(print_report, [("Repos", list(rows))])

    def test_a_healthy_run_prints_nothing_and_exits_0(self):
        self.assertEqual((0, ""), self.report(row("OK", "all good"), row("WARN", "mind this"), Problem("", "ok", level="OK", repo="mine")))
        code, out = self.report(Problem(local_config.OC_ROOT.name, "broken", level="FAIL"))  # the engine's own row shows though "mine" is the only included repo
        self.assertEqual(1, code)
        self.assertIn("broken", out)


class PlacementDrift(ScratchHome):
    def setUp(self):
        super().setUp()
        self.skills = self.home / ".claude" / "skills"
        self.add_skill("alpha")
        self.add_skill("beta")

    def drift(self):
        return looked(cmd_health._check_placement_drift, self.oc)

    def link(self, name, target=None):
        self.skills.mkdir(parents=True, exist_ok=True)
        (self.skills / name).symlink_to(target or self.oc / "skills" / name)
    def test_every_skill_linked_here_is_clean_and_a_missing_one_fails_naming_it(self):
        self.link("alpha")
        self.link("beta")
        counts, out = self.drift()
        self.assertEqual((1, 0, 0, 0), counts)
        self.assertIn("all 2 OliverCode skills correctly symlinked", out)
        (self.skills / "beta").unlink()
        counts, out = self.drift()
        self.assertEqual((0, 1, 0, 0), counts)
        self.assertIn("not symlinked at ~/.claude/skills/: beta", out)
