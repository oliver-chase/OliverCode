"""Tests for scripts/lib/health_checks.py: the checks `olivercode health` tallies.

Every check returns (passed, failed, skipped). A check that reads outside this repo must
degrade to a skip when that context is missing, and must fail only on a real problem.
"""

import contextlib
import io
import json
import os
import subprocess
import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from _fleet_case import ScratchHome
from _support import REPO_ROOT, clean_compact_env, git, load_script, scratch_repo, quiet, temp_dir

health = load_script("scripts/lib/health_checks.py", "health_checks")
from lib import backlog_setup, cmd_health, failure_log, gh_budget, health_topology, local_config, run_scope  # noqa: E402

# The install advice is per platform (lib/cli.py PYTHON_FIX): Homebrew on macOS, apt on Linux.
FIX_COMMAND = "brew install python@" if sys.platform == "darwin" else "apt install python"


class HealthBase(unittest.TestCase):
    def setUp(self):
        self.root = temp_dir(self, resolve=True)


class HomeBase(unittest.TestCase):
    def setUp(self):
        self.home = temp_dir(self)
        patcher = mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(self.home), "OLIVERCODE_FAILURE_LOG": str(self.home / "failures.log")})
        patcher.start()
        self.addCleanup(patcher.stop)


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

    def test_no_skills_folder_set_is_not_checked(self):
        self.assertEqual((0, 0, 0), quiet(health._check_vault_skill_links, None)[0])

    def test_a_missing_folder_or_missing_link_dir_skips(self):
        self.assertEqual((0, 0, 1), self.check())
        self.skill("alpha")
        self.assertEqual((0, 0, 1), self.check())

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

    def test_a_skill_folder_inside_the_checkout_is_left_to_the_placement_check(self):
        """One dangling link must not print a FAIL here and a second one from the placement drift check."""
        self.linked.mkdir(parents=True)
        (self.linked / "alpha").symlink_to(self.root / "nowhere")
        self.skill("alpha")
        result, out = quiet(health._check_vault_skill_links, self.skills, self.skills)
        self.assertEqual((0, 0, 1), result)
        self.assertNotIn("[FAIL]", out)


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

        with mock.patch.object(health.subprocess, "run", fake_run):
            return quiet(health._check_remotes_resolve, repos)[0]

    def test_a_reachable_remote_passes(self):
        bare = self.root / "remote.git"
        scratch_repo(bare, bare=True)
        work = self.repo("work", origin=str(bare))
        (work / "f").write_text("x")
        git(work, "add", "f")
        git(work, "commit", "-qm", "x")
        git(work, "push", "-q", "origin", "HEAD:main")
        self.assertEqual((1, 0, 0), self.check([("work", work)]))

    def test_two_repos_with_one_name_are_each_probed(self):
        first, second = self.repo("one", origin="https://example.invalid/a.git"), self.repo("two", origin="https://example.invalid/b.git")
        seen = []
        real_run = subprocess.run

        def fake_run(cmd, *args, **kwargs):
            if "ls-remote" in cmd:
                seen.append(cmd[-1])
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
            return real_run(cmd, *args, **kwargs)

        with mock.patch.object(health.subprocess, "run", fake_run):
            result = quiet(health._check_remotes_resolve, [("same", first), ("same", second)])[0]
        self.assertEqual((2, 0, 0), result)
        self.assertEqual(["https://example.invalid/a.git", "https://example.invalid/b.git"], sorted(seen))

    def test_a_denied_remote_fails(self):
        work = self.repo("work", origin="https://example.invalid/gone.git")
        # The two messages hosts actually send: GitHub over ssh, and git itself over https.
        self.assertEqual((0, 1, 0), self.check([("work", work)], "ERROR: Repository not found.", 128))
        self.assertEqual((0, 0, 1), self.check([("work", work)], "ERROR: Repository not found.", 128, signed_in=False))
        self.assertEqual(
            (0, 1, 0),
            self.check([("work", work)], "fatal: repository 'https://example.invalid/gone.git/' not found", 128),
        )

    def test_a_network_error_and_an_unknown_error_only_warn(self):
        work = self.repo("work", origin="https://example.invalid/x.git")
        self.assertEqual((0, 0, 1), self.check([("work", work)], "Could not resolve host: example.invalid", 128))
        self.assertEqual((0, 0, 1), self.check([("work", work)], "fatal: something odd", 128))

    def test_a_local_only_repo_warns_and_a_non_repo_is_ignored(self):
        local = self.repo("local")
        plain = self.root / "plain"
        plain.mkdir()
        self.assertEqual((0, 0, 1), self.check([("local", local), ("plain", plain)]))

    def test_nothing_to_check_skips_once(self):
        self.assertEqual((0, 0, 1), self.check([]))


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
            return quiet(health._check_oversized_tracked, repos)

    def test_a_tracked_file_over_the_limit_fails_its_repo(self):
        big = self.repo("big", {"small.txt": 10, "huge.bin": 101})
        ok = self.repo("ok", {"small.txt": 100})
        (result, out) = self.check([("big", big), ("ok", ok)])
        self.assertEqual((1, 1, 0), result)
        self.assertIn("big: huge.bin", out)

    def test_an_untracked_large_file_is_ignored(self):
        path = self.repo("repo", {"small.txt": 10})
        (path / "untracked.bin").write_bytes(b"x" * 500)
        self.assertEqual((1, 0, 0), self.check([("repo", path)])[0])

    def test_no_git_repo_skips_once(self):
        plain = self.root / "plain"
        plain.mkdir()
        self.assertEqual((0, 0, 1), self.check([("plain", plain)])[0])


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

        with mock.patch.object(health.subprocess, "run", side_effect=fake_run) as run, \
                mock.patch.object(backlog_setup.kanban, "read_fields_from_gh", side_effect=board_error, return_value={}) as read, \
                mock.patch.object(backlog_setup.kanban, "check_baseline", return_value=list(problems)):
            gaps = health._github_gaps(self.repo, {"why": stop})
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


