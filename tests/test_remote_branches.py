"""Remote branches (#657): `clean --apply` deletes the merged origin branches and keeps the rest. Each test runs against a real bare origin."""

import subprocess
import sys
import unittest
from unittest import mock

from _support import REPO_ROOT, git, scratch_repo, temp_dir

sys.path.insert(0, str(REPO_ROOT / "scripts"))
from lib import placement  # noqa: E402


def make_pair(case):
    """A Repos root with a clone `work` whose bare origin holds main. Returns (root, work, origin)."""
    base = temp_dir(case, resolve=True)
    root = base / "Repos"
    root.mkdir()
    origin = scratch_repo(base / "origin.git", bare=True)
    work = scratch_repo(root / "work", branch="main")
    git(work, "remote", "add", "origin", str(origin))
    git(work, "commit", "--allow-empty", "-q", "-m", "init")
    git(work, "push", "-q", "origin", "main")
    git(work, "remote", "set-head", "origin", "main")
    return root, work, origin


def push_branch(work, name, merged):
    """A branch on origin at main's commit (merged), or one commit ahead of it (not merged)."""
    if merged:
        git(work, "push", "-q", "origin", f"main:refs/heads/{name}")
        return
    git(work, "checkout", "-q", "-b", name)
    git(work, "commit", "--allow-empty", "-q", "-m", name)
    git(work, "push", "-q", "origin", name)
    git(work, "checkout", "-q", "main")


def origin_branches(origin):
    return set(git(origin, "for-each-ref", "--format=%(refname:short)", "refs/heads").stdout.split())


def config(root):
    return placement.Config(root=root, worktrees=root / "_worktrees", archive=root / "_archive", watch=[], allow=[])


class RemoteCase(unittest.TestCase):
    def setUp(self):
        self.root, self.work, self.origin = make_pair(self)
        self.cfg = config(self.root)
        patch = mock.patch.object(placement, "_open_pr", return_value=False)  # no open pull request, so a merged story/* branch may go (#1045)
        patch.start()
        self.addCleanup(patch.stop)


class CleanRemoteBranches(RemoteCase):
    def test_without_apply_a_merged_branch_is_listed_and_kept(self):
        push_branch(self.work, "story/done", merged=True)
        lines = placement.remote_branches(self.cfg, apply=False)
        self.assertTrue(any("origin/story/done" in line and "run with --apply" in line for line in lines))
        self.assertIn("story/done", origin_branches(self.origin))

    def test_apply_deletes_the_merged_branch_and_keeps_unmerged_and_default(self):
        push_branch(self.work, "story/done", merged=True)
        push_branch(self.work, "story/open", merged=False)
        (self.work / "f.txt").write_text("same")
        git(self.work, "add", "f.txt")
        git(self.work, "commit", "-q", "-m", "on main")
        git(self.work, "checkout", "-q", "-b", "dup", "main~1")
        git(self.work, "cherry-pick", "-x", "main")  # the same change as a different commit; refresh-engine is kept only as the engineBranch
        git(self.work, "push", "-q", "origin", "main", *(f"dup:refs/heads/{n}" for n in ("story/dup", "refresh-dup", "feature-dup", "refresh-engine")))
        with mock.patch("lib.local_config.setting", return_value="refresh-engine"):
            lines = placement.remote_branches(self.cfg, apply=True)
        self.assertTrue(any(line.startswith("REMOVE") and "origin/story/done" in line for line in lines))
        remaining = origin_branches(self.origin)
        self.assertNotIn("story/done", remaining)
        self.assertEqual({"story/open", "main", "feature-dup", "refresh-engine"}, remaining)

    def test_a_branch_a_worktree_has_checked_out_is_never_deleted(self):
        push_branch(self.work, "story/live", merged=True)
        git(self.work, "worktree", "add", "-q", "-b", "story/live", str(self.root.parent / "wt"), "origin/story/live")
        placement.remote_branches(self.cfg, apply=True)
        self.assertIn("story/live", origin_branches(self.origin))


