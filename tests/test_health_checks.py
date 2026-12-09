"""Tests for scripts/lib/health_checks.py and the four modules it splits into (health_chat, health_machine, health_standards, health_topology): the checks `olivercode health` tallies.

Every check returns (passed, failed, skipped). A check that reads outside this repo must
degrade to a skip when that context is missing, and must fail only on a real problem.
"""

import json
import os
import shutil
import subprocess
import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from _support import clean_compact_env, gh_auth_answer, git, load_script, scratch_repo, quiet, temp_dir

health = load_script("scripts/lib/health_checks.py", "health_checks")
from lib import backlog_setup, cmd_fleet, cmd_repo, gh_budget, health_chat, health_machine, health_standards, health_topology, run_scope  # noqa: E402
from lib import placement  # noqa: E402
from lib.limits import LIMITS_FILE  # noqa: E402

# The install advice is per platform (lib/cli.py PYTHON_FIX): Homebrew on macOS, apt on Linux.
FIX_COMMAND = "brew install python@" if sys.platform == "darwin" else "apt install python"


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
        return quiet(health._check_vault_skill_links, self.skills)[0]

    def test_a_missing_folder_or_missing_link_dir_warns(self):
        self.assertEqual((0, 0, 0, 1), self.check())
        self.skill("alpha")
        self.assertEqual((0, 0, 0, 1), self.check())

    def test_linked_skills_pass_including_one_nested_in_a_family_folder(self):
        self.linked.mkdir(parents=True)
        for folder in (self.skill("alpha"), self.skill("family/beta")):
            (self.linked / folder.name).symlink_to(folder)
        (self.skills / "docs" / "guide").mkdir(parents=True)
        (self.skills / "docs" / "guide" / "SKILL.md").write_text("not a skill")
        self.assertEqual((2, 0, 0), self.check())

    def test_an_unlinked_a_broken_and_a_misdirected_skill_each_fail(self):
        self.linked.mkdir(parents=True)
        self.skill("unlinked")
        broken = self.skill("broken")
        (self.linked / "broken").symlink_to(self.root / "nowhere")
        misdirected = self.skill("misdirected")
        (self.linked / "misdirected").symlink_to(broken)
        self.skill("folder")
        (self.linked / "folder").mkdir()
        self.assertEqual((0, 4, 0), self.check())


class RemotesResolve(HealthBase):
    def repo(self, name, origin=None):
        path = self.root / name
        scratch_repo(path)
        if origin:
            git(path, "remote", "add", "origin", origin)
        return path

    def check(self, repos, ls_remote_stderr=None, ls_remote_code=0, signed_in=True):
        real_run = subprocess.run

        def fake_run(cmd, *args, **kwargs):
            if cmd[:2] == ["gh", "auth"]:
                return subprocess.CompletedProcess(cmd, 0 if signed_in else 1, stdout="", stderr="")
            if "ls-remote" in cmd and ls_remote_stderr is not None:
                return subprocess.CompletedProcess(cmd, ls_remote_code, stdout="", stderr=ls_remote_stderr)
            return real_run(cmd, *args, **kwargs)

        with mock.patch.object(subprocess, "run", fake_run):
            return quiet(health_topology._check_remotes_resolve, repos)[0]

    def test_a_reachable_remote_passes(self):
        bare = self.root / "remote.git"
        scratch_repo(bare, bare=True)
        work = self.repo("work", origin=str(bare))
        (work / "f").write_text("x")
        git(work, "add", "f")
        git(work, "commit", "-qm", "x")
        git(work, "push", "-q", "origin", "HEAD:main")
        self.assertEqual((1, 0, 0, 0), self.check([("work", work)]))

    def test_two_repos_with_one_name_are_each_probed(self):
        first, second = self.repo("one", origin="https://example.invalid/a.git"), self.repo("two", origin="https://example.invalid/b.git")
        seen = []
        real_run = subprocess.run

        def fake_run(cmd, *args, **kwargs):
            if "ls-remote" in cmd:
                seen.append(cmd[-1])
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
            return real_run(cmd, *args, **kwargs)

        with mock.patch.object(subprocess, "run", fake_run):
            result = quiet(health_topology._check_remotes_resolve, [("same", first), ("same", second)])[0]
        self.assertEqual((2, 0, 0, 0), result)
        self.assertEqual(["https://example.invalid/a.git", "https://example.invalid/b.git"], sorted(seen))

    def test_a_denied_remote_fails(self):
        work = self.repo("work", origin="https://example.invalid/gone.git")
        # The two messages hosts actually send: GitHub over ssh, and git itself over https.
        self.assertEqual((0, 1, 0, 0), self.check([("work", work)], "ERROR: Repository not found.", 128))
        self.assertEqual((0, 0, 0, 1), self.check([("work", work)], "ERROR: Repository not found.", 128, signed_in=False))
        self.assertEqual(
            (0, 1, 0, 0),
            self.check([("work", work)], "fatal: repository 'https://example.invalid/gone.git/' not found", 128),
        )

    def test_a_network_error_and_an_unknown_error_only_warn(self):
        work = self.repo("work", origin="https://example.invalid/x.git")
        self.assertEqual((0, 0, 0, 1), self.check([("work", work)], "Could not resolve host: example.invalid", 128))
        self.assertEqual((0, 0, 0, 1), self.check([("work", work)], "fatal: something odd", 128))

    def test_a_local_only_repo_warns_and_a_non_repo_is_ignored(self):
        local = self.repo("local")
        plain = self.root / "plain"
        plain.mkdir()
        self.assertEqual((0, 0, 0, 1), self.check([("local", local), ("plain", plain)]))

    def test_nothing_to_check_skips_once(self):
        self.assertEqual((0, 0, 0, 1), self.check([]))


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
            return quiet(health_topology._check_oversized_tracked, repos)

    def test_a_tracked_file_over_the_limit_fails_its_repo(self):
        big = self.repo("big", {"small.txt": 10, "huge.bin": 101})
        ok = self.repo("ok", {"small.txt": 100})
        (result, out) = self.check([("big", big), ("ok", ok)])
        self.assertEqual((1, 1, 0, 0), result)
        self.assertIn("big: huge.bin", out)

    def test_an_untracked_large_file_is_ignored(self):
        path = self.repo("repo", {"small.txt": 10})
        (path / "untracked.bin").write_bytes(b"x" * 500)
        self.assertEqual((1, 0, 0, 0), self.check([("repo", path)])[0])

    def test_no_git_repo_skips_once(self):
        plain = self.root / "plain"
        plain.mkdir()
        self.assertEqual((0, 0, 0, 1), self.check([("plain", plain)])[0])

    def test_unreadable_files_skip_their_repo_once_and_each_warns(self):
        path = self.repo("repo", {"a.txt": 10, "b.txt": 10, "c.txt": 10})
        real_stat = Path.stat

        def stat(p, *args, **kwargs):
            if p.name in ("a.txt", "b.txt", "c.txt"):
                raise OSError("unreadable")
            return real_stat(p, *args, **kwargs)

        with mock.patch.object(Path, "stat", stat):
            (result, out) = self.check([("repo", path)])
        self.assertEqual((0, 0, 0, 1), result)
        for rel in ("a.txt", "b.txt", "c.txt"):
            self.assertIn(f"cannot stat {rel}", out)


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

    def test_a_matching_board_and_a_deleted_branch_have_no_gap(self):
        self.assertEqual(self.run_checks()[0], [])

    def test_a_hold_or_a_failed_read_skips_both_checks_and_makes_no_further_gh_read(self):
        cases = {
            "held": {"stop": "GitHub is on a rate-limit hold"},
            "failed read": {"board_error": SystemExit("gh project field-list failed: no scope")},
            "rate limit": {"board_error": SystemExit("gh project field-list failed: API rate limit exceeded")},
        }
        for name, case in cases.items():
            with self.subTest(name), mock.patch.object(gh_budget, "note_limit") as note:
                gaps, run, read = self.run_checks(**case)
                self.assertEqual([gap.requirement for gap in gaps], ["board", "delete-on-merge"])
                self.assertTrue(all(gap.warn for gap in gaps))
                self.assertFalse([c for c in run.call_args_list if c.args[0][0] == "gh"])
                self.assertEqual(read.call_count, 0 if name == "held" else 1)
                self.assertEqual(note.call_count, 1 if name == "rate limit" else 0)  # a limit holds later GitHub calls too (#1886)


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

    def check(self, stopped=None, held=False):
        """(result, printed text, the stopped_hook mock, the repo_visibility mock) of the standards check, with GitHub on hold when `held`."""
        with mock.patch.object(health_standards, "install_linked", return_value=True), \
                mock.patch.object(health_standards, "file_gaps", return_value=[self.gap]), \
                mock.patch.object(cmd_fleet, "_repos_under_root", return_value=[self.repo]), \
                mock.patch.object(health_standards, "stopped_hook", return_value=stopped) as hook, \
                mock.patch.object(gh_budget, "blocked_until", return_value=1e12 if held else 0.0), \
                mock.patch.object(cmd_repo, "repo_visibility", return_value=("private", "")) as visibility:
            result, text = quiet(health_standards._check_standards, self.oc, {})
        return result, text, hook, visibility

    def test_a_repo_whose_only_gaps_are_excepted_passes_and_an_unexcepted_one_fails(self):
        contract = self.repo / "docs" / "repo-structure-contract.md"
        for excepted, expected in ((True, (1, 0)), (False, (0, 1))):
            with self.subTest(excepted=excepted):
                contract.write_text("## Contract exceptions\n- ignore: generated build folder. Expires 2099-01-01\n" if excepted else "")
                result, text, _, _ = self.check()
                self.assertEqual(expected, result[:2])
                self.assertEqual(excepted, "[EXCEPTION] adopted: ignore" in text)

    def test_a_held_run_reads_the_repo_as_public_with_no_github_call(self):
        for held in (True, False):
            with self.subTest(held=held):
                _, _, hook, visibility = self.check(stopped="pre-commit differs from origin/main", held=held)
                self.assertEqual(0 if held else 1, visibility.call_count)
                self.assertEqual([False] if held else [False, True], [call.args[2] for call in hook.call_args_list])