class PythonVersion(unittest.TestCase):
    def check(self, version):
        with mock.patch.object(health.shutil, "which", return_value="/x/python3"), \
                mock.patch.object(health, "python_version", return_value=version):
            return quiet(health._check_python)

    def test_an_old_python_fails_naming_found_minimum_and_fix(self):
        (result, out) = self.check((3, 9))
        self.assertEqual(result, (0, 1, 0))
        self.assertIn("3.9", out)
        self.assertIn(f"{health.MIN_PYTHON[0]}.{health.MIN_PYTHON[1]}", out)
        self.assertIn(FIX_COMMAND, out)

    def test_the_minimum_passes(self):
        self.assertEqual(self.check(health.MIN_PYTHON)[0], (1, 0, 0))

    def test_a_missing_python_fails(self):
        with mock.patch.object(health.shutil, "which", return_value=None):
            result, out = quiet(health._check_python)
        self.assertEqual(result, (0, 1, 0))
        self.assertIn(FIX_COMMAND, out)


class LauncherLink(HealthBase):
    oc = Path("/oc")

    def test_no_launcher_is_not_checked(self):
        self.assertEqual(quiet(health._check_launcher, self.oc, self.root / "olivercode")[0], (0, 0, 0))

    def test_a_link_to_a_missing_folder_fails_with_the_repair(self):
        link = self.root / "olivercode"
        link.symlink_to(self.root / "gone" / "scripts" / "olivercode")
        result, out = quiet(health._check_launcher, self.oc, link)
        self.assertEqual(result, (0, 1, 0))
        self.assertIn(str(self.root / "gone"), out)
        self.assertIn(f"ln -sf /oc/scripts/olivercode {link}", out)

    def test_a_live_link_passes(self):
        real = self.root / "real"
        real.write_text("#!/bin/sh\n")
        link = self.root / "olivercode"
        link.symlink_to(real)
        self.assertEqual(quiet(health._check_launcher, self.oc, link)[0], (1, 0, 0))

    def test_a_wrapper_naming_a_spaced_project_folder_or_a_missing_launcher_fails_naming_it(self):
        wrappers = (
            (f'#!/bin/bash\nPROJECT="{self.root}/Old Vault/OliverCode"\nexec python3 "$PROJECT/scripts/olivercode" "$@"\n', "Old Vault/OliverCode"),
            (f"#!/bin/sh\nexec python3 {self.root}/old/scripts/olivercode \"$@\"\n", "old/scripts/olivercode"),
        )
        for text, named in wrappers:
            wrapper = self.root / "olivercode"
            wrapper.write_text(text)
            result, out = quiet(health._check_launcher, self.oc, wrapper)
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
        with mock.patch.object(health.shutil, "which", return_value=which_path):
            return quiet(health._check_path_checkout, self.claude_md)

    def test_path_on_another_checkout_fails_naming_both(self):
        result, out = self.check(str(self.main / "scripts" / "olivercode"))
        self.assertEqual(result, (0, 1, 0))
        self.assertIn(str(self.main), out)
        self.assertIn(str(self.staging), out)
        self.assertIn("PATH", out)

    def test_path_on_the_linked_checkout_passes(self):
        result, _ = self.check(str(self.staging / "scripts" / "olivercode"))
        self.assertEqual(result, (1, 0, 0))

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
        stderr = f"Token scopes: {scopes}" if code == 0 else "not logged in"
        return lambda: subprocess.CompletedProcess(["gh", "auth", "status"], code, "", stderr)

    def test_a_signed_in_gh_passes(self):
        self.assertEqual(quiet(health._check_gh_auth, self.fake(0))[0], (1, 0, 0))

    def test_a_token_without_the_repo_or_project_scope_fails_one_line_naming_both_and_the_refresh(self):
        for scopes in ("'repo'", "'project'"):
            with self.subTest(scopes):
                result, out = quiet(health._check_gh_auth, self.fake(0, scopes))
                self.assertEqual(result, (0, 1, 0))
                self.assertEqual(1, out.count("[FAIL]"))
                self.assertIn("repo and project", out)
                self.assertIn("gh auth refresh -s project,repo", out)

    def test_a_signed_out_gh_warns_and_names_the_fix(self):
        result, out = quiet(health._check_gh_auth, self.fake(1))
        self.assertEqual(result, (0, 0, 1))
        self.assertIn("[WARN]", out)
        self.assertIn("gh auth login", out)

    def test_a_missing_gh_is_a_skip(self):
        def missing():
            raise FileNotFoundError("gh")
        self.assertEqual(quiet(health._check_gh_auth, missing)[0], (0, 0, 1))


