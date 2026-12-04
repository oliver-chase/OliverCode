"""Direct tests for the launcher's discover command.

Every test runs against a scratch checkout and a scratch HOME. Nothing reaches the network, and
git reads no machine config (tests/_support.py).
"""

import unittest

from _fleet_case import ScratchHome
from _support import git, load_script, scratch_repo, quiet

launcher = load_script("scripts/olivercode", "olivercode_launcher")


class TestCommandDiscover(ScratchHome):
    def setUp(self):
        super().setUp()
        self.fleet = self.tmp / "fleet"
        self.fleet.mkdir()

    def discover(self, *roots):
        return quiet(launcher.command_discover, self.oc, list(roots))

    def test_reports_each_repo_with_its_rules_file_and_hooks_state(self):
        governed = scratch_repo(self.fleet / "governed")
        (governed / "CLAUDE.md").write_text("rules\n")
        git(governed, "config", "core.hooksPath", ".githooks")
        bare = scratch_repo(self.fleet / "bare")
        (bare / "AGENTS.md").write_text("rules\n")
        code, out = self.discover(self.fleet)
        self.assertEqual(code, 0)
        self.assertRegex(out, r"governed\s+rules=CLAUDE\.md\s+hooksPath=\.githooks")
        self.assertRegex(out, r"bare\s+rules=AGENTS\.md\s+hooksPath=unset\s+<- ungoverned")

    def test_skips_a_linked_worktree(self):
        scratch_repo(self.fleet / "real")
        wt = self.fleet / "real-wt"  # outside _worktrees, which discovery prunes before it reaches a .git file
        wt.mkdir()
        (wt / ".git").write_text("gitdir: ../real/.git/worktrees/real-wt\n")
        _, out = self.discover(self.fleet)
        self.assertNotIn("real-wt", out)

    def test_skips_the_framework_checkout_and_vendored_noise(self):
        scratch_repo(self.oc)
        scratch_repo(self.fleet / "node_modules" / "dep")
        scratch_repo(self.fleet / "real")
        _, out = self.discover(self.oc.parent)
        self.assertRegex(out, r"(?m)^\s+real\s+rules=")
        self.assertNotRegex(out, r"(?m)^\s+dep\s+rules=")
        self.assertNotRegex(out, r"(?m)^\s+oc\s+rules=")

    def test_no_repos_fails_and_names_the_roots(self):
        code, out = self.discover(self.fleet)
        self.assertEqual(code, 1)
        self.assertIn(f"No git repositories found under: {self.fleet}", out)

    def test_never_changes_a_repo(self):
        repo = scratch_repo(self.fleet / "widgets")
        before = git(repo, "status", "--porcelain").stdout
        self.discover(self.fleet)
        self.assertEqual(git(repo, "status", "--porcelain").stdout, before)
        self.assertFalse((repo / ".githooks").exists())


if __name__ == "__main__":
    unittest.main()
