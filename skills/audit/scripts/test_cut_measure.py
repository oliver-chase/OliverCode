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

    def test_similar_lists_only_function_pairs_70_percent_alike_with_their_difference_and_saving(self):
        self.assertEqual([("t.py", "test_a:1", "test_b:6", 100, 0, 3)], list(cut_measure.similar_rows("t.py", "def test_a():\n    assertEqual(1, f('a'))\n    assertTrue(g(2))\n    close()\n\ndef test_b():\n    assertEqual(3, f('bb'))\n    assertTrue(g(4))\n    close()\n\ndef test_c():\n    assertEqual(5, f('c'))\n    other()\n")))

    def test_a_trace_marks_each_function_ran_not_run_or_kept(self):
        root = scratch_repo(temp_dir(self), files={
            "scripts/olivercode": "import sys\nsys.path.insert(0, __file__.rsplit('/', 1)[0])\nfrom lib import a\na.used()\n",
            "scripts/lib/a.py": "def used():\n    pass\n\n\ndef unused():\n    pass\n\n\ndef do_install():\n    pass\n",
            "scripts/hooks/h.py": "def hook():\n    pass\n"})
        out = root / "trace.txt"
        with contextlib.redirect_stdout(io.StringIO()):
            cut_measure.main(["cut_measure.py", "--trace", str(out), str(root), "--", "x"])
        rows = [l.split("\t") for l in out.read_text().splitlines()]
        self.assertEqual([["ran", "scripts/lib/a.py:1", "used"], ["not run", "scripts/lib/a.py:5", "unused"],
                          ["kept", "scripts/lib/a.py:9", "do_install"], ["not run", "scripts/hooks/h.py:1", "hook"]],
                         rows)

    def test_module_rows_sum_test_lines_per_module_and_sort_by_ratio(self):
        root = scratch_repo(temp_dir(self, resolve=True), files={"a.py": "x\n"})
        maps = {"t1.py": f"test\tx\ta\nmodule\t{root}/a.py\t4\t10\nmodule\t{root}/b.py\t9\t3\n",
                "t2.py": f"module\t{root}/a.py\t6\t10\n"}
        with mock.patch.object(cut_measure.subprocess, "run", lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, maps[Path(cmd[-1]).name])):
            rows = cut_measure.module_rows(root, ["t1.py", "t2.py"])
        self.assertEqual([(Path("b.py"), 9, 3), (Path("a.py"), 10, 10)], rows)