class ManagedHooksOnly(HealthBase):
    """Claude Code ignores ~/.claude/settings.json hooks when managed settings set allowManagedHooksOnly."""

    def managed(self, content=None):
        path = self.root / "managed-settings.json"
        if content is not None:
            path.write_text(json.dumps(content))
        return path

    def check(self, path):
        with mock.patch("builtins.print") as shown:
            result = health._check_managed_hooks_only(path)
        return result, " ".join(str(c.args[0]) for c in shown.call_args_list if c.args)

    def test_the_lock_warns_unless_managed_settings_carry_the_hooks_and_no_file_says_nothing(self):
        result, text = self.check(self.managed())
        self.assertEqual(((0, 0, 0), ""), (result, text))
        result, text = self.check(self.managed({"theme": "dark"}))
        self.assertEqual(((0, 0, 0), ""), (result, text))
        result, text = self.check(self.managed({"allowManagedHooksOnly": True}))
        self.assertEqual((0, 0, 1), result)
        self.assertIn("[WARN]", text)
        self.assertIn("ignores", text)
        self.assertIn("managed settings", text)
        carried = {"allowManagedHooksOnly": True, "hooks": health._claude_settings.merge({}, health._claude_settings.HOOKS_DIR)["hooks"]}
        result, text = self.check(self.managed(carried))
        self.assertEqual(((1, 0, 0)), result)


class SleepSettings(unittest.TestCase):
    """The Keep the machine awake section of docs/SETUP.md: `olivercode health` names a sleep that would stop work. A fake runner stands in for `pmset -g`, so the live machine is never read."""

    SAFE = " sleep                0\n displaysleep         0\n"
    UNSAFE = " sleep                1 (sleep prevented by powerd)\n displaysleep         5\n"

    def test_a_sleep_that_would_stop_work_warns_with_the_fix(self):
        result, out = quiet(health._check_sleep, lambda: self.UNSAFE, "darwin")
        self.assertEqual(result, (0, 0, 1))
        self.assertIn("[WARN]", out)
        self.assertIn("caffeinate -dimsu", out)
        self.assertIn("System Settings", out)

    def test_safe_settings_print_no_warning(self):
        result, out = quiet(health._check_sleep, lambda: self.SAFE, "darwin")
        self.assertEqual(result, (1, 0, 0))
        self.assertNotIn("[WARN]", out)

    def test_display_sleep_alone_and_a_sleep_held_by_caffeinate_do_not_warn(self):
        for text in (" sleep                0\n displaysleep         5\n",
                     " sleep                1 (sleep prevented by caffeinate)\n displaysleep         0\n"):
            self.assertIsNone(health.sleep_warning(text))

    def test_a_host_that_is_not_macos_skips(self):
        self.assertEqual(quiet(health._check_sleep, lambda: self.UNSAFE, "linux")[0], (0, 0, 0))


