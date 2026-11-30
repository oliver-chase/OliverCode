"""`olivercode overlap REPO` lists the tests that reach no code of their own, from a copy of a small repo (#1764)."""

import re
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

from _support import REPO_ROOT, git, quiet, scratch_repo, temp_dir

sys.path.insert(0, str(REPO_ROOT / "scripts"))
from lib import cmd_suite  # noqa: E402

APP = "".join(f"def {name}():\n    return {name!r}\n\n\n" for name in ("wide", "extra", "pair", "in_child", "beside", "shelled", "scripted"))
TESTS = '''import os, subprocess, sys, unittest
from pathlib import Path
import app

ROOT = Path(__file__).resolve().parent.parent


class T(unittest.TestCase):
    def test_wide(self):
        app.wide()
        app.extra()

    def test_narrow(self):
        app.wide()

    def test_pair_one(self):
        app.pair()

    def test_pair_two(self):
        app.pair()

    def test_in_process(self):
        app.in_child()
        app.beside()

    def test_in_child(self):
        # An environment built from nothing, as a test that isolates its child does.
        subprocess.run([sys.executable, "-c", "import app; app.in_child()"], env={"PYTHONPATH": str(ROOT)}, check=True)

    def test_no_line(self):
        (ROOT / "written.txt").write_text("in the copy")
        subprocess.run(["git", "add", "-A"], cwd=ROOT, check=True)

    def test_shell(self):
        app.shelled()
        subprocess.run("true", shell=True, check=True)

    def test_shell_from_git(self):
        # git runs the hook with `sh`, which no Python process sees.
        app.shelled()
        subprocess.run(["git", "config", "core.hooksPath", "hooks"], cwd=ROOT, check=True)
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-qm", "x", "--allow-empty"],
                       cwd=ROOT, env=dict(os.environ), check=True)

    def test_script(self):
        app.scripted()
        subprocess.run(["env", str(ROOT / "run")], check=True)  # started by another program, as a make recipe is

    def test_covers_the_shell_tests(self):
        # Reaches what the shell tests reach, so each of those would be a candidate if it were judged.
        app.shelled()
        app.scripted()
        app.beside()
'''


class Overlap(unittest.TestCase):
    """One run over one repo, read by every scenario."""

    @classmethod
    def setUpClass(cls):
        cls.repo = scratch_repo(Path(tempfile.mkdtemp(prefix="olivercode-overlap-test-")).resolve() / "clone")  # a name the copy once used
        cls.addClassCleanup(shutil.rmtree, cls.repo.parent, ignore_errors=True)
        (cls.repo / "tests").mkdir()
        (cls.repo / "app.py").write_text(APP)
        (cls.repo / "tests" / "test_app.py").write_text(TESTS)
        (cls.repo / "hooks").mkdir()
        for script in (cls.repo / "run", cls.repo / "hooks" / "pre-commit"):
            script.write_text("#!/bin/sh\nexit 0\n")
            script.chmod(0o755)
        git(cls.repo, "add", "-A")
        git(cls.repo, "commit", "-qm", "Start")
        cls.before = cls.files()
        cls.code, cls.out = quiet(cmd_suite.command_overlap, cls.repo)

    @classmethod
    def files(cls):
        return {str(p): p.read_bytes() for p in cls.repo.rglob("*") if p.is_file()}

    def listed(self):
        """Each listed test with the line that names its cover."""
        return dict(re.findall(r"^  T\.(\w+): (.*)$", self.out, re.M))

    def test_a_candidate_is_named_under_its_file_with_its_cover_and_the_counts(self):
        self.assertEqual(0, self.code, self.out)
        self.assertIn("tests/test_app.py\n  T.", self.out)
        self.assertEqual("tests/test_app.py T.test_wide reaches all of its lines", self.listed()["test_narrow"])
        self.assertRegex(self.out, r"\n3 keep, 4 candidate, 4 unjudged, in [\d.]+ seconds\.\n$")
        self.assertIn("may still assert something no other test asserts", self.out)

    def test_one_of_two_tests_with_the_same_lines_is_listed(self):
        self.assertEqual(1, len({"test_pair_one", "test_pair_two"} & set(self.listed())), self.out)

    def test_a_test_with_no_measured_line_or_a_shell_is_never_listed(self):
        self.assertFalse({"test_no_line", "test_shell", "test_shell_from_git", "test_script"} & set(self.listed()), self.out)

    def test_a_line_reached_in_a_child_process_counts(self):
        self.assertEqual("tests/test_app.py T.test_in_process reaches all of its lines", self.listed()["test_in_child"])

    def test_the_repo_does_not_change(self):
        self.assertEqual(self.before, self.files())

    def test_a_repo_it_cannot_measure_gets_one_line_and_no_list(self):
        for name, source, said in (("no tests", None, "No unittest tests found"),
                                   ("an import fails", "import no_such_module\n", "No module named 'no_such_module'")):
            with self.subTest(name):
                repo = temp_dir(self)
                if source:
                    (repo / "test_broken.py").write_text(source)
                code, out = quiet(cmd_suite.command_overlap, repo)
                self.assertEqual((1, 1), (code, len(out.splitlines())), out)
                self.assertIn(said, out)


if __name__ == "__main__":
    unittest.main()
