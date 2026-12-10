import contextlib
import io
import json
import subprocess
import unittest
from pathlib import Path
from unittest import mock

import cut_measure
from test_sweep import commit, git_repo


class CutMeasureTest(unittest.TestCase):
    def test_a_repo_is_measured_and_a_repeated_line_counts_once_after_its_first_use(self):
        rep = "        self.assertEqual(1, 1 + 0)\n"
        body = ("import unittest\nfrom m import f\n\nclass T(unittest.TestCase):\n"
                "    def test_a(self):\n" + rep * 4 +
                "    def test_doc(self):\n        open('a.md').read()\n"
                "    def test_text(self):\n        self.assertEqual('a', 'a')\n"
                "    def test_landed(self):\n        self.landed()\n        self.assertIn('a', 'b')\n"
                "    def test_loads(self):\n        mod = load_script('x.py')\n        self.assertTrue(mod)\n")
        root = git_repo({"tests/test_a.py": body, "m.py": "x = 1\n"})
        commit(root)
        for i in range(9):
            (root / "m.py").write_text(f"x = {i + 2}\n")
            subprocess.run(["git", "-C", str(root), "add", "m.py"], check=True)
            commit(root)
        (root / "tests/test_gone.py").write_text("def test_x():\n    pass\n\ndef test_y():\n    pass\n")
        subprocess.run(["git", "-C", str(root), "add", "tests/test_gone.py"], check=True)
        commit(root)
        subprocess.run(["git", "-C", str(root), "rm", "-q", "tests/test_gone.py"], check=True)
        commit(root)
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
        root = git_repo({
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
        root = git_repo({"a.py": "x\n"}).resolve()
        maps = {"t1.py": ({}, {str(root / "a.py"): [4, 10], str(root / "b.py"): [9, 3]}),
                "t2.py": ({}, {str(root / "a.py"): [6, 10]})}
        with mock.patch.object(cut_measure, "coverage_map", lambda path: maps[path.name]):
            rows = cut_measure.module_rows(root, ["t1.py", "t2.py"])
        self.assertEqual([(Path("b.py"), 9, 3), (Path("a.py"), 10, 10)], rows)

    def test_style_measures_each_baseline_measure_against_limits_json_and_lists_the_files_that_break_it(self):
        limits = json.dumps({"commentShare": 0.1, "storyNumbers": 0, "lineWidth": 20, "functionLines": 3,
                              "fileLines": 5, "testShare": 1, "docBytes": 1024})
        root = git_repo({
            "docs/LIMITS.json": limits,
            "a.py": "# a comment about issue #42\ndef f():\n    x = 1\n    y = 2\n    z = 3\n    return x + y + z\n",
            "b.py": 'def g():\n    """G."""\n    return f()\n',
            "tests/test_a.py": "def test_f():\n    pass\n\n\ndef test_g():\n    pass\n\n\ndef test_h():\n    pass\n",
            "docs/BIG.md": "x" * 2048,
            "src/lib.rs": "/// Doubles a number.\n#[inline]\n"
                          "pub const fn double(x: i32) -> i32 {\n    helper(x)\n}\n\n"
                          "unsafe extern \"C\" fn helper(x: i32) -> i32 {\n    x * 2\n}\n",
        })
        rows = {name: (figure, limit, files) for name, figure, limit, files in cut_measure.style_rows(root)}
        self.assertEqual(("10.5%", "10%", ["a.py", "b.py"]), rows["comment share"])
        self.assertEqual((1, 0, ["a.py"]), rows["story numbers in code"])
        self.assertEqual((1, 20, ["a.py"]), rows["line width"])
        self.assertEqual((1, 3, ["a.py"]), rows["function length"])
        self.assertEqual(("2/3", 5, ["a.py", "tests/test_a.py"]), rows["file length"])
        self.assertEqual(("166.7%", "100%", ["tests/test_a.py"]), rows["test share"])
        self.assertEqual(("2KB", "1KB", ["docs/BIG.md"]), rows["markdown bytes"])
        density = [("function count", 4), ("lines per function", 3.5),
                   ("one-statement functions", 3), ("wrappers that only return one call", 2),
                   ("names called once", "2/4"),
                   ("docstring lines", 2)]  # f, g, double, helper; no test file
        self.assertEqual(density, [(name, rows[name][0]) for name, _ in density])
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            cut_measure.main(["cut_measure.py", "--style", str(root)])
        self.assertIn("style\tcomment share\t10.5%\t10%\ta.py\tb.py", out.getvalue().splitlines())
        self.assertIn("style\tfunction count\t4\t", out.getvalue().splitlines())