class FolderBytes(HealthBase):
    def test_a_file_that_vanishes_before_its_size_is_read_is_skipped(self):
        (self.root / "kept.txt").write_bytes(b"x" * 7)
        (self.root / "gone.tmp").write_bytes(b"y" * 5)
        real = os.path.getsize

        def vanished(path):
            if path.endswith("gone.tmp"):
                raise FileNotFoundError(path)
            return real(path)

        with mock.patch.object(os.path, "getsize", side_effect=vanished):
            self.assertEqual(7, health.folder_bytes(self.root))


class PythonVersion(unittest.TestCase):
    def check(self, version):
        with mock.patch.object(shutil, "which", return_value="/x/python3"), \
                mock.patch.object(health_topology, "python_version", return_value=version):
            return quiet(health_topology._check_python)

    def test_an_old_python_fails_naming_found_minimum_and_fix(self):
        (result, out) = self.check((3, 9))
        self.assertEqual(result, (0, 1, 0))
        self.assertIn("3.9", out)
        self.assertIn(f"{health_topology.MIN_PYTHON[0]}.{health_topology.MIN_PYTHON[1]}", out)
        self.assertIn(FIX_COMMAND, out)

    def test_a_missing_python_fails(self):
        with mock.patch.object(shutil, "which", return_value=None):
            result, out = quiet(health_topology._check_python)
        self.assertEqual(result, (0, 1, 0))
        self.assertIn(FIX_COMMAND, out)


class LauncherLink(HealthBase):
    oc = Path("/oc")

    def test_no_launcher_is_not_checked(self):
        self.assertEqual(quiet(health_topology._check_launcher, self.oc, self.root / "olivercode")[0], (0, 0, 0))

    def test_a_link_to_a_missing_folder_fails_with_the_repair(self):
        link = self.root / "olivercode"
        link.symlink_to(self.root / "gone" / "scripts" / "olivercode")
        result, out = quiet(health_topology._check_launcher, self.oc, link)
        self.assertEqual(result, (0, 1, 0))
        self.assertIn(str(self.root / "gone"), out)
        self.assertIn(f"ln -sf /oc/scripts/olivercode {link}", out)

    def test_a_live_link_passes(self):
        real = self.root / "real"
        real.write_text("#!/bin/sh\n")
        link = self.root / "olivercode"
        link.symlink_to(real)
        self.assertEqual(quiet(health_topology._check_launcher, self.oc, link)[0], (1, 0, 0))

    def test_a_wrapper_naming_a_spaced_project_folder_or_a_missing_launcher_fails_naming_it(self):
        wrappers = (
            (f'#!/bin/bash\nPROJECT="{self.root}/Old Vault/OliverCode"\nexec python3 "$PROJECT/scripts/olivercode" "$@"\n', "Old Vault/OliverCode"),
            (f"#!/bin/sh\nexec python3 {self.root}/old/scripts/olivercode \"$@\"\n", "old/scripts/olivercode"),
        )
        for text, named in wrappers:
            wrapper = self.root / "olivercode"
            wrapper.write_text(text)
            result, out = quiet(health_topology._check_launcher, self.oc, wrapper)
            self.assertEqual(result, (0, 1, 0))
            self.assertIn(named, out)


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
            return quiet(health_topology._check_path_checkout, self.claude_md)

    def test_path_on_another_checkout_fails_naming_both(self):
        result, out = self.check(str(self.main / "scripts" / "olivercode"))
        self.assertEqual(result, (0, 1, 0))
        self.assertIn(str(self.main), out)
        self.assertIn(str(self.staging), out)
        self.assertIn("PATH", out)

    def test_a_symlink_on_path_passes_to_the_linked_checkout_and_fails_to_another(self):
        launcher = self.root / "bin" / "olivercode"
        launcher.parent.mkdir()
        for checkout, expected in ((self.staging, (1, 0, 0)), (self.main, (0, 1, 0))):
            launcher.unlink(missing_ok=True)
            launcher.symlink_to(checkout / "scripts" / "olivercode")
            self.assertEqual(self.check(str(launcher))[0], expected)

    def test_no_olivercode_on_path_is_skipped(self):
        self.assertEqual(self.check(None)[0], (0, 0, 0))

    def test_no_claude_md_link_is_skipped(self):
        self.claude_md.unlink()
        self.claude_md.write_text("rules\n")
        self.assertEqual(self.check(str(self.main / "scripts" / "olivercode"))[0], (0, 0, 0))


