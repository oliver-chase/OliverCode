"""A backlog script started under a python3 older than the minimum restarts under a newer one or prints the fix, never a traceback."""
import os
import shutil
import subprocess
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "tests"))
import _support  # noqa: E402,F401  (puts scripts/ on the path)
from lib.cli import MIN_PYTHON  # noqa: E402

HERE = Path(__file__).resolve().parent
SCRIPTS = ["batch_project", "check_board_hygiene", "check_story_format", "complete_story", "log_action"]


def old_python():
    """The newest installed python3 below the minimum, else the running one, which must also pass."""
    for minor in range(MIN_PYTHON[1] - 1, 5, -1):
        if exe := shutil.which(f"python3.{minor}"):
            return exe
    return sys.executable


class OldPythonTests(unittest.TestCase):
    def test_each_script_runs_or_prints_the_fix_without_a_traceback(self):
        env = {k: v for k, v in os.environ.items() if k != "OLIVERCODE_REEXEC"}
        for name in SCRIPTS:
            with self.subTest(name):
                done = subprocess.run([old_python(), str(HERE / f"{name}.py"), "--help"], capture_output=True, text=True, env=env)
                self.assertNotIn("Traceback", done.stderr)
                self.assertTrue(done.returncode == 0 or "needs" in done.stderr, done.stderr)
