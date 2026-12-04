"""Tests for repo_gates.hook_problems() and _install_hook_pair() in scripts/lib/cmd_fleet.py.

When core.hooksPath is unset or points elsewhere, or the hook is missing, not executable or the wrong variant, git runs weaker
gates or none and says nothing. `olivercode health` is the detector for OliverCode and each adopted repo, so it must not report OK then.
"""

import os
import shutil
import subprocess
import unittest
from datetime import date, timedelta
from unittest import mock

from _support import REPO_ROOT, git, load_script, quiet, scratch_repo, temp_dir

TEMPLATES = REPO_ROOT / "core" / "templates" / "project"
launcher = load_script("scripts/olivercode", "olivercode_launcher")
from lib import cmd_fleet, cmd_install  # noqa: E402  (load_script put scripts/ on the path)
repo_gates = load_script("scripts/lib/repo_gates.py")
from lib import health_checks, placement  # noqa: E402


class TestHookProblems(unittest.TestCase):
    def setUp(self):
        self.repo = temp_dir(self, "olivercode-hookhealth-")
        scratch_repo(self.repo)
        self.hooks = self.repo / ".githooks"

    def install(self, private=False):
        cmd_fleet._install_hook_pair(self.repo, TEMPLATES, private_repo=private)

    def problems(self, private=False):
        return repo_gates.hook_problems(self.repo, TEMPLATES, private)

    def commit_hooks(self):
        self.install()
        git(self.repo, "config", "core.hooksPath", ".githooks")
        git(self.repo, "add", ".githooks")
        git(self.repo, "commit", "-qn", "-m", "hooks")

    def test_a_hand_edited_tracked_hook_is_flagged_dirty(self):
        self.commit_hooks()
        self.assertEqual([], self.problems())
        with open(self.hooks / "pre-push", "a") as f:
            f.write("# hand edit\n")
        self.assertIn("pre-push is tracked but differs from HEAD", " ".join(self.problems()))

    def test_a_committed_hook_that_differs_from_the_template_is_flagged(self):
        self.commit_hooks()
        with open(self.hooks / "pre-push", "a") as f:
            f.write("# drift\n")
        git(self.repo, "commit", "-qan", "-m", "drift")
        self.assertEqual(["pre-push diverges from the pre-push template"], self.problems())

    def test_the_committed_blob_is_what_is_compared(self):
        self.commit_hooks()
        with open(self.hooks / "pre-push", "a") as f:
            f.write("# drift\n")
        git(self.repo, "commit", "-qan", "-m", "drift")
        shutil.copy(TEMPLATES / "pre-push", self.hooks / "pre-push")
        self.assertIn("differs from HEAD", " ".join(self.problems()))
        self.assertEqual([], repo_gates.hook_problems(self.repo, TEMPLATES, False, committed=False))

    def test_unset_hooks_path_is_reported(self):
        self.assertIn("unset", self.problems()[0])

    def test_hooks_path_pointed_away_from_githooks_is_reported(self):
        self.install()
        git(self.repo, "config", "core.hooksPath", ".git/hooks")
        self.assertIn("never run", self.problems()[0])

    def test_an_absolute_hooks_path_is_reported_even_when_it_names_githooks(self):
        self.install()
        git(self.repo, "config", "core.hooksPath", str(self.hooks))
        self.assertIn("is the absolute path", self.problems()[0])

    def test_missing_directory_is_reported(self):
        git(self.repo, "config", "core.hooksPath", ".githooks")
        self.assertIn("does not exist", self.problems()[0])

    def test_empty_directory_is_reported(self):
        git(self.repo, "config", "core.hooksPath", ".githooks")
        self.hooks.mkdir()
        self.assertIn("no pre-commit", self.problems()[0])

    def test_non_executable_hook_is_reported(self):
        self.install()
        (self.hooks / "pre-commit").chmod(0o644)
        self.assertIn("not executable", self.problems()[0])

    def test_diverged_hook_is_reported(self):
        for name in ("pre-commit", "commit-msg"):
            with self.subTest(hook=name):
                self.install()
                (self.hooks / name).write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
                self.assertTrue(any(f"{name} diverges" in p for p in self.problems()), self.problems())

    def test_a_public_repo_running_the_private_hook_is_reported(self):
        self.install(private=True)
        self.assertTrue(any("pre-commit diverges" in p for p in self.problems(private=False)))

    def test_a_missing_pre_push_is_reported(self):
        self.install()
        (self.hooks / "pre-push").unlink()
        self.assertIn("no pre-push", "; ".join(self.problems()))


