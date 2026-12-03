"""The scratch folders and config the maintain tests share."""

import os
import unittest
from unittest import mock

from _support import load_script, temp_dir

launcher = load_script("scripts/olivercode", "olivercode_launcher")
from lib import maintain, placement  # noqa: E402


class Base(unittest.TestCase):
    def setUp(self):
        self.home = temp_dir(self)
        self.root = temp_dir(self)
        self.claude = temp_dir(self)
        for p in (mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(self.home), "OLIVERCODE_FAILURE_LOG": str(self.home / "failures.log"),
                                              "OLIVERCODE_SESSIONS_DIR": str(self.home / "sessions")}),
                  mock.patch.object(maintain, "claude_dir", return_value=self.claude)):
            p.start(); self.addCleanup(p.stop)
        self.cfg = placement.Config(root=self.root, worktrees=self.root / "_worktrees", archive=self.root / "_archive", watch=[], allow=[])

    @staticmethod
    def stub_checks(keep=()):
        """The patches for mock.patch.multiple: every maintain check returns nothing, except the names in `keep`."""
        return {n: mock.Mock(return_value=[]) for n in dir(maintain) if n.startswith("check_") and n not in keep}
