"""olivercode maintain: slow repos and the synced roots."""

import subprocess
import unittest
from unittest import mock

from _maintain_case import Base
from _support import git, scratch_repo, temp_dir
from lib import hygiene, maintain, placement


class TestSlowRepo(Base):
    def test_a_git_call_that_times_out_skips_the_repo_and_does_not_stop_the_run(self):
        scratch_repo(self.root / "app")
        slow = subprocess.TimeoutExpired(["git"], 60)
        with mock.patch.object(hygiene.subprocess, "run", side_effect=slow):
            self.assertEqual([], hygiene.stray_copies(self.root / "app"))
            self.assertEqual([], maintain.check_copies(self.cfg, True))


class TestSyncedRoot(Base):
    def synced(self):
        root = self.root / "Dropbox" / "Repos"
        root.mkdir(parents=True)
        p = mock.patch("pathlib.Path.home", return_value=self.root)
        p.start()
        self.addCleanup(p.stop)
        repo = root / "app"
        scratch_repo(repo)
        (repo / "a.txt").write_text("a")
        git(repo, "add", "."); git(repo, "commit", "-q", "-m", "x")
        cfg = placement.Config(root=root, worktrees=root / placement.WORKTREES,
                               archive=root / "_archive", watch=[], allow=[])
        return repo, cfg

    def test_stray_git_folders_are_removed_or_archived_and_an_object_store_is_kept(self):
        repo, cfg = self.synced()
        maintain.check_git_sync(cfg, True)
        (repo / ".git 2").mkdir()
        (repo / ".git 3").mkdir()
        (repo / ".git 3" / "index 7").write_text("old index")
        (repo / ".git 4" / "objects").mkdir(parents=True)
        archived = cfg.archive / "stray-copies" / "app"
        (archived / ".git 3").mkdir(parents=True)  # the name is already taken by an earlier archive
        (archived / ".git 3" / "index 7").write_text("earlier")
        maintain.check_git_sync(cfg, True)
        self.assertTrue((repo / ".git 4" / "objects").is_dir())
        self.assertFalse((repo / ".git 2").exists())
        self.assertEqual("earlier", (archived / ".git 3" / "index 7").read_text())
        self.assertEqual("old index", (archived / ".git 3.1" / "index 7").read_text())
        self.assertEqual(1, git(repo, "log", "--oneline").stdout.count("\n"))


class TestSynced(Base):
    """On 2026-11-12 iCloud evicted every repo in ~/Documents/Repos and the posting jobs failed with "Resource deadlock avoided"."""

    def setUp(self):
        super().setUp()
        self.home = temp_dir(self, resolve=True)
        p = mock.patch.object(placement, "has_file_provider_xattr", return_value=False)
        p.start()
        self.addCleanup(p.stop)

    def cfg_at(self, root):
        root.mkdir(parents=True, exist_ok=True)
        return placement.Config(root=root, worktrees=root / placement.WORKTREES,
                                archive=root / "_archive", watch=[], allow=[])

    def test_a_fleet_repo_in_documents_is_flagged_and_a_safe_one_is_not(self):
        cfg = self.cfg_at(self.home / "Developer" / "Repos")
        stray = self.home / "Documents" / "notes"; stray.mkdir(parents=True)
        safe = cfg.root / "app"; safe.mkdir()
        problems = maintain.check_synced(cfg, fleet=[stray, safe], home=self.home)
        self.assertEqual(len(problems), 1)
        self.assertIn("~/Developer/Repos/notes", problems[0].text)


if __name__ == "__main__":
    unittest.main()