class TestInstallHookPair(unittest.TestCase):
    """What sync-hooks deploys to each repo, file by file."""

    def setUp(self):
        self.repo = temp_dir(self, "olivercode-hookpair-")
        scratch_repo(self.repo)

    def hook(self, name):
        return (self.repo / ".githooks" / name).read_bytes()

    def test_a_private_repo_gets_the_private_variant_as_its_live_hook(self):
        cmd_fleet._install_hook_pair(self.repo, TEMPLATES, private_repo=True)
        self.assertEqual(self.hook("pre-commit"), (TEMPLATES / "pre-commit-private").read_bytes())
        self.assertFalse((self.repo / ".githooks" / "pre-commit-private").exists())

    def test_a_public_repo_gets_the_public_hook_and_no_private_copy(self):
        cmd_fleet._install_hook_pair(self.repo, TEMPLATES, private_repo=False)
        self.assertEqual(self.hook("pre-commit"), (TEMPLATES / "pre-commit").read_bytes())
        self.assertFalse((self.repo / ".githooks" / "pre-commit-private").exists())

    def test_a_leftover_private_copy_is_deleted_on_either_variant(self):
        for private in (True, False):
            with self.subTest(private=private):
                (self.repo / ".githooks").mkdir(exist_ok=True)
                (self.repo / ".githooks" / "pre-commit-private").write_text("old\n")
                cmd_fleet._install_hook_pair(self.repo, TEMPLATES, private_repo=private)
                self.assertFalse((self.repo / ".githooks" / "pre-commit-private").exists())

    def test_both_variants_get_an_executable_pre_push_and_commit_msg(self):
        for private in (True, False):
            with self.subTest(private=private):
                shutil.rmtree(self.repo / ".githooks", ignore_errors=True)
                cmd_fleet._install_hook_pair(self.repo, TEMPLATES, private_repo=private)
                for name in ("pre-push", "commit-msg"):
                    self.assertEqual(self.hook(name), (TEMPLATES / name).read_bytes())
                    self.assertTrue(os.access(self.repo / ".githooks" / name, os.X_OK))

    def test_a_dangling_pre_commit_link_counts_as_gates_that_do_not_run(self):
        hooks = self.repo / ".githooks"
        hooks.mkdir(exist_ok=True)
        os.symlink("../missing/pre-commit", hooks / "pre-commit")
        git(self.repo, "config", "core.hooksPath", ".githooks")
        self.assertTrue(repo_gates.has_gates(self.repo))
        self.assertIn("holds no pre-commit file", repo_gates.gate_problem(self.repo))

    def test_gate_problem_names_an_unset_hooks_path_and_clears_after_install(self):
        self.assertIn("core.hooksPath is unset", repo_gates.gate_problem(self.repo))
        cmd_fleet._install_hook_pair(self.repo, TEMPLATES, private_repo=False)
        self.assertEqual("", repo_gates.gate_problem(self.repo))


