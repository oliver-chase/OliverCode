"""The size ceiling only warns: the count prints against one number and the exit code is always 0 (#879, #882)."""

import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

from _support import REPO_ROOT, git, quiet, scratch_repo, temp_dir

sys.path.insert(0, str(REPO_ROOT / "scripts"))
from lib import cmd_land, cmd_limits, limits  # noqa: E402


def write(root, rel, lines):
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(f"line {i}\n" for i in range(lines)), encoding="utf-8")


def commit(root, message):
    git(root, "add", "-A")
    git(root, "commit", "-qm", message)


class Repo(unittest.TestCase):
    """A repo of 120 counted lines with the ceiling at 120."""

    @classmethod
    def setUpClass(cls):
        """One repo per class; each test copies it."""
        cls._template = scratch_repo(Path(tempfile.mkdtemp(prefix="olivercode-limits-template-")).resolve() / "r", branch="main")
        cls.addClassCleanup(shutil.rmtree, cls._template.parent, ignore_errors=True)
        write(cls._template, "README.md", 20)
        write(cls._template, "docs/GUIDE.md", 100)
        (cls._template / limits.LIMITS_FILE).write_text(json.dumps({"limit": 120}) + "\n", encoding="utf-8")
        commit(cls._template, "Start (#1)")

    def setUp(self):
        self.root = temp_dir(self) / "r"
        shutil.copytree(self._template, self.root, symlinks=True)

    def run_cmd(self, *argv):
        return quiet(cmd_limits.command_limits, list(argv) + ["--root", str(self.root)])


class TestWarning(Repo):
    def test_a_large_growth_diff_warns_and_still_exits_0(self):
        write(self.root, "scripts/lib/big.py", 400)
        commit(self.root, "Grow a lot (#2)")
        code, out = self.run_cmd("check")
        self.assertEqual(0, code)
        self.assertIn("520 tracked lines against a ceiling of 120", out)
        self.assertIn("400 over. This is a warning and blocks nothing", out)

    def test_a_missing_or_broken_ceiling_file_still_exits_0(self):
        write(self.root, "tests/test_big.py", 30)
        for name, spoil in (("broken", lambda path: path.write_text("not json", encoding="utf-8")), ("missing", Path.unlink)):
            with self.subTest(name):
                spoil(self.root / limits.LIMITS_FILE)
                commit(self.root, "Spoil the file (#2)")
                code, out = self.run_cmd("check")
                self.assertEqual(0, code)
                self.assertIn("120 tracked lines", out)
                self.assertIn("no readable ceiling", out)
                self.assertIn("Test files hold 30 lines", out)

    def test_tests_the_limits_file_and_the_changelog_do_not_count(self):
        write(self.root, "tests/test_big.py", 300)
        write(self.root, "skills/demo/scripts/test_demo.py", 50)
        write(self.root, "CHANGELOG.md", 300)
        commit(self.root, "Evidence (#2)")
        code, out = self.run_cmd("check")
        self.assertEqual(0, code)
        self.assertIn("120 tracked lines against a ceiling of 120", out)
        self.assertIn("Test files hold 350 lines", out)
        self.assertNotIn("warning", out)
        self.assertIs(limits.TEST_FILE, cmd_land.TEST_FILE)


class TestNoRepo(unittest.TestCase):
    """Tests that need no scratch repo, so they skip the per-test copy in Repo.setUp."""

    def test_the_limits_file_holds_exactly_these_keys(self):
        data = json.loads((REPO_ROOT / limits.LIMITS_FILE).read_text(encoding="utf-8"))
        self.assertEqual({"_comment", "limit", "stateEntries", "stateBytes", "stateLogBytes"}, set(data))


if __name__ == "__main__":
    unittest.main()