class GhAuth(unittest.TestCase):
    """`olivercode health` names a signed-out gh. A fake runner stands in for `gh auth status`, so no live call is made."""

    @staticmethod
    def fake(code, scopes="'project', 'repo'"):
        return lambda: gh_auth_answer(code, scopes)

    def test_a_token_without_the_repo_or_project_scope_fails_one_line_naming_both_and_the_refresh(self):
        for scopes in ("'repo'", "'project'"):
            with self.subTest(scopes):
                result, out = quiet(health_topology._check_gh_auth, self.fake(0, scopes))
                self.assertEqual(result, (0, 1, 0))
                self.assertEqual(1, out.count("[FAIL]"))
                self.assertIn("repo and project", out)
                self.assertIn("gh auth refresh -s project,repo", out)

    def test_a_signed_out_gh_warns_and_names_the_fix(self):
        result, out = quiet(health_topology._check_gh_auth, self.fake(1))
        self.assertEqual(result, (0, 0, 0, 1))
        self.assertIn("[WARN]", out)
        self.assertIn("gh auth login", out)

    def test_a_missing_gh_is_a_skip(self):
        def missing():
            raise FileNotFoundError("gh")
        self.assertEqual(quiet(health_topology._check_gh_auth, missing)[0], (0, 0, 0, 1))


class ManagedHooksOnly(HealthBase):
    """Claude Code ignores ~/.claude/settings.json hooks when managed settings set allowManagedHooksOnly."""

    def managed(self, content=None):
        path = self.root / "managed-settings.json"
        if content is not None:
            path.write_text(json.dumps(content))
        return path

    def check(self, path):
        return quiet(health_standards._check_managed_hooks_only, path)

    def test_the_lock_warns_unless_managed_settings_carry_the_hooks_and_no_file_says_nothing(self):
        result, text = self.check(self.managed())
        self.assertEqual(((0, 0, 0), ""), (result, text))
        result, text = self.check(self.managed({"theme": "dark"}))
        self.assertEqual(((0, 0, 0), ""), (result, text))
        result, text = self.check(self.managed({"allowManagedHooksOnly": True}))
        self.assertEqual((0, 0, 0, 1), result)
        self.assertIn("[WARN]", text)
        self.assertIn("ignores", text)
        self.assertIn("managed settings", text)
        carried = {"allowManagedHooksOnly": True, "hooks": health_standards._claude_settings.merge({}, health_standards._claude_settings.HOOKS_DIR)["hooks"]}
        result, text = self.check(self.managed(carried))
        self.assertEqual(((1, 0, 0)), result)


class SleepSettings(unittest.TestCase):
    """The Keep the machine awake section of docs/SETUP.md: `olivercode health` names a sleep that would stop work. A fake runner stands in for `pmset -g`, so the live machine is never read."""

    UNSAFE = " sleep                1 (sleep prevented by powerd)\n displaysleep         5\n"

    def test_a_sleep_that_would_stop_work_warns_with_the_fix(self):
        result, out = quiet(health_machine._check_sleep, lambda: self.UNSAFE, "darwin")
        self.assertEqual(result, (0, 0, 0, 1))
        self.assertIn("[WARN]", out)
        self.assertIn("caffeinate -dimsu", out)
        self.assertIn("System Settings", out)


class LongRunningClaude(unittest.TestCase):
    """#1618: health reports this user's claude processes that have run for a day or more, with memory. A fake ps runner stands in
    for the live process list, and nothing is ended or archived."""

    PS = (" 101  2-03:14:55  me  307200  /usr/local/bin/claude\n"
          " 102  01:02:03  me  51200  /usr/local/bin/claude\n"
          " 103  4-00:00:01  other  409600  /usr/local/bin/claude\n"
          " 104  5-00:00:00  me  819200  /usr/bin/ffmpeg\n")
    TOP = "PID    MEM\n101    300M\n102    50M\n"

    def setUp(self):
        patch = mock.patch.object(health_machine, "_top_text", lambda: self.TOP)  # no test reads the live machine
        patch.start()
        self.addCleanup(patch.stop)

    def test_processes_for_a_day_warn_with_count_memory_and_each_process(self):
        result, out = quiet(health_machine._check_long_claude, lambda: self.PS, "me")
        self.assertEqual(result, (0, 0, 0, 1))
        self.assertIn("[WARN] 1 Claude process(es)", out)
        self.assertIn("using 300 MB in total", out)
        self.assertIn("process 101 has run 2-03:14:55, using 300 MB", out)
        self.assertNotIn("process 102", out)
        self.assertNotIn("process 103", out)
        self.assertNotIn("process 104", out)
        self.assertIn("Archive finished threads in the app", out)
        self.assertNotIn("[FAIL]", out)

    def test_a_failed_footprint_read_gives_resident_sizes_and_says_so(self):
        def broken():
            raise subprocess.TimeoutExpired("top", 30)
        for top in (broken, lambda: "no rows\n", lambda: "PID    MEM\n999    1G\n"):
            result, out = quiet(health_machine._check_long_claude, lambda: self.PS, "me", top)
            self.assertEqual(result, (0, 0, 0, 1))
            self.assertIn("using 300 MB in total", out)
            self.assertIn("resident sizes, which leave out compressed and swapped memory, because the footprint read failed", out)

    def test_a_process_list_that_fails_or_is_missing_warns_once_and_adds_no_failure(self):
        for error in (subprocess.CalledProcessError(1, "ps"), FileNotFoundError("ps")):
            with self.subTest(error=error):
                result, out = quiet(health_machine._check_long_claude, mock.Mock(side_effect=error), "me")
                self.assertEqual(result, (0, 0, 0, 1))
                self.assertEqual(out.count("[WARN]"), 1)
                self.assertNotIn("[FAIL]", out)