class TestSessionNotesForStoppedGates(unittest.TestCase):
    """An unset core.hooksPath fails health and a note in the session, so policy cannot turn off silently."""

    def test_unset_hooks_path_fails_health_and_the_session_names_the_fix(self):
        session_check = load_script("scripts/hooks/session_check.py", "session_check_510")
        repo = temp_dir(self, "olivercode-stopped-gates-", resolve=True)
        scratch_repo(repo)
        cmd_fleet._install_hook_pair(repo, TEMPLATES, private_repo=False)
        claude = temp_dir(self, "olivercode-claude-")
        quiet_helpers = {name: mock.patch.object(session_check, name, return_value=[])
                         for name in ("placement_notes", "gh_notes", "checkout_notes")}  # the checkout under test is this worktree, which trails origin/main whenever main moves
        for patcher in quiet_helpers.values():
            patcher.start()
            self.addCleanup(patcher.stop)
        self.assertEqual([], session_check.notes(repo, claude), "gates are on, so nothing to say")
        self.assertEqual("", health_checks.stopped_hook(repo, REPO_ROOT, private=False))

        (repo / "QUALITY_BASELINE.md").write_text("adopted\n")
        git(repo, "config", "--unset", "core.hooksPath")
        self.assertNotEqual("", health_checks.stopped_hook(repo, REPO_ROOT, private=False))
        with mock.patch.object(health_checks, "OC_ROOT", REPO_ROOT), \
                mock.patch.object(health_checks, "install_linked", return_value=True), \
                mock.patch.object(health_checks.repo_gates, "hook_templates", wraps=repo_gates.hook_templates) as built:
            _, out = quiet(health_checks._check_standards, REPO_ROOT, {"notes": repo, "more": repo, "third": repo})
        self.assertEqual(1, built.call_count)
        self.assertEqual(3, out.count(": hooks: core.hooksPath is unset"))
        self.assertIn("[FAIL] notes: hooks:", out)
        self.assertIn(f"Fix: olivercode sync-hooks {repo} --commit --story N", out)
        with mock.patch.object(health_checks, "install_linked", return_value=False):
            _, out = quiet(health_checks._check_standards, REPO_ROOT, {"notes": repo})
        self.assertIn("[WARN] install has not linked this checkout", out)
        self.assertNotIn(": hooks:", out)
        note = " ".join(session_check.notes(repo, claude))
        self.assertIn("core.hooksPath is unset", note)
        self.assertIn("olivercode sync-hooks", note)


