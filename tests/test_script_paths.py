"""The reference check and validate.sh pass paths to python3 as arguments, so a quote in the path breaks neither."""

import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from _support import REPO_ROOT, git_env, scratch_repo

# What `validate.sh --gate refs` reads: the script, and the reference check with the git helper it imports.
GATE_FILES = ("scripts/validate.sh", "scripts/lib/__init__.py", "scripts/lib/gitfiles.py", "scripts/lib/repo_gates.py", "scripts/lib/reference_check.py")


class QuotedCheckout(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.base = Path(tempfile.mkdtemp(prefix="olivercode-quote-"))
        cls.addClassCleanup(shutil.rmtree, cls.base, ignore_errors=True)
        cls.repo = scratch_repo(cls.base / "it's here")
        for rel in GATE_FILES:
            dest = cls.repo / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(REPO_ROOT / rel, dest)

    def run_script(self, *args):
        return subprocess.run(["bash", *args], cwd=self.repo, capture_output=True, text=True, env=git_env())

    def test_reference_check_runs_in_a_path_with_a_single_quote(self):
        result = self.run_script("scripts/validate.sh", "--gate", "refs")
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)