class LongRunningClaude(unittest.TestCase):
    """#1618: health reports this user's claude processes that have run for a day or more, with memory. A fake ps runner stands in
    for the live process list, and nothing is ended or archived."""

    PS = (" 101  2-03:14:55  kiana  307200  /usr/local/bin/claude\n"
          " 102  01:02:03  kiana  51200  /usr/local/bin/claude\n"
          " 103  4-00:00:01  other  409600  /usr/local/bin/claude\n"
          " 104  5-00:00:00  kiana  819200  /usr/bin/ffmpeg\n")
    TOP = "PID    MEM\n101    300M\n102    50M\n"

    def setUp(self):
        patch = mock.patch.object(health, "_top_text", lambda: self.TOP)  # no test reads the live machine
        patch.start()
        self.addCleanup(patch.stop)

    def test_processes_for_a_day_warn_with_count_memory_and_each_process(self):
        result, out = quiet(health._check_long_claude, lambda: self.PS, "kiana")
        self.assertEqual(result, (0, 0, 1))
        self.assertIn("[WARN] 1 Claude process(es)", out)
        self.assertIn("using 300 MB in total", out)
        self.assertIn("process 101 has run 2-03:14:55, using 300 MB", out)
        self.assertNotIn("process 102", out)
        self.assertNotIn("process 103", out)
        self.assertNotIn("process 104", out)
        self.assertIn("Archive finished threads in the app", out)
        self.assertNotIn("[FAIL]", out)

    def test_a_swapped_out_process_is_counted_by_its_footprint(self):
        ps = " 101  2-03:14:55  kiana  1024  /usr/local/bin/claude\n 105  3-00:00:00  kiana  2048  claude\n"
        _, out = quiet(health._check_long_claude, lambda: ps, "kiana", lambda: "Processes: 2\n\nPID    MEM\n101    3072M+ \n105    1G\n")
        self.assertIn("using 4.0 GB in total", out)
        self.assertIn("process 101 has run 2-03:14:55, using 3.0 GB", out)
        self.assertIn("compressed and swapped memory included", out)
        self.assertNotIn("resident", out)

    def test_a_failed_footprint_read_gives_resident_sizes_and_says_so(self):
        def broken():
            raise subprocess.TimeoutExpired("top", 30)
        for top in (broken, lambda: "no rows\n", lambda: "PID    MEM\n999    1G\n"):
            result, out = quiet(health._check_long_claude, lambda: self.PS, "kiana", top)
            self.assertEqual(result, (0, 0, 1))
            self.assertIn("using 300 MB in total", out)
            self.assertIn("resident sizes, which leave out compressed and swapped memory, because the footprint read failed", out)

    def test_no_long_running_claude_reports_ok(self):
        result, out = quiet(health._check_long_claude, lambda: " 102  01:02:03  kiana  51200  /usr/local/bin/claude\n", "kiana")
        self.assertEqual(result, (1, 0, 0))
        self.assertIn("[OK] no Claude process of yours has run for a day", out)

    def test_a_process_list_that_fails_or_is_missing_warns_once_and_adds_no_failure(self):
        for error in (subprocess.CalledProcessError(1, "ps"), FileNotFoundError("ps")):
            with self.subTest(error=error):
                result, out = quiet(health._check_long_claude, mock.Mock(side_effect=error), "kiana")
                self.assertEqual(result, (0, 0, 1))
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
        for patch in (mock.patch.object(session_reap, "_ps", self.work_ps), mock.patch.object(health, "_pid_path", lambda pid: ""),
                      mock.patch("os.kill", side_effect=AssertionError("no process is ended"))):
            patch.start()
            self.addCleanup(patch.stop)

    def sysctl(self, memory=16):
        return (f"kern.memorystatus_vm_pressure_level: {self.level}\nvm.swapusage: total = 3072.00M  used = {self.swap}  free = 1024.00M  (encrypted)\n"
                f"hw.memsize: {memory * 1024 ** 3}\n")

    def top(self):
        return "Processes: 7 total\n2026/11/29 10:20:46\n\nPID    MEM\n" + "".join(f"{pid}    {m[2]}\n" for pid, m in self.machine.items())

    def names(self):
        return "".join(f"{pid} 1024 {m[3]}\n" for pid, m in self.machine.items())

    def work_ps(self, *args):
        if args[-1] == "pid=,command=":
            return "".join(f"{pid} {m[4]}\n" for pid, m in self.machine.items())
        return "".join(f"{pid} {m[0]} {m[1]} S {m[3]}\n" for pid, m in self.machine.items())

    def run_check(self, memory=16, top=None, ps=None, system="darwin"):
        return quiet(health._check_pressure, system, lambda: self.sysctl(memory), top or self.top, ps or self.names)

    def line(self, out, start):
        [found] = [l.strip() for l in out.splitlines() if l.strip().startswith(start)]
        return found

    def test_low_memory_names_the_level_the_swap_and_the_five_largest_on_one_line(self):
        result, out = self.run_check()
        self.assertEqual(result, (0, 0, 1))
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
        self.assertNotRegex(out, "(?i)temporary|fewer builds")

    def test_a_service_that_started_work_says_the_gain_is_unknown_and_the_restart_waits(self):
        self.machine[20] = (1, 20, "2G", "/usr/libexec/starter", "/usr/libexec/starter")
        _, out = self.run_check()
        self.assertEqual("- starter (process 20) holds up to 2.0 GB: in use by olivercode land; restart the computer, which also ends a heads down run. "
                         "How much memory a restart returns is unknown. Wait until that work ends before restarting", self.line(out, "- starter"))

    def test_with_no_work_a_restart_does_not_wait_and_an_idle_chat_may_be_quit(self):
        self.machine = {pid: self.MACHINE[pid] for pid in (1, 10, 60)}
        _, out = self.run_check()
        self.assertTrue(self.line(out, "- WindowServer").endswith("How much memory a restart returns is unknown"))
        self.assertTrue(self.line(out, "- claude").endswith("quit and reopen it"))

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
        self.assertEqual(result, (0, 0, 2))
        self.assertIn("WindowServer (process 10) holds 5.0 GB by footprint, more than 4.0 GB. Fix: restart the computer, which also ends a heads down run, "
                      "since it is a system service. OliverCode ends no process", out)
        self.assertIn("editor (process 50) holds 4.4 GB by footprint, more than 4.0 GB. Fix: quit and reopen it", out)
        self.assertNotIn("process 70", out)
        self.assertNotIn("Suggested", out)

    def test_half_of_a_small_computer_is_over_the_limit_and_work_is_left_running(self):
        self.level = 1
        _, out = self.run_check(memory=2)
        self.assertIn("more than half of the computer's 2.0 GB", out)
        self.assertIn("It is in use by olivercode land, so leave it running", self.line(out, "[WARN] zsh"))
        self.assertNotIn("quit", self.line(out, "[WARN] python3"))

    def test_a_service_named_without_its_path_and_the_kernel_get_a_restart(self):
        self.level = 1
        self.machine = {80: (1, 80, "5G", "cloudd", "cloudd")}
        with mock.patch.object(health, "_pid_path", lambda pid: "/System/Library/PrivateFrameworks/x/cloudd"):
            _, out = self.run_check(top=lambda: self.top() + "0    6G\n")
        for name in ("cloudd (process 80)", "kernel_task (process 0)"):
            self.assertIn("since it is a system service", self.line(out, f"[WARN] {name}"))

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
        self.assertEqual(result, (0, 0, 1))
        self.assertIn("the footprint read failed", out)

    def test_normal_pressure_and_no_large_process_is_ok(self):
        self.level = 1
        result, out = self.run_check()
        self.assertEqual(result, (1, 0, 0))
        self.assertIn("[OK] memory pressure is normal", out)
        self.assertNotIn("Suggested", out)

    def test_unreadable_pressure_warns_with_no_suggestions_and_no_failure(self):
        result, out = quiet(health._check_pressure, "darwin", _failing, self.top, self.names)
        self.assertEqual(result, (0, 0, 1))
        self.assertIn("memory pressure could not be read", out)
        self.assertNotIn("Suggested", out)

    def test_pressure_is_read_by_full_path_because_the_daily_job_path_has_no_usr_sbin(self):
        with mock.patch.object(health.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, stdout=self.sysctl())) as run:
            self.assertEqual((2, "2.0 GB", 16 * 1024 ** 2), health.memory_pressure())
        self.assertEqual("/usr/sbin/sysctl", run.call_args.args[0][0])

    def test_another_system_is_not_checked_and_adds_no_failure(self):
        result, out = self.run_check(system="linux")
        self.assertEqual(result, (0, 0, 0))
        self.assertIn("memory pressure was not checked", out)
        self.assertEqual(([], []), health.memory_report("linux", _failing, _failing, _failing))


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
        why = health.stale_hook(self.wt)
        self.assertIn("core/hooks/gates/duplicate.sh", why)
        self.assertIn("origin/main", why)

    def test_a_worktree_rebased_onto_main_is_current(self):
        git(self.wt, "rebase", "-q", "origin/main")
        self.assertEqual("", health.stale_hook(self.wt))

    def test_a_checkout_without_origin_main_warns_instead_of_ok(self):
        bare = scratch_repo(self.root / "bare-checkout", branch="main")
        with mock.patch("lib.placement.worktrees", return_value=[]), mock.patch.object(health, "OC_ROOT", bare):
            self.assertEqual((0, 0, 1), quiet(health._check_worktree_hooks)[0])
        with mock.patch("lib.placement.worktrees", return_value=[]), mock.patch.object(health, "OC_ROOT", self.repo):
            self.assertEqual((1, 0, 0), quiet(health._check_worktree_hooks)[0])

    def test_a_checkout_without_gates_or_without_origin_main_says_nothing(self):
        plain = scratch_repo(self.root / "plain", branch="main")
        (plain / "README.md").write_text("x\n")
        git(plain, "add", "-A")
        git(plain, "commit", "-qm", "Base (#2)")
        git(plain, "update-ref", "refs/remotes/origin/main", "HEAD")
        self.assertEqual("", health.stale_hook(plain))
        self.assertEqual("", health.stale_hook(self.wt, base="origin/nothing"))