class TestRepoStandards(unittest.TestCase):
    """Health names each standard an adopted repo misses, honors a recorded exception and changes nothing (#1600)."""

    REQUIREMENTS = ("ignore", "validation", "managed-files", "permission-policy", "hooks", "tests", "branches")

    def setUp(self):
        root = temp_dir(self, "olivercode-standards-", resolve=True)
        self.repo = scratch_repo(root / "widgets")
        quiet(launcher.command_bootstrap, REPO_ROOT, self.repo, False)
        (self.repo / "CLAUDE.md").write_text("Run `bash scripts/validate.sh` before every commit.\n")
        quiet(launcher.command_policy, ["init", str(self.repo)])
        cmd_fleet._install_hook_pair(self.repo, TEMPLATES, private_repo=False)
        (self.repo / "tests").mkdir()
        (self.repo / "tests" / "test_widgets.py").write_text("")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qn", "-m", "widgets")
        self.branch = git(self.repo, "branch", "--show-current").stdout.strip()
        origin = scratch_repo(root / "origin.git", bare=True, branch=self.branch)
        git(self.repo, "remote", "add", "origin", str(origin))
        git(self.repo, "push", "-q", "--no-verify", "origin", self.branch)
        self.root = root
        config = placement.Config(root=root, worktrees=root / "_worktrees", archive=root / "_archive", watch=[], allow=[])
        # These tests name file standards only. The board and delete-on-merge reads have their own tests (#1834), so GitHub is not read here.
        for patcher in (mock.patch.object(health_checks, "install_linked", return_value=True),
                        mock.patch.object(health_checks, "_github_gaps", return_value=[]),
                        mock.patch.object(placement, "config", return_value=config)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def check(self, private=None):
        return quiet(health_checks._check_standards, REPO_ROOT, private or {})

    def break_all(self):
        (self.repo / ".gitignore").write_text(".env\n*.key\n")
        (self.repo / "QUALITY_BASELINE.md").write_text("edited\n")
        (self.repo / ".olivercode" / "policy.json").unlink()
        git(self.repo, "config", "--unset", "core.hooksPath")
        (self.repo / "scripts" / "validate.sh").unlink()
        git(self.repo, "rm", "-q", "tests/test_widgets.py")
        git(self.repo, "push", "-q", "--no-verify", "origin", "HEAD:refs/heads/story/9-stray")

    def lines(self, out):
        return [line for line in out.splitlines() if "widgets: " in line]

    def test_an_adopted_repo_under_repo_root_that_meets_every_standard_prints_no_gap(self):
        result, out = self.check()
        self.assertEqual([], self.lines(out), out)
        self.assertEqual(0, result[1], out)

    def test_each_gap_gets_one_line_with_the_repo_the_requirement_and_the_fix(self):
        self.break_all()
        result, out = self.check()
        found = self.lines(out)
        self.assertEqual(len(self.REQUIREMENTS), len(found), out)
        for requirement in self.REQUIREMENTS:
            (line,) = [text for text in found if f"[FAIL] widgets: {requirement}: " in text]
            self.assertIn(". Fix: ", line)
        for fix in (f"olivercode bootstrap {self.repo}", f"olivercode policy init {self.repo}", "olivercode sync-hooks",
                    "add a test for the code that matters most to widgets"):
            self.assertIn(fix, out)
        (branches,) = [text for text in found if "[FAIL] widgets: branches: " in text]
        self.assertIn(f"origin has branches besides {self.branch}: story/9-stray (not safe to delete: merged into {self.branch}, and clean keeps it). Fix: ", branches)
        with mock.patch.object(placement, "_open_pr", return_value=False):
            _, out = self.check()
        self.assertIn(f"story/9-stray (safe to delete: merged into {self.branch})", out)
        self.assertEqual(len(self.REQUIREMENTS), result[1])

    def test_a_branch_check_that_cannot_reach_origin_is_skipped_and_not_passed(self):
        git(self.repo, "remote", "set-url", "origin", str(self.root / "gone.git"))
        result, out = self.check()
        (line,) = self.lines(out)
        self.assertIn("[WARN] widgets: branches: origin cannot be reached, so the branch check is skipped. Fix: git -C ", line)
        self.assertEqual((1, 0, 1), result, out)  # OliverCode's own checkout passes; the widgets repo is skipped, not passed
        git(self.repo, "remote", "remove", "origin")
        self.assertEqual((1, 0, 1), self.check()[0])

    def test_the_printed_commands_close_the_ignore_and_validation_naming_gaps(self):
        (self.repo / ".gitignore").write_text("*.key")  # no final newline
        (self.repo / "CLAUDE.md").write_text("Rules.")
        _, out = self.check()
        fixes = [line.split(". Fix: ", 1)[1] for line in self.lines(out)]
        self.assertEqual(2, len(fixes), out)
        for fix in fixes:
            subprocess.run(["sh", "-c", fix], check=True)
        self.assertEqual([], self.lines(self.check()[1]))

    def test_only_the_repos_gitignore_counts_for_the_ignore_requirement(self):
        (self.repo / ".gitignore").write_text("*.key\n.secrets/*\n*.pem\n!credentials.pem\n")
        (self.repo / ".git" / "info").mkdir(exist_ok=True)
        (self.repo / ".git" / "info" / "exclude").write_text(".env\n")
        excludes = self.root / ".gitignore"  # a machine's excludes file may carry the same name
        excludes.write_text(".env.local\n")
        git(self.repo, "config", "core.excludesFile", str(excludes))
        (line,) = self.lines(self.check()[1])
        self.assertIn("widgets: ignore: git does not ignore .env.local, .env, credentials.pem. Fix: ", line)

    def test_an_exception_not_yet_expired_prints_as_exception_and_fails_nothing(self):
        (self.repo / ".olivercode" / "policy.json").unlink()
        git(self.repo, "rm", "-q", "tests/test_widgets.py")
        contract = self.repo / "docs" / "repo-structure-contract.md"
        base = contract.read_text() + "\n## Contract exceptions\n\n"
        contract.write_text(base + f"- permission-policy: not needed yet. Expires {date.today()}\n- tests: no test yet. Expires {date.today()}\n")
        result, out = self.check()
        self.assertEqual(2, len(self.lines(out)), out)
        self.assertIn("[EXCEPTION] widgets: permission-policy: not needed yet", out)
        self.assertIn("[EXCEPTION] widgets: tests: no test yet", out)
        self.assertEqual(0, result[1], out)
        expired = date.today() - timedelta(days=1)
        contract.write_text(base + f"- permission-policy: not needed yet. Expires {expired}\n- tests: no test yet. Expires {expired}\n")
        result, out = self.check()
        self.assertIn("[FAIL] widgets: permission-policy", out)
        self.assertIn("[FAIL] widgets: tests", out)
        self.assertEqual(2, result[1])

    def test_a_repo_that_did_not_adopt_gets_one_information_line(self):
        self.break_all()
        (self.repo / "QUALITY_BASELINE.md").unlink()
        for private in ({}, {"widgets": self.repo}):
            result, out = self.check(private)
            (line,) = self.lines(out)
            self.assertIn("[INFO] widgets: no QUALITY_BASELINE.md", line)
            self.assertEqual(0, result[1], out)

    def test_health_changes_no_file_or_commit_and_names_no_past_commit(self):
        self.break_all()

        def state():
            files = {p.relative_to(self.repo): p.read_bytes() for p in self.repo.rglob("*") if p.is_file() and ".git" not in p.parts}
            return files, git(self.repo, "rev-parse", "HEAD").stdout, git(self.repo, "config", "--local", "--list").stdout

        before = state()
        _, out = self.check()
        self.assertEqual(before, state())
        self.assertEqual(len(self.REQUIREMENTS), len(self.lines(out)), out)
        self.assertNotIn("story reference", out)


class TestMissingJobs(unittest.TestCase):
    """A job install schedules that is not loaded is named by health, maintain and the session start, and a loaded one prints nothing (#1597)."""

    def run_with(self, loaded, real=True):
        for patcher in (mock.patch.object(cmd_install, "real_home", return_value=real),
                        mock.patch.object(health_checks, "install_linked", return_value=True),
                        mock.patch.object(health_checks.launchd, "loaded", side_effect=lambda label: label in loaded),
                        mock.patch.dict(os.environ, {"OLIVERCODE_HEADLESS": ""})):
            patcher.start()
            self.addCleanup(patcher.stop)
        return load_script("scripts/hooks/session_check.py", "session_check_1597")

    def test_a_missing_job_gets_one_line_with_what_stops_and_the_command(self):
        session_check = self.run_with({"com.olivercode.gh-replay"})
        (note,) = session_check.job_notes()
        for text in ("daily maintenance job is not loaded", "stops updating itself", "`olivercode maintain --schedule`"):
            self.assertIn(text, note)
        self.assertNotIn("\n", note)
        self.assertEqual(note, session_check.payload([note], [note])["systemMessage"])
        result, out = quiet(health_checks._check_scheduled_jobs, temp_dir(self))
        self.assertEqual((0, 1, 0), result)
        self.assertIn(f"[FAIL] {note[:-1]}", out)
        with mock.patch.dict(os.environ, {"OLIVERCODE_HEADLESS": "1"}):
            self.assertEqual([], session_check.job_notes())

    def test_loaded_jobs_and_a_machine_with_none_scheduled_print_nothing(self):
        session_check = self.run_with({"com.olivercode.gh-replay", "com.olivercode.maintain"})
        self.assertEqual([], session_check.job_notes())
        self.assertEqual(((0, 0, 0), ""), quiet(health_checks._check_scheduled_jobs, temp_dir(self)))
        with mock.patch.object(cmd_install, "real_home", return_value=False), mock.patch.object(health_checks.launchd, "loaded") as asked:
            self.assertEqual([], session_check.job_notes())
        asked.assert_not_called()
