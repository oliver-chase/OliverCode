"""The scratch folders and config the maintain tests share."""

import os
import sys
import unittest
from unittest import mock

from _support import REPO_ROOT, git, scratch_repo, temp_dir

sys.path.insert(0, str(REPO_ROOT / "scripts"))
sys.path.insert(0, str(REPO_ROOT / "scripts" / "lib"))  # lib.main_checkout imports repo_gates by its bare name
from lib import maintain, placement  # noqa: E402


class Base(unittest.TestCase):
    def setUp(self):
        self.home = temp_dir(self)
        self.root = temp_dir(self)
        self.claude = temp_dir(self)
        for p in (mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(self.home), "OLIVERCODE_FAILURE_LOG": str(self.home / "failures.log"),
                                              "OLIVERCODE_SESSIONS_DIR": str(self.home / "sessions")}),
                  mock.patch.object(maintain, "claude_dir", return_value=self.claude),
                  # so no test sweeps the real checkout
                  mock.patch.object(maintain, "OC_ROOT", temp_dir(self))):
            p.start(); self.addCleanup(p.stop)
        self.cfg = placement.Config(root=self.root, worktrees=self.root / placement.WORKTREES,
                                    archive=self.root / "_archive", watch=[], allow=[])

    def origin_and_work(self, name, text):
        """A bare origin on main and a work clone of it, in a fresh folder, with one pushed commit that writes NAME as TEXT."""
        base = temp_dir(self)
        origin = base / "origin.git"
        scratch_repo(origin, bare=True, branch="main")
        work = base / "work"
        scratch_repo(work, branch="main")
        git(work, "remote", "add", "origin", str(origin))
        (work / name).write_text(text)
        git(work, "add", "."); git(work, "commit", "-q", "-m", "one"); git(work, "push", "-q", "origin", "main")
        return origin, work

    @staticmethod
    def stub_checks(keep=()):
        """The patches for mock.patch.multiple: every maintain check returns nothing, except the names in `keep`."""
        return {n: mock.Mock(return_value=[]) for n in dir(maintain) if n.startswith("check_") and n not in keep}