class WeakenedCommitGate(HealthBase):
    """#1753: a commit hook that is deleted, edited, or left different by a checkout behind origin/main fails health."""

    def setUp(self):
        super().setUp()
        self.repo = scratch_repo(self.root / "app", branch="main")
        hooks = self.repo / ".githooks"
        hooks.mkdir()
        for name in health.COMMIT_HOOKS:
            (hooks / name).write_text(f"#!/bin/sh\n# {name} gate\n")
            (hooks / name).chmod(0o755)
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "Hooks (#1)")
        git(self.repo, "update-ref", "refs/remotes/origin/main", "HEAD")

    def test_a_deleted_commit_msg_is_named_with_its_restore_command(self):
        (self.repo / ".githooks" / "commit-msg").unlink()
        found = health.hook_drift(self.repo)
        self.assertEqual(1, len(found))
        self.assertIn("no commit-msg", found[0])
        self.assertIn("checkout origin/main -- .githooks/commit-msg", found[0])

    def test_an_uncommitted_edit_to_a_hook_differs_from_main(self):
        (self.repo / ".githooks" / "pre-push").write_text("#!/bin/sh\nexit 0\n")
        self.assertIn("pre-push differs from origin/main", " ".join(health.hook_drift(self.repo)))

    def test_a_checkout_behind_main_whose_hook_changed_differs(self):
        (self.repo / ".githooks" / "commit-msg").write_text("#!/bin/sh\n# stronger gate\n")
        git(self.repo, "commit", "-qam", "Stronger commit gate (#2)")
        git(self.repo, "update-ref", "refs/remotes/origin/main", "HEAD")
        git(self.repo, "reset", "-q", "--hard", "HEAD~1")
        self.assertIn("commit-msg differs from origin/main", " ".join(health.hook_drift(self.repo)))

    def test_a_commit_not_on_main_is_named_as_committed(self):
        (self.repo / ".githooks" / "commit-msg").write_text("#!/bin/sh\n# stronger gate\n")
        git(self.repo, "commit", "-qam", "Stronger commit gate (#2)")
        self.assertIn("commit-msg is committed, not on origin/main", " ".join(health.hook_drift(self.repo)))

    def test_an_intact_gate_reports_nothing(self):
        self.assertEqual([], health.hook_drift(self.repo))

    def test_a_ref_without_hooks_or_without_origin_main_reports_nothing(self):
        (self.repo / ".githooks" / "commit-msg").unlink()
        self.assertEqual([], health.hook_drift(self.repo, ref="origin/nothing"))
        git(self.repo, "update-ref", "-d", "refs/remotes/origin/main")
        self.assertEqual([], health.hook_drift(self.repo))

    def test_stopped_hook_fails_a_deleted_hook_and_passes_an_intact_gate(self):
        git(self.repo, "config", "core.hooksPath", ".githooks")
        self.assertEqual("", health.stopped_hook(self.repo, self.repo))
        (self.repo / ".githooks" / "commit-msg").unlink()
        self.assertIn("no commit-msg", health.stopped_hook(self.repo, self.repo))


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
        self.record = home / health.AUTO_COMPACT_RECORD
        self.record.write_text(json.dumps({"window": 283000, "at": self.SET_AT}))
        for patch in (mock.patch.dict(os.environ, {**clean_compact_env(), "OLIVERCODE_HOME": str(home)}, clear=True),
                      mock.patch.object(health, "MANAGED_SETTINGS", self.root / "managed.json")):
            patch.start()
            self.addCleanup(patch.stop)

    def set_window(self, window):
        (self.claude / "settings.json").write_text(json.dumps({"autoCompactWindow": window}))

    def row(self, after=60, **row):
        stamp = datetime.fromtimestamp(self.SET_AT + after, timezone.utc).isoformat().replace("+00:00", "Z")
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
        return quiet(health._check_auto_compact, self.claude)

    def test_nothing_is_checked_when_install_set_no_window(self):
        self.record.unlink()
        self.assertEqual(((0, 0, 0), ""), self.check())

    def test_no_chat_long_enough_yet(self):
        self.chat("short", self.reply(90_000), self.reply(290_000, "m3"))  # past the window, under 300,000: no warning
        self.chat("before", self.reply(900_000, "m2", after=-60), self.summary(900_000, after=-60))
        result, out = self.check()
        self.assertEqual((0, 0, 0), result)
        self.assertIn("no chat has grown long enough", out)
        self.assertNotIn("[WARN]", out)

    def test_a_summarized_chat_is_counted_and_no_chat_text_is_printed(self):
        self.chat("long", self.reply(249_000), self.summary(250_000), self.reply(40_000, "m2"))
        self.chat("copy", self.summary(250_000))  # a resumed chat holds the same marker
        result, out = self.check()
        self.assertEqual((1, 0, 0), result)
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
        self.assertEqual((0, 0, 1), result)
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
        self.assertEqual((0, 0, 1), result)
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
        return quiet(health._check_chat_start, self.claude, self.SET_AT - 1)

    def test_a_heavy_median_start_warns_with_the_point_and_the_servers(self):
        (self.root / ".claude.json").write_text(json.dumps({"mcpServers": {"github": {}},
                                                            "projects": {"/work/repo": {"mcpServers": {"db": {}}}}}))
        self.chat("a", self.reply(124_000, cwd="/work/repo"), self.reply(130_000, "m2"))
        self.chat("b", self.reply(120_000, "b", cwd="/work/repo"))
        result, out = self.check()
        self.assertEqual((0, 0, 1), result)
        self.assertIn("[WARN] the median chat starts at 122,000 tokens", out)
        self.assertIn("283,000-token auto-compact point", out)
        self.assertIn("db, github", out)
        self.assertIn("`/mcp`", out)
        self.assertNotIn("secret", out)

    def test_a_light_median_start_reports_no_warning(self):
        self.chat("a", self.reply(40_000, cwd="/work/repo"))
        self.chat("b", self.reply(50_000, "b"))
        result, out = self.check()
        self.assertEqual((1, 0, 0), result)
        self.assertIn("the median chat starts at 45,000 tokens", out)
        self.assertNotIn("[WARN]", out)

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
        calls = [c for c in health._chat_calls(self.claude / "projects", self.SET_AT - 1) if c[0].stem == "repeat"]
        self.assertEqual(2, len(calls))
        capped = [c for c in health._chat_calls(self.claude / "projects", self.SET_AT - 1, health.EARLY_CALLS + 1) if c[0].stem == "late"]
        self.assertEqual(["call"] * (health.EARLY_CALLS + 1), [c[2] for c in capped])

    def test_no_transcript_says_no_starting_size_is_measured(self):
        result, out = self.check()
        self.assertEqual((0, 0, 0), result)
        self.assertIn("no starting size is measured yet", out)


