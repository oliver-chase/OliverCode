"""validate.sh runs the tests under skills/*/scripts, and a failing one fails the gate.

The test copies validate.sh into a scratch checkout, swaps its final `main` call for
`run_smoke_tests`, and runs that against a skill whose test passes or fails. Nothing touches
this checkout.
"""

import json
import os
import subprocess
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from _support import REPO_ROOT, git_env, temp_dir

sys.path.insert(0, str(REPO_ROOT / "scripts"))
from lib import smoke_runner  # noqa: E402

PASSING = "import unittest\n\nclass T(unittest.TestCase):\n    def test_ok(self):\n        self.assertTrue(True)\n"
FAILING = PASSING.replace("assertTrue(True)", "fail('planted failure')")
LEAKING = "import tempfile\n" + PASSING.replace("assertTrue(True)", "tempfile.mkdtemp(); self.assertTrue(True)")


class TestSmokeGateRunsSkillTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.base = Path(tempfile.mkdtemp(prefix="olivercode-smokegate-"))
        text = (REPO_ROOT / "scripts" / "validate.sh").read_text(encoding="utf-8")
        assert text.rstrip().endswith('main "$@"')
        cls.script = text.rstrip()[: -len('main "$@"')] + "run_smoke_tests\n"

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.base, ignore_errors=True)

    def smoke(self, skill_test, tmp=None):
        repo = Path(tempfile.mkdtemp(dir=self.base))
        (repo / "scripts" / "lib").mkdir(parents=True)
        (repo / "scripts" / "validate.sh").write_text(self.script, encoding="utf-8")
        shutil.copy(REPO_ROOT / "scripts" / "lib" / "smoke_runner.py", repo / "scripts" / "lib" / "smoke_runner.py")
        (repo / "tests").mkdir()
        (repo / "tests" / "test_stub.py").write_text(PASSING, encoding="utf-8")
        scripts = repo / "skills" / "demo" / "scripts"
        scripts.mkdir(parents=True)
        (scripts / "test_demo.py").write_text(skill_test, encoding="utf-8")
        env = git_env(**({"TMPDIR": str(tmp)} if tmp else {}))
        return subprocess.run(["bash", str(repo / "scripts" / "validate.sh")], cwd=repo,
                              env=env, capture_output=True, text=True)

    def test_a_passing_skill_test_runs_and_is_counted(self):
        done = self.smoke(PASSING)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn("Ran 2 tests across 2 modules", done.stdout)

    def test_a_failing_skill_test_fails_the_gate(self):
        done = self.smoke(FAILING)
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertIn("planted failure", done.stdout)
        self.assertIn("python smoke tests FAILED", done.stdout)

    def test_named_files_run_alone_and_keep_the_other_timings(self):
        repo, home = temp_dir(self), temp_dir(self)
        for name, text in (("shared.py", ""), ("tests/test_a.py", "import shared\n" + PASSING), ("tests/test_unnamed.py", FAILING),
                           ("more/test_b.py", FAILING)):
            (repo / name).parent.mkdir(exist_ok=True)
            (repo / name).write_text(text, encoding="utf-8")
        with mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(home)}):
            smoke_runner.save_timings({"test_unnamed": 5.0}, repo)
            timings = smoke_runner.timings_file(repo)

        def runner(*named):
            return subprocess.run([sys.executable, smoke_runner.__file__, str(repo), *named], capture_output=True, text=True,
                                  env=git_env(OLIVERCODE_HOME=str(home)))

        done = runner("tests/test_a.py")
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertEqual({"test_a", "test_unnamed"}, set(json.loads(timings.read_text())))
        done = runner("tests/test_a.py", "more/test_b.py")
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertIn("planted failure", done.stdout)
        self.assertIn("Ran 2 tests across 2 modules, 1 failed: more-test_b", done.stdout)
        for path in ("tests/test_missing.py", "shared.py"):
            with self.subTest(path):
                done = runner("tests/test_a.py", path)
                self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
                self.assertIn(f"No test module found in {repo / path}\n", done.stdout)

    def test_a_run_leaves_no_temp_folder_behind_passing_or_failing(self):
        for skill_test in (LEAKING, LEAKING.replace("assertTrue(True)", "fail('planted failure')")):
            tmp = temp_dir(self)
            done = self.smoke(skill_test, tmp=tmp)
            self.assertIn("Ran 2 tests", done.stdout, done.stdout + done.stderr)  # the run got as far as the tests
            self.assertEqual([], list(tmp.iterdir()))