class CleanRemoteBranchesQAFixes(RemoteCase):
    """A default branch named other than main, a branch that moves on origin mid-run, and a branch already gone."""

    def make_trunk_default(self):
        git(self.work, "push", "-q", "origin", "main:refs/heads/trunk")
        git(self.origin, "symbolic-ref", "HEAD", "refs/heads/trunk")
        git(self.work, "remote", "set-head", "origin", "trunk")

    def test_a_trunk_default_is_never_listed_for_removal(self):
        self.make_trunk_default()
        push_branch(self.work, "story/done", merged=True)
        lines = placement.remote_branches(self.cfg, apply=False)
        self.assertTrue(any("origin/story/done" in line for line in lines))
        self.assertFalse(any(line.startswith("REMOVE work: origin/trunk") for line in lines))
        placement.remote_branches(self.cfg, apply=True)
        remaining = origin_branches(self.origin)
        self.assertNotIn("story/done", remaining)
        self.assertIn("trunk", remaining)

    def test_a_branch_that_moved_on_origin_after_the_merge_check_is_kept(self):
        push_branch(self.work, "story/moved", merged=True)
        real_git = placement.gitfiles.run
        raced = []

        def race(repo, *args, **kw):
            out = real_git(repo, *args, **kw)
            if args[:1] == ("rev-parse",) and not raced:
                # Origin's branch gets a new commit between the merge check and the delete.
                raced.append(True)
                git(self.work, "checkout", "-q", "-B", "tmp", "main")
                git(self.work, "commit", "--allow-empty", "-q", "-m", "moved on origin")
                git(self.work, "push", "-q", "origin", "tmp:refs/heads/story/moved")
                git(self.work, "checkout", "-q", "main")
                git(self.work, "branch", "-q", "-D", "tmp")
            return out

        with mock.patch.object(placement.gitfiles, "run", side_effect=race):
            lines = placement.remote_branches(self.cfg, apply=True)
        self.assertTrue(raced)
        self.assertTrue(any(line.startswith("FAILED") and "story/moved" in line for line in lines))
        self.assertIn("story/moved", origin_branches(self.origin))

    def test_a_branch_already_deleted_on_origin_is_not_reported_as_removed(self):
        push_branch(self.work, "story/gone", merged=True)
        git(self.origin, "update-ref", "-d", "refs/heads/story/gone")
        lines = placement.remote_branches(self.cfg, apply=True)
        self.assertFalse(any("story/gone" in line for line in lines))


class TestRemoteBranches(unittest.TestCase):
    """#1045: only a merged story/* or refresh-* branch is pruned, and never one with an open pull request."""

    def setUp(self):
        base = temp_dir(self, resolve=True)
        self.cfg = config(base / "Repos")
        self.repo = scratch_repo(self.cfg.root / "app", branch="main")
        git(self.repo, "commit", "--allow-empty", "-q", "-m", "x")
        for ref in ("refs/remotes/origin/main", "refs/remotes/origin/story/7", "refs/remotes/origin/feature-x"):
            git(self.repo, "update-ref", ref, "HEAD")

    def test_only_a_merged_story_branch_is_listed(self):
        with mock.patch.object(placement, "_open_pr", return_value=False):
            self.assertEqual(["REMOVE app: origin/story/7 (changes already on origin/main; run with --apply)"], placement.remote_branches(self.cfg))

    def ask_github(self, stdout="0\n", returncode=0, refused=""):
        """The real _open_pr with GitHub's answer faked. Returns its verdict and the mock that stood in for gh."""
        with mock.patch.object(placement.repo_state, "origin", return_value="acme/app"), \
                mock.patch.object(placement.gh_budget, "reserve_call", return_value=refused), \
                mock.patch.object(placement.subprocess, "run",
                                  return_value=subprocess.CompletedProcess([], returncode, stdout, "")) as run:
            verdict = placement._open_pr(self.repo, "story/7")
        return verdict, run

    def test_no_open_pull_request_lets_the_story_branch_go(self):
        verdict, run = self.ask_github("0\n")
        self.assertFalse(verdict)
        self.assertIn("head=acme%3Astory/7", " ".join(run.call_args[0][0]))

    def test_an_open_pull_request_keeps_the_branch(self):
        verdict, _ = self.ask_github("1\n")
        self.assertTrue(verdict)

    def test_a_refused_or_failed_check_keeps_the_branch(self):
        verdict, run = self.ask_github(refused="Try again in 30 seconds.")
        self.assertTrue(verdict)
        run.assert_not_called()
        self.assertTrue(self.ask_github("", returncode=1)[0])

    def test_a_story_branch_with_an_open_pull_request_is_kept(self):
        with mock.patch.object(placement, "_open_pr", return_value=True):
            self.assertEqual([], placement.remote_branches(self.cfg))

    def test_a_worktree_list_git_cannot_read_leaves_every_branch_and_says_so(self):
        real = placement.gitfiles.run
        broken = lambda repo, *args, **kw: subprocess.CompletedProcess([], 1, "", "") if args[:2] == ("worktree", "list") else real(repo, *args, **kw)
        with mock.patch.object(placement, "_open_pr", return_value=False), mock.patch.object(placement.gitfiles, "run", broken):
            self.assertEqual(["FAILED app: could not list its worktrees, so no remote branch was checked"], placement.remote_branches(self.cfg))