class TestGhVersion(unittest.TestCase):
    def test_an_old_gh_fails_naming_the_version_and_a_command(self):
        from lib import cli
        run = mock.Mock(return_value=mock.Mock(stdout="gh version 2.40.1 (2024-01-01)\n"))
        problem = cli.gh_problem(run)
        self.assertIn("2.48", problem)
        self.assertIn(cli.GH_FIX, problem)
        result, out = quiet(health._check_gh_version, lambda: problem)
        self.assertEqual((0, 1, 0), result)

    def test_a_new_or_missing_gh_passes(self):
        from lib import cli
        self.assertIsNone(cli.gh_problem(mock.Mock(return_value=mock.Mock(stdout="gh version 2.60.0 (x)"))))
        self.assertIsNone(cli.gh_problem(mock.Mock(side_effect=FileNotFoundError)))

    def test_a_warning_is_named_a_warning_and_a_skipped_check_is_named_as_missing_context(self):
        from lib import cmd_health
        tally = cmd_health._HealthTally()
        with contextlib.redirect_stdout(io.StringIO()):
            tally.ok("one")
            tally.warn("no policy")
        self.assertEqual("HEALTHY — 1 checks passed, 1 warning (see WARN above); nothing failed", tally.summary())
        tally.add(0, 0, 2)
        self.assertEqual("HEALTHY — 1 checks passed, 1 warning (see WARN above), 2 skipped for missing context; nothing failed", tally.summary())
        tally.add(0, 1, 0)
        self.assertTrue(tally.summary().startswith("UNHEALTHY — 1 failed, 1 passed, 1 warning"))


