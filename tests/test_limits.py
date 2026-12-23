"""The size ceiling only warns: the count prints against one number and the exit code is 0 whatever the count. A usage error or a run outside a git repo exits 1 (#879, #882)."""

import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

from _support import REPO_ROOT, commit_paths, quiet, scratch_repo, temp_dir

sys.path.insert(0, str(REPO_ROOT / "scripts"))
from lib import limits  # noqa: E402


def write(root, rel, lines):
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(f"line {i}\n" for i in range(lines)), encoding="utf-8")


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
        commit_paths(cls._template, "Start (#1)")

    def setUp(self):
        self.root = temp_dir(self) / "r"
        shutil.copytree(self._template, self.root, symlinks=True)

    def run_cmd(self, *argv):
        return quiet(limits.command_limits,list(argv) + ["--root", str(self.root)])


class TestWarning(Repo):
    def test_a_large_growth_diff_warns_and_still_exits_0(self):
        write(self.root, "scripts/lib/big.py", 400)
        commit_paths(self.root, "Grow a lot (#2)")
        code, out = self.run_cmd("check")
        self.assertEqual(0, code)
        self.assertIn("520 tracked lines against a ceiling of 120", out)
        self.assertIn("400 over. This is a warning and blocks nothing", out)
        self.assertIn("By kind: code 400, docs 120, config 0, tests 0", out)

    def test_a_missing_or_broken_ceiling_file_still_exits_0(self):
        write(self.root, "tests/test_big.py", 30)
        for name, spoil in (("broken", lambda path: path.write_text("not json", encoding="utf-8")),
                            ("a list", lambda path: path.write_text("[120]", encoding="utf-8")), ("missing", Path.unlink)):
            with self.subTest(name):
                spoil(self.root / limits.LIMITS_FILE)
                commit_paths(self.root, "Spoil the file (#2)")
                code, out = self.run_cmd("check")
                self.assertEqual(0, code)
                self.assertIn("120 tracked lines", out)
                self.assertIn("no readable ceiling", out)
                self.assertIn("Test files hold 30 lines", out)

    def test_tests_the_limits_file_and_the_changelog_do_not_count(self):
        write(self.root, "tests/test_big.py", 300)
        write(self.root, "skills/demo/scripts/test_demo.py", 50)
        write(self.root, "CHANGELOG.md", 300)
        commit_paths(self.root, "Evidence (#2)")
        code, out = self.run_cmd("check")
        self.assertEqual(0, code)
        self.assertIn("120 tracked lines against a ceiling of 120", out)
        self.assertIn("Test files hold 350 lines", out)
        self.assertNotIn("warning", out)

    def test_a_work_folder_prints_only_the_ceilings_the_file_sets(self):
        work = temp_dir(self) / "Work"
        work.mkdir()
        for name in ("a.txt", "b.txt"):
            (work / name).write_text("x" * 100, encoding="utf-8")
        with unittest.mock.patch.object(limits.repo_state, "config", return_value=unittest.mock.Mock(work=work)):
            for data, want, over in (({}, "holds 2 entries and 0.0 MB.", False),
                                     ({"workEntries": 1}, "against 1 entries.", True),
                                     ({"workBytes": 2**20}, "against 1 MB.", False)):
                with self.subTest(data=data), unittest.mock.patch.object(limits, "read_limits", return_value=data):
                    line = limits.work_line(self.root)
                    self.assertIn(want, line)
                    self.assertNotIn("None", line)
                    self.assertEqual(over, "It is over" in line)

    def test_all_four_kinds_and_an_unnamed_type(self):
        write(self.root, "scripts/lib/code.py", 50)
        write(self.root, "config.toml", 15)
        write(self.root, "tests/test_code.py", 20)
        write(self.root, "data.csv", 10)
        commit_paths(self.root, "All kinds (#2)")
        code, out = self.run_cmd("check")
        self.assertEqual(0, code)
        self.assertIn("By kind: code 60, docs 120, config 15, tests 20", out)
        self.assertIn("Test files hold 20 lines", out)


class TestUsage(unittest.TestCase):
    def test_bad_argv_and_a_non_repo_root_both_exit_1(self):
        self.assertEqual(1, quiet(limits.command_limits, [])[0])
        outside = str(temp_dir(self))
        self.assertEqual(1, quiet(limits.command_limits, ["check", "--root", outside])[0])


if __name__ == "__main__":
    unittest.main()