def _failing():
    raise subprocess.CalledProcessError(1, "reader")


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
        from lib import session_reap
        self.machine = dict(self.MACHINE)
        self.level, self.swap = 2, "2048.00M"
        for patch in (mock.patch.object(session_reap, "_ps", self.work_ps), mock.patch.object(health_machine, "_pid_path", lambda pid: ""),
                      mock.patch("os.kill", side_effect=AssertionError("no process is ended"))):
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
        return quiet(health_machine._check_pressure, "darwin", self.sysctl, top or self.top, ps or self.names)

    def line(self, out, start):
        [found] = [l.strip() for l in out.splitlines() if l.strip().startswith(start)]
        return found

    def test_low_memory_names_the_level_the_swap_and_the_five_largest_on_one_line(self):
        result, out = self.run_check()
        self.assertEqual(result, (0, 0, 0, 1))
        self.assertIn("[WARN] memory is low: memory pressure warning with swap in use 2.0 GB. Largest by footprint: WindowServer (process 10) 3.0 GB, "
                      "zsh (process 20) 2.0 GB, python3 (process 30) 1.5 GB, helper (process 40) 1.2 GB, editor (process 50) 1.1 GB\n", out)
        self.assertNotIn("process 60", out)
        self.assertNotIn("hunter2", out)
        self.assertNotIn("[FAIL]", out)
        self.level = 4
        self.assertIn("memory pressure critical", self.run_check()[1])

    def test_suggestions_are_largest_first_and_work_in_progress_is_not_closed(self):
        _, out = self.run_check()
        self.assertIn("OliverCode performs none of them", out)
        rows = [l.strip() for l in out.splitlines() if l.strip().startswith("- ")]
        self.assertEqual(["WindowServer", "zsh", "python3", "helper", "editor"], [r.split()[1] for r in rows])
        self.assertEqual("- WindowServer (process 10) holds up to 3.0 GB: restart the computer, which also ends a heads down run. How much memory a "
                         "restart returns is unknown. Wait until that work ends before restarting", rows[0])
        for row in rows[1:4]:  # what started the land, the land itself and what runs under it
            self.assertIn("in use by olivercode land, leave it running", row)
            self.assertNotRegex(row, "quit|close|restart")
        self.assertEqual("- editor (process 50) holds up to 1.1 GB: quit and reopen it", rows[4])

    def test_an_unreadable_work_list_advises_no_quit_and_a_restart_waits(self):
        from lib import session_reap
        self.machine[10] = (1, 10, "5G", *self.MACHINE[10][3:])
        with mock.patch.object(session_reap, "_ps", side_effect=OSError("ps")):
            _, out = self.run_check()
        self.assertIn("unknown whether in use, leave it running", self.line(out, "- editor"))
        self.assertNotIn("quit", out)
        self.assertIn("wait until any running work ends before restarting", self.line(out, "[WARN] WindowServer"))
        service = self.line(out, "- WindowServer")
        self.assertIn("unknown whether in use; restart the computer", service)
        self.assertIn("How much memory a restart returns is unknown", service)
        self.assertIn("wait until any running work ends before restarting", service)
        _, out = self.run_check(ps=_failing)
        self.assertIn("unknown whether in use", out)
        self.assertNotIn("quit", out)

    def test_one_process_over_the_limit_warns_at_normal_pressure_with_its_fix(self):
        self.level = 1
        self.machine = {1: self.MACHINE[1], 10: (1, 10, "5G", *self.MACHINE[10][3:]), 50: (1, 50, "4500M", *self.MACHINE[50][3:]),
                        70: (1, 70, "4096M", "/opt/bin/exact", "exact")}
        result, out = self.run_check()
        self.assertEqual(result, (0, 0, 0, 2))
        self.assertIn("WindowServer (process 10) holds 5.0 GB by footprint, more than 4.0 GB. Fix: restart the computer, which also ends a heads down run, "
                      "since it is a system service. OliverCode ends no process", out)
        self.assertIn("editor (process 50) holds 4.4 GB by footprint, more than 4.0 GB. Fix: quit and reopen it", out)
        self.assertNotIn("process 70", out)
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
        for figure in ("WindowServer (process 10)", "5.0 GB", "2.8 GB", "Stop any run first"):
            self.assertIn(figure, found)
        self.machine[10] = (1, 10, "3G", *self.MACHINE[10][3:])  # a service under the limit, and an app over it, need no restart
        self.machine[50] = (1, 50, "5G", *self.MACHINE[50][3:])
        self.assertEqual("", health_machine.restart_text(health_machine.memory_report("darwin", self.sysctl, self.top, self.names)[0]))

    def test_a_title_that_holds_a_command_line_prints_its_first_word_only(self):
        self.machine = {90: (1, 90, "5G", "/opt/x/tool --token hunter2", "tool"), 91: (1, 91, "5G", "npm run hunter2", "npm")}
        _, out = self.run_check()
        self.assertIn("tool (process 90)", out)
        self.assertIn("npm (process 91)", out)
        self.assertNotIn("hunter2", out)

    def test_a_failed_footprint_read_uses_resident_sizes_and_says_so(self):
        _, out = self.run_check(top=_failing)
        self.assertIn("Largest by resident size, because the footprint read failed: launchd (process 1) 1 MB", out)
        self.level = 1
        result, out = self.run_check(top=_failing)
        self.assertEqual(result, (0, 0, 0, 1))
        self.assertIn("the footprint read failed", out)

    def test_unreadable_pressure_warns_with_no_suggestions_and_no_failure(self):
        result, out = quiet(health_machine._check_pressure, "darwin", _failing, self.top, self.names)
        self.assertEqual(result, (0, 0, 0, 1))
        self.assertIn("memory pressure could not be read", out)
        self.assertNotIn("Suggested", out)

    def test_pressure_is_read_by_full_path_because_the_daily_job_path_has_no_usr_sbin(self):
        with mock.patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0, stdout=self.sysctl())) as run:
            self.assertEqual((2, "2.0 GB", 16 * 1024 ** 2), health_machine.memory_pressure())
        self.assertEqual("/usr/sbin/sysctl", run.call_args.args[0][0])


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

    def test_a_worktree_branched_before_a_gate_was_removed_is_stale_and_names_the_change(self):
        why = health_standards.stale_hook(self.wt)
        self.assertIn("core/hooks/gates/duplicate.sh", why)
        self.assertIn("origin/main", why)

    def test_a_worktree_rebased_onto_main_is_current(self):
        git(self.wt, "rebase", "-q", "origin/main")
        self.assertEqual("", health_standards.stale_hook(self.wt))

    def test_a_checkout_without_origin_main_warns(self):
        bare = scratch_repo(self.root / "bare-checkout", branch="main")
        with mock.patch("lib.placement.worktrees", return_value=[]), mock.patch.object(health_standards, "OC_ROOT", bare):
            self.assertEqual((0, 0, 0, 1), quiet(health_standards._check_worktree_hooks)[0])
        with mock.patch("lib.placement.worktrees", return_value=[]), mock.patch.object(health_standards, "OC_ROOT", self.repo):
            self.assertEqual((1, 0, 0), quiet(health_standards._check_worktree_hooks)[0])

    def test_a_staging_install_is_compared_with_origin_staging(self):
        git(self.repo, "update-ref", "refs/remotes/origin/staging", "HEAD")
        with mock.patch("lib.agent_loop.default_branch", return_value="staging"):
            self.assertIn("origin/staging", health_standards.stale_hook(self.wt))
            self.assertIn("origin/staging", health_standards.stale_hook_text(self.wt, "why"))
            self.assertEqual([], health_standards.hook_drift(self.repo))
            with mock.patch("lib.placement.worktrees", return_value=[]), \
                    mock.patch.object(health_standards, "OC_ROOT", self.repo):
                self.assertEqual((1, 0, 0), quiet(health_standards._check_worktree_hooks)[0])

    def test_a_checkout_without_gates_or_without_origin_main_says_nothing(self):
        plain = scratch_repo(self.root / "plain", branch="main")
        (plain / "README.md").write_text("x\n")
        git(plain, "add", "-A")
        git(plain, "commit", "-qm", "Base (#2)")
        git(plain, "update-ref", "refs/remotes/origin/main", "HEAD")
        self.assertEqual("", health_standards.stale_hook(plain))
        self.assertEqual("", health_standards.stale_hook(self.wt, base="origin/nothing"))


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

    def test_a_deleted_commit_msg_is_named_with_its_restore_command(self):
        (self.repo / ".githooks" / "commit-msg").unlink()
        found = health_standards.hook_drift(self.repo)
        self.assertEqual(1, len(found))
        self.assertIn("no commit-msg", found[0])
        self.assertIn("checkout origin/main -- .githooks/commit-msg", found[0])

    def test_an_uncommitted_edit_to_a_hook_differs_from_main(self):
        (self.repo / ".githooks" / "pre-push").write_text("#!/bin/sh\nexit 0\n")
        self.assertIn("pre-push differs from origin/main", " ".join(health_standards.hook_drift(self.repo)))

    def test_a_checkout_behind_main_whose_hook_changed_differs(self):
        (self.repo / ".githooks" / "commit-msg").write_text("#!/bin/sh\n# stronger gate\n")
        git(self.repo, "commit", "-qam", "Stronger commit gate (#2)")
        git(self.repo, "update-ref", "refs/remotes/origin/main", "HEAD")
        git(self.repo, "reset", "-q", "--hard", "HEAD~1")
        self.assertIn("commit-msg differs from origin/main", " ".join(health_standards.hook_drift(self.repo)))

    def test_a_commit_not_on_main_is_named_as_committed(self):
        (self.repo / ".githooks" / "commit-msg").write_text("#!/bin/sh\n# stronger gate\n")
        git(self.repo, "commit", "-qam", "Stronger commit gate (#2)")
        self.assertIn("commit-msg is committed, not on origin/main", " ".join(health_standards.hook_drift(self.repo)))

    def test_an_intact_gate_reports_nothing(self):
        self.assertEqual([], health_standards.hook_drift(self.repo))

    def test_a_ref_without_hooks_or_without_origin_main_reports_nothing(self):
        (self.repo / ".githooks" / "commit-msg").unlink()
        self.assertEqual([], health_standards.hook_drift(self.repo, ref="origin/nothing"))
        git(self.repo, "update-ref", "-d", "refs/remotes/origin/main")
        self.assertEqual([], health_standards.hook_drift(self.repo))

    def test_stopped_hook_fails_a_deleted_hook_and_passes_an_intact_gate(self):
        git(self.repo, "config", "core.hooksPath", ".githooks")
        self.assertEqual("", health_standards.stopped_hook(self.repo, self.repo))
        (self.repo / ".githooks" / "commit-msg").unlink()
        self.assertIn("no commit-msg", health_standards.stopped_hook(self.repo, self.repo))