class TempFolder(HealthBase):
    """The temp-folder health line counts entries and bytes against their limits and gives each folder its own line (#1638)."""

    def test_health_reads_both_folders_and_gives_each_its_own_line(self):
        user = temp_dir(self)
        for n in range(3):
            (user / f"shop-{n}").write_text("x")
        out = io.StringIO()
        with contextlib.redirect_stdout(out), mock.patch.object(run_scope, "TEMP_ENTRIES", 2), mock.patch.object(run_scope, "BASE", str(self.root)), \
                mock.patch.object(run_scope, "user_temp", return_value=str(user)):
            self.assertEqual((1, 0, 1), health._check_temp_folder())
        [ok, warned] = [l for l in out.getvalue().splitlines() if " entries " in l]
        self.assertIn(f"[OK] temp folder {self.root} holds 0 entries", ok)
        self.assertIn(f"[WARN] temp folder {user} holds 3 entries and 0.0 GB; most common prefixes: shop (3)", warned)

    def test_health_warns_over_the_entry_limit_in_one_line_and_passes_under_it(self):
        for n in range(3):
            (self.root / f"oc-run-{n}-x").write_text("x")
        (self.root / "com.apple.thing").write_text("x")
        out = io.StringIO()
        with contextlib.redirect_stdout(out), mock.patch.object(run_scope, "TEMP_ENTRIES", 2):
            over = health._check_temp_folder(str(self.root))
        with contextlib.redirect_stdout(out):
            under = health._check_temp_folder(str(self.root))
        self.assertEqual((0, 0, 1), over)
        self.assertEqual((1, 0, 0), under)
        lines = [l for l in out.getvalue().splitlines() if " entries " in l]
        self.assertEqual(2, len(lines))
        self.assertIn("[WARN]", lines[0])
        self.assertIn("4 entries", lines[0])
        self.assertIn("oc (3), com (1)", lines[0])
        self.assertIn("[OK]", lines[1])

    def test_health_warns_over_the_byte_limit(self):
        (self.root / "big").write_bytes(b"x" * 10)
        with contextlib.redirect_stdout(io.StringIO()), mock.patch.object(run_scope, "TEMP_BYTES", 5):
            self.assertEqual((0, 0, 1), health._check_temp_folder(str(self.root)))


class SpentWorktrees(unittest.TestCase):
    def test_a_clean_merged_worktree_is_listed_with_the_removing_command(self):
        from lib import cmd_health, placement
        wt, main = Path("/x/wt"), Path("/x/main")
        spent = placement.Worktree(wt, "story/9", False, True, main)
        with mock.patch.object(placement, "worktrees", return_value=[spent]):
            lines = cmd_health.spent_worktree_lines()
        self.assertEqual(1, len(lines))
        self.assertIn(f"git -C {main} worktree remove {wt}", lines[0])
        self.assertIn("maintain --fix", lines[0])
        with mock.patch.object(placement, "worktrees", return_value=[placement.Worktree(wt, "story/9", True, True, main)]):
            self.assertEqual([], cmd_health.spent_worktree_lines())


