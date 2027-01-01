"""A backlog script started under a python3 older than the minimum restarts under a newer one or prints the fix, never a traceback."""
import ast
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


def beyond_stdlib(node):
    """Whether IMPORT names a module outside the standard library; the guard's own `from lib import cli` is exempt."""
    if isinstance(node, ast.ImportFrom) and node.module == "lib" and [a.name for a in node.names] == ["cli"]:
        return False
    names = [node.module or ""] if isinstance(node, ast.ImportFrom) else [a.name for a in node.names]
    return any(name.split(".")[0] not in sys.stdlib_module_names for name in names)


class OldPythonTests(unittest.TestCase):
    def test_each_script_runs_or_prints_the_fix_without_a_traceback(self):
        env = {k: v for k, v in os.environ.items() if k != "OLIVERCODE_REEXEC"}
        for name in SCRIPTS:
            with self.subTest(name):
                # A newer Python runs every script, so the run below passes with the guard gone; the guard must come before the imports that need it.
                tree = ast.parse((HERE / f"{name}.py").read_text(encoding="utf-8"))
                guard = [n.lineno for n in ast.walk(tree) if isinstance(n, ast.Call) and getattr(n.func, "attr", "") == "use_newer_python"]
                needing = [n.lineno for n in tree.body if isinstance(n, (ast.Import, ast.ImportFrom)) and beyond_stdlib(n)]
                self.assertTrue(guard, "no use_newer_python call")
                self.assertLess(min(guard), min(needing))
                done = subprocess.run([old_python(), str(HERE / f"{name}.py"), "--help"], capture_output=True, text=True, env=env)
                self.assertNotIn("Traceback", done.stderr)
                self.assertTrue(done.returncode == 0 or "needs" in done.stderr, done.stderr)