class Transcripts(HealthBase):
    """Local chat transcripts written after SET_AT, for the checks that read them."""

    SET_AT = 1_700_000_000  # before any file this test writes

    def setUp(self):
        super().setUp()
        self.claude = self.root / ".claude"
        self.claude.mkdir()
        self.set_window(283000)
        home = self.root / "oc-home"
        home.mkdir()
        self.record = home / health_chat.AUTO_COMPACT_RECORD
        self.record.write_text(json.dumps({"window": 283000, "at": self.SET_AT}))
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
        return quiet(health_chat._check_auto_compact, self.claude)

    def test_a_summarized_chat_is_counted_and_no_chat_text_is_printed(self):
        self.chat("long", self.reply(249_000), self.summary(250_000), self.reply(40_000, "m2"))
        self.chat("copy", self.summary(250_000))  # a resumed chat holds the same marker
        result, out = self.check()
        self.assertEqual((1, 0, 0, 0), result)
        self.assertIn("[OK] 1 chat(s) summarized automatically since install set autoCompactWindow 283000", out)
        self.assertNotIn("secret", out)

    def test_each_chat_past_the_limit_with_no_summary_is_counted_in_one_warning(self):
        self.chat("a", self.reply(260_000, "a"), self.reply(310_000, "a2"))
        self.chat("b", self.summary(960_000, uuid="b"))  # summarized far past the window, so it has a summary
        self.chat("c", self.summary(310_000, uuid="d"))  # a marker alone is no call past the window
        self.chat("asked", self.summary(120_000, trigger="manual", uuid="c"))
        self.chat("side", self.reply(400_000, "s", isSidechain=True))
        self.chat("headless", self.reply(400_000, "h", entrypoint="sdk-cli"))
        self.chat("repo/subagents/agent", self.reply(400_000, "g"))
        result, out = self.check()
        self.assertEqual((0, 0, 0, 1), result)
        self.assertIn("no chat has been summarized early", out)
        self.assertIn("[WARN] 1 chat(s) passed 300,000 tokens", out)

    def test_another_window_set_since_is_named_and_nothing_is_counted(self):
        self.set_window(900000)
        self.chat("a", self.reply(400_000))
        result, out = self.check()
        self.assertEqual((0, 0, 0), result)
        self.assertIn("what is set now is autoCompactWindow 900000", out)
        self.assertNotIn("[WARN]", out)

    def test_a_lower_window_warns_with_the_fix_and_no_warning_when_it_is_fine(self):
        self.record.unlink()  # no record of install setting one: the warning does not need it
        self.set_window(200000)
        result, out = self.check()
        self.assertEqual((0, 0, 0, 1), result)
        self.assertIn("[WARN] autoCompactWindow 200000 in ~/.claude/settings.json is below the 283000 that install sets, "
                      "so long chats are summarized more often", out)
        self.assertIn("delete the autoCompactWindow line from ~/.claude/settings.json, then run olivercode install", out)
        for name, env, window in (("at the number", {}, 283000), ("an env override", {"CLAUDE_CODE_AUTO_COMPACT_WINDOW": "200000"}, 200000),
                                  ("auto-compaction off", {"DISABLE_AUTO_COMPACT": "1"}, 200000)):
            with self.subTest(name), mock.patch.dict(os.environ, env):
                self.set_window(window)
                self.assertNotIn("[WARN] autoCompactWindow", self.check()[1])


