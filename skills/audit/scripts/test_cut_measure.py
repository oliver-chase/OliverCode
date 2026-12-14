import contextlib
import io
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "tests"))
from _support import commit_paths, scratch_repo, temp_dir

import cut_measure


class CutMeasureTest(unittest.TestCase):
    def test_a_repo_is_measured_and_a_repeated_line_counts_once_after_its_first_use(self):
        rep = "        self.assertEqual(1, 1 + 0)\n"
        body = ("import unittest\nfrom m import f\n\nclass T(unittest.TestCase):\n"
                "    def test_a(self):\n" + rep * 4 +
                "    def test_doc(self):\n        open('a.md').read()\n"
                "    def test_text(self):\n        self.assertEqual('a', 'a')\n"
                "    def test_landed(self):\n        self.landed()\n        self.assertIn('a', 'b')\n"
                "    def test_loads(self):\n        mod = load_script('x.py')\n        self.assertTrue(mod)\n")
        root = scratch_repo(temp_dir(self), files={"tests/test_a.py": body, "m.py": "x = 1\n"})
        for i in range(9):
            (root / "m.py").write_text(f"x = {i + 2}\n")
            commit_paths(root, "t")
        (root / "tests/test_gone.py").write_text("def test_x():\n    pass\n\ndef test_y():\n    pass\n")
        commit_paths(root, "t")
        subprocess.run(["git", "-C", str(root), "rm", "-q", "tests/test_gone.py"], check=True)
        commit_paths(root, "t")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            cut_measure.main(["cut_measure.py", str(root)])
        rows = [l.split("\t") for l in out.getvalue().splitlines()]
        self.assertEqual(["test", "tests/test_a.py", str(len(body.splitlines())), "5", "3", "1", "1", "5"], rows[0])
        first = cut_measure.git(root, "rev-parse", "--short", "HEAD~11").strip()
        self.assertEqual(["commit", first, "5"], rows[1])
        added, deleted = (cut_measure.git(root, "rev-parse", "--short", ref).strip() for ref in ("HEAD~1", "HEAD"))
        self.assertEqual([["commit", added, "2"], ["commit", deleted, "-2"]], rows[2:4])
        self.assertEqual([["burst", "m.py", "10"]], rows[4:])

    def test_module_rows_sum_test_lines_per_module_and_sort_by_ratio(self):
        root = scratch_repo(temp_dir(self, resolve=True), files={"a.py": "x\n"})
        maps = {"t1.py": f"test\tx\ta\nmodule\t{root}/a.py\t4\t10\nmodule\t{root}/b.py\t9\t3\n",
                "t2.py": f"module\t{root}/a.py\t6\t10\n"}
        run = lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, maps[Path(cmd[-1]).name]) if Path(cmd[-1]).name in maps \
            else subprocess.CompletedProcess(cmd, 1, "", "Traceback\nImportError: no x\n")
        out = io.StringIO()
        with mock.patch.object(cut_measure.subprocess, "run", run), contextlib.redirect_stdout(out):
            rows = cut_measure.module_rows(root, ["t1.py", "t2.py", "t3.py"])
        self.assertEqual("module\tt3.py\tno result\tImportError: no x\n", out.getvalue())
        self.assertEqual([(Path("b.py"), 9, 3), (Path("a.py"), 10, 10)], rows)

