"""validate.sh runs the tests under skills/*/scripts, and a failing one fails the gate.

The test copies validate.sh into a scratch checkout, swaps its final `main` call for
`run_smoke_tests`, and runs that against a skill whose test passes or fails. Nothing touches
this checkout.
"""

import subprocess
import shutil
import tempfile
import unittest
from pathlib import Path

from _support import REPO_ROOT, git_env, temp_dir

PASSING = "import unittest\n\nclass T(unittest.TestCase):\n    def test_ok(self):\n        self.assertTrue(True)\n"
LEAKING = "import tempfile\n" + PASSING.replace("self.assertTrue(True)", "tempfile.mkdtemp(); self.assertTrue(True)")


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

    def test_a_skill_test_sets_the_gate_and_leaves_no_temp_folder_behind(self):
        rows = ((LEAKING, 0, ("Ran 2 tests across 2 modules",)),
                (LEAKING.replace("self.assertTrue(True)", "fail('planted failure')"), 1, ("planted failure", "python smoke tests FAILED")))
        for skill_test, code, words in rows:
            with self.subTest(code=code):
                tmp = temp_dir(self)
                done = self.smoke(skill_test, tmp=tmp)
                self.assertEqual(code, done.returncode, done.stdout + done.stderr)
                for word in words:
                    self.assertIn(word, done.stdout)
                self.assertEqual([], list(tmp.iterdir()))