class ChatStart(Transcripts):
    """Health reports the median tokens a recent chat starts at, warns past 40% of the compact point and names the tool servers, and
    counts a summary within a chat's first calls (#1756)."""

    def check(self):
        return quiet(health_chat._check_chat_start, self.claude, self.SET_AT - 1)

    def test_a_heavy_median_start_warns_with_the_point_and_the_servers(self):
        (self.root / ".claude.json").write_text(json.dumps({"mcpServers": {"github": {}},
                                                            "projects": {"/work/repo": {"mcpServers": {"db": {}}}}}))
        self.chat("a", self.reply(124_000, cwd="/work/repo"), self.reply(130_000, "m2"))
        self.chat("b", self.reply(120_000, "b", cwd="/work/repo"))
        result, out = self.check()
        self.assertEqual((0, 0, 0, 1), result)
        self.assertIn("[WARN] the median chat starts at 122,000 tokens", out)
        self.assertIn("283,000-token auto-compact point", out)
        self.assertIn("db, github", out)
        self.assertIn("`/mcp`", out)
        self.assertNotIn("secret", out)

    def test_a_heavy_start_with_no_compact_point_is_not_judged(self):
        self.record.unlink()
        (self.claude / "settings.json").write_text("{}")
        self.chat("a", self.reply(120_000))
        result, out = self.check()
        self.assertEqual((0, 0, 0), result)
        self.assertNotIn("[WARN]", out)

    def test_a_summary_within_the_first_calls_is_counted(self):
        self.chat("early", self.reply(40_000), self.summary(120_000, uuid="e"), self.reply(50_000, "m2"))
        self.chat("late", *[self.reply(40_000, f"l{i}") for i in range(21)], self.summary(120_000, uuid="l"))
        self.chat("repeat", self.reply(40_000, "r"), self.reply(40_000, "r"), self.reply(40_000, "r2"))  # one reply, two content lines
        _, out = self.check()
        self.assertIn("1 chat(s) summarized within their first 20 calls", out)
        calls = [c for c in health_chat._chat_calls(self.claude / "projects", self.SET_AT - 1) if c[0].stem == "repeat"]
        self.assertEqual(2, len(calls))
        capped = [c for c in health_chat._chat_calls(self.claude / "projects", self.SET_AT - 1, health_chat.EARLY_CALLS + 1) if c[0].stem == "late"]
        self.assertEqual(["call"] * (health_chat.EARLY_CALLS + 1), [c[2] for c in capped])


class TestGhVersion(unittest.TestCase):
    def test_an_old_gh_fails_naming_the_version_and_a_command(self):
        from lib import cli
        run = mock.Mock(return_value=mock.Mock(stdout="gh version 2.40.1 (2024-01-01)\n"))
        problem = cli.gh_problem(run)
        self.assertIn(cli.MIN_GH_TEXT, problem)
        self.assertIn(cli.GH_FIX, problem)
        self.assertEqual((0, 1, 0), quiet(health_topology._check_gh_version, lambda: problem)[0])
        self.assertIsNone(cli.gh_problem(mock.Mock(return_value=mock.Mock(stdout="gh version 2.48.0 (2024-01-01)\n"))))


class TempFolder(HealthBase):
    """The temp-folder health line counts entries and bytes against their limits and gives each folder its own line (#1638)."""

    def test_health_warns_over_the_entry_limit_in_one_line_and_passes_under_it(self):
        for n in range(3):
            (self.root / f"oc-run-{n}-x").write_text("x")
        (self.root / "com.apple.thing").write_text("x")
        with mock.patch.object(run_scope, "TEMP_ENTRIES", 2):
            over, out = quiet(health._check_temp_folder, str(self.root))
        under, shown = quiet(health._check_temp_folder, str(self.root))
        self.assertEqual((0, 0, 0, 1), over)
        self.assertEqual((1, 0, 0, 0), under)
        lines = [l for l in (out + shown).splitlines() if " entries " in l]
        self.assertEqual(2, len(lines))
        self.assertIn("[WARN]", lines[0])
        self.assertIn("4 entries", lines[0])
        self.assertIn("oc (3), com (1)", lines[0])
        self.assertIn("[OK]", lines[1])

    def test_health_warns_over_the_byte_limit(self):
        (self.root / "big").write_bytes(b"x" * 10)
        with mock.patch.object(run_scope, "TEMP_BYTES", 5):
            self.assertEqual((0, 0, 0, 1), quiet(health._check_temp_folder, str(self.root))[0])


class Spotlight(HealthBase):
    def test_a_found_probe_warns_with_the_fix_and_is_removed_either_way(self):
        for found in (True, False):
            found_run = lambda cmd, **kw: subprocess.CompletedProcess(
                cmd, 0, stdout=cmd[-1] if found else "")
            with self.subTest(found=found), \
                    mock.patch.object(sys, "platform", "darwin"), \
                    mock.patch.object(health, "SPOTLIGHT_WAIT", 0), \
                    mock.patch.object(placement, "config",
                                      return_value=mock.Mock(worktrees=self.root)), \
                    mock.patch.object(subprocess, "run", found_run):
                out = quiet(health._check_temp_folder)[1]
                self.assertEqual(
                    ([], found),
                    (list(self.root.iterdir()), "Search Privacy" in out))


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
        out = quiet(health_chat._check_memory, root)
        self.assertEqual(out[0][1], 1)
        self.assertIn("MEMORY.md (5001)", out[1])

    def test_a_stale_path_is_listed_and_nothing_is_deleted(self):
        root = self.make("See `" + "scripts/" + "gone.py` for details.")
        (root / "scripts").mkdir()
        (root / "scripts" / "here.py").write_text("")
        result, text = quiet(health_chat._check_memory, root)
        self.assertIn("scripts/gone.py", text)
        self.assertEqual(result[3], 1)
        self.assertTrue((root / ".claude-optimization" / "memory" / "MEMORY.md").exists())

    def test_a_checkout_behind_upstream_prints_the_count_and_the_log(self):
        up = temp_dir(self)
        scratch_repo(up, branch="main")
        (up / "a.txt").write_text("a")
        git(up, "add", "."); git(up, "commit", "-q", "-m", "first")
        fork = temp_dir(self)
        subprocess.run(["git", "clone", "-q", str(up), str(fork)], check=True)
        git(fork, "remote", "rename", "origin", "upstream")
        (up / "x.txt").write_text("x")
        git(up, "add", "."); git(up, "commit", "-q", "-m", "Closed #99")
        git(fork, "fetch", "-q", "upstream")
        result, text = quiet(health_topology._check_commits_behind, fork)
        self.assertIn("1 commit(s) behind upstream/main", text)
        self.assertIn("Closed #99", text)
        self.assertEqual(result, (0, 0, 0, 1))