class TestFailureLog(HomeBase):
    def test_a_log_past_twice_its_kept_size_keeps_only_its_newest_lines(self):
        path = failure_log.log_path()
        path.write_text("".join(f"{i:040d}\n" for i in range(2 * failure_log.KEEP_LINES)))  # 41-byte lines, the floor's 40 bytes a line
        failure_log.record("Secrets", "BLOCKED", "r")
        lines = path.read_text().splitlines()
        self.assertEqual(failure_log.KEEP_LINES, len(lines))
        self.assertIn("Secrets", lines[-1])


class TestMemoryAndVersion(HomeBase):
    def make(self, text):
        root = temp_dir(self)
        (root / ".claude-optimization" / "memory").mkdir(parents=True)
        (root / ".claude-optimization" / "memory" / "MEMORY.md").write_text(text)
        return root

    def test_memory_over_budget_fails_and_names_the_largest_file(self):
        root = self.make("word " * 5001)
        out = quiet(health._check_memory, root)
        self.assertEqual(out[0][1], 1)
        self.assertIn("MEMORY.md (5001)", out[1])

    def test_a_stale_path_is_listed_and_nothing_is_deleted(self):
        root = self.make("See `" + "scripts/" + "gone.py` for details.")
        (root / "scripts").mkdir()
        (root / "scripts" / "here.py").write_text("")
        result, text = quiet(health._check_memory, root)
        self.assertIn("scripts/gone.py", text)
        self.assertEqual(result[2], 1)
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
        result, text = quiet(health._check_commits_behind, fork)
        self.assertIn("1 commit(s) behind upstream/main", text)
        self.assertIn("Closed #99", text)
        self.assertEqual(result, (0, 0, 1))

    def test_a_level_checkout_is_ok_and_one_with_no_remote_checks_nothing(self):
        fork = temp_dir(self)
        scratch_repo(fork)
        result, text = quiet(health._check_commits_behind, fork)
        self.assertEqual(result, (0, 0, 0))
        self.assertIn("not counted", text)


class TestVoiceOverride(HomeBase):
    def test_default_is_the_shipped_voice_and_an_owner_file_wins(self):
        with mock.patch.dict(os.environ, {"OLIVERCODE_VOICE_FILE": ""}):
            self.assertEqual(local_config.voice_file(), REPO_ROOT / "docs" / "VOICE.md")
        mine = self.home / "mine.md"
        mine.write_text("my voice")
        with mock.patch.dict(os.environ, {"OLIVERCODE_VOICE_FILE": str(mine)}):
            self.assertEqual(local_config.voice_file(), mine)

    def test_a_missing_owner_file_falls_back_to_the_shipped_voice(self):
        with mock.patch.dict(os.environ, {"OLIVERCODE_VOICE_FILE": str(self.home / "none.md")}):
            self.assertEqual(local_config.voice_file(), REPO_ROOT / "docs" / "VOICE.md")


class TestPlacementDrift(ScratchHome):
    def setUp(self):
        super().setUp()
        self.skills = self.home / ".claude" / "skills"
        self.add_skill("alpha")
        self.add_skill("beta")

    def drift(self):
        return quiet(cmd_health._check_placement_drift, self.oc)

    def link(self, name, target=None):
        self.skills.mkdir(parents=True, exist_ok=True)
        (self.skills / name).symlink_to(target or self.oc / "skills" / name)

    def test_no_claude_skills_folder_is_a_skip(self):
        (passed, failed, skipped), out = self.drift()
        self.assertEqual((passed, failed, skipped), (0, 0, 1))
        self.assertIn("~/.claude/skills/ not present", out)

    def test_a_checkout_nothing_links_to_is_a_warning_and_not_drift(self):
        self.skills.mkdir(parents=True)
        (passed, failed, skipped), out = self.drift()
        self.assertEqual(failed, 0)
        self.assertEqual(skipped, 1)
        self.assertIn("installed OliverCode", out)

    def test_every_skill_linked_passes(self):
        self.link("alpha")
        self.link("beta")
        (passed, failed, skipped), out = self.drift()
        self.assertEqual((passed, failed, skipped), (2, 0, 0))
        self.assertIn("all 2", out)

    def test_a_skill_with_no_link_fails_and_is_named(self):
        self.link("alpha")
        (_, failed, _), out = self.drift()
        self.assertEqual(failed, 1)
        self.assertIn("beta", out)

    def test_a_link_to_another_checkout_fails_and_is_named(self):
        self.link("alpha")
        other = self.tmp / "other"
        other.mkdir()
        self.link("beta", other)
        (_, failed, _), out = self.drift()
        self.assertEqual(failed, 1)
        self.assertIn("pointing elsewhere: beta", out)

    def test_a_dangling_link_to_an_included_skill_fails_once_and_the_all_linked_line_stays_off(self):
        self.link("alpha")
        self.link("beta", self.tmp / "moved")
        (_, failed, _), out = self.drift()
        self.assertEqual(1, failed)
        self.assertEqual(1, out.count("[FAIL]"))
        self.assertNotIn("correctly symlinked", out)

    def test_a_broken_link_fails_and_is_named(self):
        self.link("alpha")
        self.link("beta")
        self.link("stale", self.tmp / "moved")
        (_, failed, _), out = self.drift()
        self.assertEqual(failed, 1)
        self.assertIn("stale", out)
