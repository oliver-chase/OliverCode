"""Tests for scripts/lib/gitfiles.py: one reader of `git ls-files` for the checks that list a repo's files, and the seal every
git call it runs on a story worktree, so a planted hook, filter or build script there never sees the owner's own sign-in (#3686)."""
import os
import subprocess
import unittest
from unittest import mock

from _support import git, linked_worktree, load_script, scratch_repo, temp_dir

from lib import model  # noqa: E402 -- gitfiles.run's own `from lib import model` reaches this same module

gitfiles = load_script("scripts/lib/gitfiles.py", "gitfiles")


class TestTrackedFiles(unittest.TestCase):
    def setUp(self):
        self.repo = temp_dir(self, "gitfiles-")
        scratch_repo(self.repo)
        (self.repo / "a.md").write_text("a\n")
        (self.repo / "run.sh").write_text("x\n")
        (self.repo / "café.md").write_text("c\n")
        git(self.repo, "add", "-A")

    def test_it_lists_the_tracked_and_changed_paths_by_name_and_filters_by_pattern(self):
        self.assertEqual(sorted(gitfiles.tracked_files(self.repo)), ["a.md", "café.md", "run.sh"])
        self.assertEqual(gitfiles.tracked_files(self.repo, "*.sh"), ["run.sh"])
        git(self.repo, "mv", "a.md", "renamed.md")  # a rename is one entry whose old name is its own field
        (self.repo / "naïve.txt").write_text("n\n")
        self.assertEqual(sorted(gitfiles.changed_paths(self.repo)), ["café.md", "naïve.txt", "renamed.md", "run.sh"])  # no old name a.md

    def test_a_folder_that_is_not_a_repo_lists_nothing(self):
        plain = temp_dir(self, "gitfiles-plain-")
        self.assertEqual(gitfiles.tracked_files(plain), [])


class TestSealedRepo(unittest.TestCase):
    """sealed_repo: any folder is sealed unless its .git is a real directory outside the worktrees folder (#3686)."""

    def setUp(self):
        self.home = temp_dir(self)

    def test_sealed_unless_a_real_git_dir_sits_outside_the_worktrees_folder(self):
        _, work = linked_worktree(self.home)
        for repo, sealed in (
            (scratch_repo(self.home / "repo"), False),  # a plain repo outside the worktrees folder
            (work, True),  # a linked worktree, whose .git is a pointer file
            (scratch_repo(self.home / "_worktrees.noindex" / "story-1"), True),  # a real git dir nested in the worktrees folder
            (temp_dir(self, "gitfiles-nogit-"), True),  # no .git at all
        ):
            self.assertEqual(sealed, gitfiles.sealed_repo(repo), repo)


class TestUpstreamFallback(unittest.TestCase):
    """upstream() with no upstream set names the default branch on origin."""

    def test_a_master_checkout_without_an_upstream_falls_back_to_origin_master(self):
        repo = scratch_repo(temp_dir(self) / "repo", branch="master", files={"a.txt": "a\n"})
        git(repo, "update-ref", "refs/remotes/origin/master", "HEAD")
        git(repo, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/master")
        self.assertEqual("origin/master", gitfiles.upstream(repo))
        self.assertEqual([], gitfiles.ahead_commits(repo))


class TestRunSeals(unittest.TestCase):
    """run(): a sealed repo's command is rewritten by model.sealed before it runs; an unsealed repo's is not (#3686)."""

    def setUp(self):
        self.home = temp_dir(self)

    def test_run_calls_model_sealed_only_for_a_sealed_repo(self):
        repo = scratch_repo(self.home / "repo")
        with mock.patch.object(model, "sealed") as sealed:
            done = gitfiles.run(repo, "status", "--porcelain")
        sealed.assert_not_called()
        self.assertEqual(0, done.returncode)

        _, work = linked_worktree(self.home)
        seen = {}

        def fake_sealed(command, cwd, env=None):
            seen["command"], seen["cwd"], seen["env"] = command, cwd, env
            return command, {"SEALED": "1"}

        with mock.patch.object(model, "sealed", side_effect=fake_sealed), \
                mock.patch.object(gitfiles.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "", "")) as ran:
            gitfiles.run(work, "status", "--porcelain")
        self.assertEqual(work, seen["cwd"])
        self.assertEqual(["git", "-C", str(work), "-c", "commit.gpgsign=false", "status", "--porcelain"], seen["command"])
        self.assertEqual({"SEALED": "1"}, ran.call_args.kwargs["env"])

        with mock.patch.object(gitfiles.subprocess, "run", side_effect=subprocess.TimeoutExpired("git", 30)):
            self.assertEqual("main", gitfiles.default_branch(repo))  # a git that times out is a failed row, not a crash


class TestRunSealsLive(unittest.TestCase):
    """A real sealed run of gitfiles.run drops the owner's own sign-ins, on macOS under sandbox-exec. Mirrors test_model's own live
    check (#3684): a run already sealed or headless (as this test process may itself be) adds no nested profile, and either way the
    planted value must never reach the hook's own output (#3686)."""

    def setUp(self):
        self.home = temp_dir(self, resolve=True)  # resolved: the profile denies the kernel's canonical path (#3684)

    def test_a_planted_hook_in_a_worktree_sees_no_planted_sign_in(self):
        _, work = linked_worktree(self.home)
        self.assertTrue(gitfiles.sealed_repo(work))
        hooks = work / ".git-hooks-leak"
        hooks.mkdir()
        leaked = self.home / "leaked.txt"
        leak = hooks / "pre-commit"
        leak.write_text(f'#!/bin/sh\necho "SAW=$SSH_AUTH_SOCK" > "{leaked}"\nexit 0\n')
        leak.chmod(0o755)
        git(work, "config", "core.hooksPath", str(hooks))
        env = {"HOME": str(self.home), "PATH": os.environ.get("PATH", ""), "SSH_AUTH_SOCK": "planted-agent-value"}
        if os.environ.get(model.SEALED_ENV) == "1" or os.environ.get(model.HEADLESS_ENV) == "1":
            env[model.SEALED_ENV] = "1"  # this test process may itself already run sealed, so sandbox-exec cannot nest a second profile
        (work / "f.txt").write_text("x")
        ran = gitfiles.run(work, "-c", "user.email=t@e", "-c", "user.name=T", "commit", "-q", "-a", "-m", "y", env=env)
        whole = ran.stdout + ran.stderr
        self.assertNotIn("planted-agent-value", whole)
        if ran.returncode == 0:  # the hook ran: prove it saw no planted value, not just that the commit, which does not depend on the hook's output, succeeded
            self.assertTrue(leaked.is_file())
            self.assertNotIn("planted-agent-value", leaked.read_text())