class StateLimits(unittest.TestCase):
    def test_a_valid_file_gives_its_ceilings_and_a_missing_or_non_object_one_gives_none(self):
        root = temp_dir(self)
        none = {key: None for key in health.STATE_KEYS}
        self.assertEqual(none, health.state_limits(root))  # missing
        path = root / LIMITS_FILE
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("[1]")
        self.assertEqual(none, health.state_limits(root))
        path.write_text(json.dumps({"stateLogBytes": 100, "stateEntries": 80}))
        self.assertEqual({"stateEntries": 80, "stateBytes": None, "stateLogBytes": 100}, health.state_limits(root))


class InstallSettings(HealthBase):
    def run_check(self, branch, engine=None, runs=None):
        saved = {"engineBranch": engine}
        done = [subprocess.CompletedProcess([], c, stdout="", stderr=e) for c, e in runs or ()]
        spawn = {"side_effect": done} if runs else {"return_value": mock.Mock(returncode=0)}
        with mock.patch.object(health, "setting", side_effect=saved.get), mock.patch.object(health.gitfiles, "out", return_value=branch + "\n"), \
                mock.patch.object(subprocess, "run", **spawn):
            return quiet(health._check_install_settings)

    def test_a_maintainer_gets_one_canary_that_names_a_failing_test_and_a_user_gets_none(self):
        ok = [(0, "")] * 5
        result, out = self.run_check("main", engine="main", runs=ok)
        self.assertEqual((1, 0, 0), result)
        self.assertIn("[OK] this computer can land", out)
        bad = (1, "FAIL: test_x (test_placement.P.test_x)")
        result, out = self.run_check("main", engine="main", runs=ok[:4] + [bad])
        self.assertEqual((0, 0, 1), result)
        for text in ("[INFO]", "test_x (test_placement.P.test_x)", "file a story"):
            self.assertIn(text, out)
        self.assertEqual(((0, 0, 0), ""), self.run_check("main"))

    def test_the_maintainer_section_names_a_maintainer_and_gives_each_failing_check_its_fix(self):
        both = "branch refs/heads/staging\n\nbranch refs/heads/main\n"
        fix = "a main checkout holds the users' view is not met: run `olivercode install"
        for engine, here, trees, want, tally in (
                ("staging", "staging", both, "this computer is a maintainer", (4, 0, 0)),
                ("staging", "main", "branch refs/heads/main\n", "a check above fails", (3, 1, 0)),
                ("staging", "staging", "branch refs/heads/staging\n", fix, (3, 1, 0)),
                (None, "main", "", "", (1, 0, 0))):
            with self.subTest(engine=engine, here=here):
                answers = {"rev-parse": here + "\n", "worktree": trees}
                with mock.patch.object(health_topology, "setting", return_value=engine), \
                        mock.patch.object(health_topology.gitfiles, "out",
                                          side_effect=lambda root, cmd, *a: answers[cmd]):
                    result, out = quiet(health_topology._check_maintainer, (1, 0, 0))
                self.assertEqual(tally, result)
                self.assertIn(want, out)
                self.assertEqual(bool(engine), "Maintainer:" in out)

    def test_a_non_main_install_with_no_engine_branch_is_named_and_health_stays_clean(self):
        result, out = self.run_check("staging")
        self.assertEqual((0, 0, 0), result)
        self.assertIn("on staging", out)
        self.assertIn("engineBranch", out)

    def test_main_and_an_engine_branch_print_nothing(self):
        for branch, engine in (("main", None), ("staging", "staging")):
            with self.subTest(branch=branch, engine=engine):
                self.assertNotIn("[INFO]", self.run_check(branch, engine)[1])


class ValidationTurnAdvice(HealthBase):
    def advise(self, waited, load, left, pin=None, fixed=True, note=""):
        at = health.time.strftime("%Y-%m-%dT%H:%M:%SZ", health.time.gmtime())
        old = {"check": "validation", "at": "2000-01-01T00:00:00Z", "waited": 99999, "load": load}
        rows = [{"check": "validation", "at": at, "waited": waited, "load": load}, old]
        points = {"remaining": int(left * 100), "limit": 100} if left is not None else {}
        pins = lambda name: pin if name == "validationTurns" else None  # noqa: E731
        with mock.patch.object(health.os, "cpu_count", return_value=8), \
                mock.patch("lib.gh_budget.points_reading", return_value=points), \
                mock.patch("lib.agent_loop.run_log_rows", return_value=rows), \
                mock.patch("lib.agent_loop.pin_of", side_effect=pins), \
                mock.patch("lib.agent_loop.is_fixed", return_value=fixed), \
                mock.patch("lib.agent_loop.limit_note", return_value=note), \
                mock.patch("lib.agent_loop.ceiling", return_value=4):
            return quiet(health._advise_validation_turns)[1]

    def test_a_pin_is_reviewed_by_what_the_room_shows(self):
        adjusted = (0, 2.0, 0.9, 1, False, "validationTurns is pinned at 1 and 2 is used")
        for case, args, expected in (
                ("fixed, room", (1200, 2.0, 0.9, 2), "had room for more"),
                ("fixed, room, one more", (1200, 2.0, 0.9, 3), "set it to 4"),
                ("fixed, loaded", (0, 20.0, 0.9, 3), "above 8 cores; set it to 2"),
                ("fixed, spent", (0, 2.0, 0.3, 3), "30% of this hour's points left; set it to 2"),
                ("adjusted pin", adjusted, "pinned at 1 and 2 is used"),
                ("unpinned", (1200, 2.0, 0.9), ""), ("short waits", (600, 2.0, 0.9, 2), ""),
                ("load high while waiting", (1200, 9.0, 0.9, 2), "set it to 1"),
                ("budget half spent", (1200, 2.0, 0.4, 1), ""),
                ("pin at the ceiling", (1200, 2.0, 0.9, 4), ""),
                ("pin of one is not lowered", (0, 20.0, 0.3, 1), ""),
                ("moderate", (0, 4.0, 0.9, 3), "")):
            with self.subTest(case):
                out = self.advise(*args)
                self.assertIn(expected, out)
                self.assertEqual(bool(expected), "[INFO]" in out)
                self.assertNotIn("[FAIL]", out)


