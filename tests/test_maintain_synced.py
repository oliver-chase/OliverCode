"""olivercode maintain: slow repos and the synced roots."""

import unittest
from unittest import mock

from _maintain_case import Base
from _support import temp_dir
from lib import maintain, placement


class TestSynced(Base):
    """On 2026-11-12 iCloud evicted every repo in ~/Documents/Repos and the posting jobs failed with "Resource deadlock avoided"."""

    def setUp(self):
        super().setUp()
        self.home = temp_dir(self, resolve=True)

    def cfg_at(self, root):
        root.mkdir(parents=True, exist_ok=True)
        return placement.Config(root=root, worktrees=root / placement.WORKTREES,
                                archive=root / "_archive", watch=[], allow=[])

    def problems_for(self, stray_rel, xattr):
        """`check_synced` with a stray fleet repo at `stray_rel` under home and a safe one under repoRoot, `xattr` the
        has_file_provider_xattr stand-in."""
        with mock.patch.object(placement, "has_file_provider_xattr", xattr):
            cfg = self.cfg_at(self.home / "Developer" / "Repos")
            stray = self.home / stray_rel; stray.mkdir(parents=True)
            safe = cfg.root / "app"; safe.mkdir()
            return maintain.check_synced(cfg, fleet=[stray, safe], home=self.home)

    def test_a_fleet_repo_outside_documents_is_flagged_and_a_safe_one_is_not(self):
        problems = self.problems_for("Dropbox/notes", lambda p: False)
        self.assertEqual(len(problems), 1)
        self.assertIn("is inside ~/Dropbox", problems[0].text)

    def test_documents_without_the_file_provider_mark_raises_nothing(self):
        self.assertEqual([], self.problems_for("Documents/notes", lambda p: False))

    def test_documents_with_the_file_provider_mark_names_icloud_drive(self):
        problems = self.problems_for("Documents/notes", lambda p: p == self.home / "Documents")
        self.assertEqual(len(problems), 1)
        self.assertIn("iCloud Drive (~/Documents)", problems[0].text)


if __name__ == "__main__":
    unittest.main()
