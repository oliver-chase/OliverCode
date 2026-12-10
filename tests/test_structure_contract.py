"""The structure checker bootstrap copies must pass a freshly bootstrapped repo."""
import shutil
import subprocess
import unittest

from _support import REPO_ROOT, scratch_repo, temp_dir

CHECKER = REPO_ROOT / "core" / "templates" / "project" / "scripts" / "check-structure-contract.mjs"


@unittest.skipUnless(shutil.which("node") and shutil.which("git"), "needs node and git")
class TestStructureContract(unittest.TestCase):
    def setUp(self):
        self.repo = scratch_repo(temp_dir(self, "structure-contract-"))
        (self.repo / ".github" / "workflows").mkdir(parents=True)
        (self.repo / ".github" / "workflows" / "ci.yml").write_text("name: ci\n")

    def run_checker(self):
        return subprocess.run(["node", str(CHECKER)], cwd=self.repo, capture_output=True, text=True)

    def test_a_clean_repo_passes(self):
        result = self.run_checker()
        self.assertEqual(0, result.returncode, result.stderr)

    def test_a_package_script_that_git_does_not_track_fails(self):
        (self.repo / "scripts").mkdir()
        (self.repo / "scripts" / "x.sh").write_text("echo x\n")
        (self.repo / "package.json").write_text('{"scripts": {"a": "bash scripts/x.sh"}}')
        result = self.run_checker()
        self.assertEqual(1, result.returncode)
        self.assertIn("not git-tracked", result.stderr)