class GitIdentity(HealthBase):
    def git_config(self, git_name, git_email):
        def _git_config(repo, cmd, key):
            if cmd == "config" and key == "user.name":
                if git_name is None:
                    raise OSError("not set")
                return git_name + "\n"
            elif cmd == "config" and key == "user.email":
                if git_email is None:
                    raise OSError("not set")
                return git_email + "\n"
            raise ValueError(f"unexpected call: {cmd} {key}")
        return _git_config

    def fake_gh_run(self, github_login, github_error):
        real_run = subprocess.run
        def _fake_run(cmd, *args, **kwargs):
            if cmd[:2] == ["gh", "auth"]:
                if github_error:
                    return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="")
                if github_login is None:
                    return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="")
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr=f"Logged in to github.com as {github_login} ")
            return real_run(cmd, *args, **kwargs)
        return _fake_run

    def test_no_git_identity_is_set(self):
        with mock.patch.object(health.gitfiles, "out", side_effect=self.git_config(None, None)), \
                mock.patch.object(subprocess, "run", self.fake_gh_run("sample-account", False)):
            result, out = quiet(health._check_git_identity)
        self.assertEqual((0, 0, 0), result)
        self.assertIn("operating-system account name", out)
        self.assertIn("user.name", out)
        self.assertIn("user.email", out)

    def test_no_git_email_alone_triggers_the_no_identity_line(self):
        with mock.patch.object(health.gitfiles, "out", side_effect=self.git_config("Alice", None)), \
                mock.patch.object(subprocess, "run", self.fake_gh_run("sample-account", False)):
            result, out = quiet(health._check_git_identity)
        self.assertEqual((0, 0, 0), result)
        self.assertIn("operating-system account name", out)

    def test_the_commit_identity_does_not_match_the_signed_in_github_account(self):
        with mock.patch.object(health.gitfiles, "out", side_effect=self.git_config("Alice", "alice@example.com")), \
                mock.patch.object(subprocess, "run", self.fake_gh_run("sample-account", False)):
            result, out = quiet(health._check_git_identity)
        self.assertEqual((0, 0, 0), result)
        self.assertIn("git user.name is 'Alice'", out)
        self.assertIn("signed-in GitHub account is 'sample-account'", out)
        self.assertIn("set git config user.name to match", out)

    def test_the_identity_matches(self):
        with mock.patch.object(health.gitfiles, "out", side_effect=self.git_config("sample-account", "alice@example.com")), \
                mock.patch.object(subprocess, "run", self.fake_gh_run("sample-account", False)):
            result, out = quiet(health._check_git_identity)
        self.assertEqual((0, 0, 0), result)
        self.assertNotIn("[INFO]", out)

    def test_the_identity_matches_case_insensitively(self):
        with mock.patch.object(health.gitfiles, "out", side_effect=self.git_config("Sample-Account", "alice@example.com")), \
                mock.patch.object(subprocess, "run", self.fake_gh_run("sample-account", False)):
            result, out = quiet(health._check_git_identity)
        self.assertEqual((0, 0, 0), result)
        self.assertNotIn("[INFO]", out)

    def test_no_github_login_skips_the_check(self):
        with mock.patch.object(health.gitfiles, "out", side_effect=self.git_config("Alice", "alice@example.com")), \
                mock.patch.object(subprocess, "run", self.fake_gh_run(None, False)):
            result, out = quiet(health._check_git_identity)
        self.assertEqual((0, 0, 0), result)
        self.assertNotIn("[INFO]", out)

    def test_a_github_error_skips_the_check(self):
        with mock.patch.object(health.gitfiles, "out", side_effect=self.git_config("Alice", "alice@example.com")), \
                mock.patch.object(subprocess, "run", self.fake_gh_run(None, True)):
            result, out = quiet(health._check_git_identity)
        self.assertEqual((0, 0, 0), result)
        self.assertNotIn("[INFO]", out)


class ErrorEpic(HealthBase):
    def repo_with_config(self, name="repo"):
        repo = self.root / name
        repo.mkdir(parents=True)
        docs = repo / "docs"
        docs.mkdir()
        config = docs / "backlog-config.json"
        config.write_text(json.dumps({"repoOwner": "owner", "repoName": "repo"}))
        return repo, config

    def check(self, repos):
        with mock.patch.object(health, "OC_ROOT", self.root / "OliverCode"):
            return quiet(health._check_error_epic, repos)

    def test_no_repos_to_check_skips(self):
        result, out = self.check([])
        self.assertEqual((0, 0, 0), result)
        self.assertIn("no repos to check", out)

    def test_repo_with_no_backlog_config_is_skipped(self):
        repo = self.root / "repo"
        repo.mkdir()
        result, out = self.check([("repo", repo)])
        self.assertEqual((0, 0, 0), result)
        self.assertNotIn("[OK]", out)
        self.assertNotIn("[FAIL]", out)

    def test_repo_with_backlog_config_but_no_error_epic_fails(self):
        repo, config = self.repo_with_config()
        result, out = self.check([("repo", repo)])
        self.assertEqual((0, 1, 0), result)
        self.assertIn("[FAIL]", out)
        self.assertIn("repo", out)
        self.assertIn("no errorEpic set", out)
        self.assertIn(str(config), out)

    def test_repo_with_deleted_error_epic_fails(self):
        repo, config = self.repo_with_config()
        cfg = json.loads(config.read_text())
        cfg["errorEpic"] = 722
        config.write_text(json.dumps(cfg))

        def mock_epic_of(where, root, **kwargs):
            return ("owner/repo", 722, "deleted")

        with mock.patch("lib.intake.epic_of", mock_epic_of):
            result, out = self.check([("repo", repo)])
        self.assertEqual((0, 1, 0), result)
        self.assertIn("[FAIL]", out)
        self.assertIn("repo", out)
        self.assertIn("#722", out)
        self.assertIn("deleted", out)
        self.assertIn(str(config), out)

    def test_repo_with_valid_error_epic_passes(self):
        repo, config = self.repo_with_config()
        cfg = json.loads(config.read_text())
        cfg["errorEpic"] = 722
        config.write_text(json.dumps(cfg))

        def mock_epic_of(where, root, **kwargs):
            return ("owner/repo", 722, "open")

        with mock.patch("lib.intake.epic_of", mock_epic_of):
            result, out = self.check([("repo", repo)])
        self.assertEqual((1, 0, 0), result)
        self.assertIn("[OK]", out)
        self.assertIn("repo", out)
        self.assertIn("#722", out)

    def test_repo_with_unreadable_error_epic_skips(self):
        repo, config = self.repo_with_config()
        cfg = json.loads(config.read_text())
        cfg["errorEpic"] = 722
        config.write_text(json.dumps(cfg))

        def mock_epic_of(where, root, **kwargs):
            return ("owner/repo", 722, "unreadable")

        with mock.patch("lib.intake.epic_of", mock_epic_of):
            result, out = self.check([("repo", repo)])
        self.assertEqual((0, 0, 0), result)
        self.assertIn("[INFO]", out)
        self.assertIn("repo", out)
        self.assertIn("#722", out)
        self.assertIn("could not be read", out)
