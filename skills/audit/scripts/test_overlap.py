#!/usr/bin/env python3
"""Tests for overlap.py, the audit's overlap screen."""

import contextlib
import io
import subprocess
import tempfile
import unittest
from pathlib import Path

from overlap import main


class ScreenTest(unittest.TestCase):
    def test_lists_only_tests_whose_lines_are_all_shared(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d).resolve()
            subprocess.run(["git", "init", "-q", str(root)], check=True)
            (root / "helper_mod.py").write_text("def f(x):\n    return x + 1\n\n\ndef g():\n    return 2\n")
            (root / "test_pair.py").write_text(
                "import unittest\nimport helper_mod\n\n\nclass Pair(unittest.TestCase):\n"
                "    v = 0\n\n    @classmethod\n    def setUpClass(cls):\n        cls.v = 1\n\n"
                "    def test_a(self):\n        helper_mod.f(1)\n\n"
                "    def test_b(self):\n        helper_mod.f(2)\n\n"
                "    def test_c(self):\n        helper_mod.g() if self.v else self.fail()\n")
            path = str(root / "test_pair.py")
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(main(["overlap", path]), 0)
            mapped = io.StringIO()
            with contextlib.redirect_stdout(mapped):
                self.assertEqual(main(["overlap", "--map", path]), 0)
        self.assertEqual(out.getvalue().splitlines(), [
            f"{path}::Pair.test_a", f"{path}::Pair.test_b", "2 of 3 tests reaching code have no unique line"])
        rows = [l.split("\t") for l in mapped.getvalue().splitlines()]
        self.assertEqual(["test", f"{path}::Pair.test_c", str(root / "helper_mod.py")], rows[2])
        self.assertEqual(["module", str(root / "helper_mod.py"), "6", "4"], rows[3])
