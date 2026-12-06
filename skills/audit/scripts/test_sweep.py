import atexit
import contextlib
import io
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import cut_measure
import sweep


def commit(root):
    subprocess.run(["git", "-C", str(root), "-c", "user.name=test", "-c", "user.email=test@localhost", "commit", "-qm", "t"], check=True)


def git_repo(files):
    root = Path(tempfile.mkdtemp())
    atexit.register(shutil.rmtree, root, True)
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    for rel, body in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(body)
    subprocess.run(["git", "-C", str(root), "add", "."], check=True)
    return root


class SweepTest(unittest.TestCase):
    def test_flags_unused_and_test_only_and_oversized(self):
        root = git_repo({
            "scripts/lib/a.py": "def used():\n    pass\n\ndef dead():\n    pass\n\ndef only_tested():\n    pass\n",
            "scripts/lib/b.py": "from a import used\nused()\n" + "x = 1\n" * 401,
            "tests/test_a.py": "from a import only_tested\nonly_tested()\n",
        })
        rows = {(k, d) for k, _, d in sweep.sweep(root)}
        self.assertIn(("unused-def", "dead"), rows)
        self.assertIn(("test-only", "only_tested"), rows)
        self.assertNotIn(("unused-def", "used"), rows)
        self.assertTrue(any(k == "oversized" for k, _, _ in sweep.sweep(root)))

    def test_a_name_that_ends_another_name_does_not_rescue_an_orphan(self):
        root = git_repo({"scripts/check.py": "x = 1\n", "scripts/run_check.py": "x = 1\n", "README.md": "Run scripts/run_check.py daily.\n"})
        orphans = {w for k, w, _ in sweep.sweep(root) if k == "orphan"}
        self.assertEqual(orphans, {"scripts/check.py"})

    def test_a_def_named_only_in_prose_or_async_is_still_flagged(self):
        root = git_repo({"scripts/lib/m.py": "def helper_in_docs():\n    pass\n\nasync def run_loop():\n    pass\n",
                         "docs/notes.md": "Call helper_in_docs and run_loop.\n"})
        self.assertEqual({"helper_in_docs", "run_loop"}, {d for k, _, d in sweep.sweep(root) if k == "unused-def"})

    def test_a_module_named_only_by_an_import_is_not_an_orphan_and_production_use_is_not_test_only(self):
        root = git_repo({"scripts/lib/m.py": "def shared():\n    pass\n", "scripts/lib/n.py": "from m import shared\nshared()\n",
                         "tests/test_m.py": "from m import shared\nshared()\n", "README.md": "See scripts/lib/n.py.\n"})
        rows = sweep.sweep(root)
        self.assertEqual([], [r for r in rows if r[0] in ("orphan", "test-only", "unused-def") and "m.py" in r[1]])

    def test_a_def_used_only_inside_its_own_file_and_a_package_import_are_not_flagged(self):
        root = git_repo({"scripts/pkg/m.py": "def helper():\n    pass\n\ndef top():\n    helper()\n    return 1\n",
                         "scripts/pkg/n.py": "from scripts.pkg.m import top\ntop()\n"})
        self.assertEqual([], [r for r in sweep.sweep(root) if r[0] in ("unused-def", "orphan") and "m.py" in r[1]])

    def test_a_module_imported_only_by_an_extensionless_launcher_is_not_an_orphan(self):
        root = git_repo({"scripts/olivercode": "#!/usr/bin/env python3\nfrom lib.cmd_x import run\nfrom lib import cmd_y, cmd_z\n",
                         "scripts/lib/cmd_x.py": "x = 1\n", "scripts/lib/cmd_y.py": "x = 1\n", "scripts/lib/cmd_z.py": "x = 1\n"})
        self.assertEqual([], [w for k, w, _ in sweep.sweep(root) if k == "orphan"])

    def test_flags_an_orphan_whose_stem_is_an_everyday_word(self):
        root = git_repo({
            "scripts/word.py": "x = 1\n",
            "scripts/used.py": "x = 1\n",
            "scripts/run.sh": "python3 used.py\n",
            "README.md": "Count the word total. Start from word templates. Run scripts/run.sh.\n",
        })
        orphans = {w for k, w, _ in sweep.sweep(root) if k == "orphan"}
        self.assertEqual(orphans, {"scripts/word.py"})

    def test_shipped_reads_and_quoted_folder_and_name_are_not_orphans_but_other_paths_are(self):
        root = git_repo({
            "docs/repo-structure-contract.md": "# Contract\n",
            "scripts/docs_check.py": "x = 1\n",
            "core/hooks/gates/pii.sh": "x = 1\n",
            "core/hooks/gates/secrets.sh": "x = 1\n",
            "scripts/build.py": 'GATES = "gates"\nfor g in ["pii"]:\n    pass\n',
        })
        orphans = {w for k, w, _ in sweep.sweep(root) if k == "orphan"}
        self.assertNotIn("docs/repo-structure-contract.md", orphans)
        self.assertNotIn("core/hooks/gates/pii.sh", orphans)
        self.assertIn("core/hooks/gates/secrets.sh", orphans)
        self.assertIn("scripts/docs_check.py", orphans)

    def test_a_shortcut_comment_is_debt_and_never_a_candidate(self):
        root = git_repo({"scripts/lib/a.py": "# shortcut: 500 rows, move to sqlite\ndef f():\n    pass\n",
                         "tests/test_a.py": "# shortcut: fixture only\n"})
        rows = sweep.sweep(root)
        self.assertEqual([("debt", "scripts/lib/a.py:1", "500 rows, move to sqlite")], [r for r in rows if r[0] == "debt"])
        self.assertEqual([], [r for r in rows if r[0] != "debt" and r[1] == "scripts/lib/a.py:1"])


class GateTest(unittest.TestCase):
    def test_a_commit_added_unused_def_is_refused_until_it_is_committed(self):
        root = git_repo({"scripts/lib/x.py": "def dead():\n    pass\n"})
        self.assertIn(("unused-def", "scripts/lib/x.py:1", "dead"), sweep.gate_rows(root, ["scripts/lib/x.py"]))
        commit(root)
        self.assertEqual([], sweep.gate_rows(root, ["scripts/lib/x.py"]))

    def test_a_test_that_cannot_fail_is_refused_and_a_test_that_can_is_not(self):
        root = git_repo({"tests/test_c.py": "import unittest\n\nclass C(unittest.TestCase):\n"
                         "    def test_x(self):\n        run()\n        try:\n            go()\n        except ValueError:\n            self.assertEqual(1, 2)\n\n"
                         "    def test_y(self):\n        self.assertRaises(ValueError, go)\n\n"
                         "    def test_z(self):\n        assert run()\n"})
        self.assertEqual([("no-assert", "tests/test_c.py:4", "test_x")], sweep.gate_rows(root, ["tests/test_c.py"]))

    def test_a_test_repeating_another_is_refused_only_in_the_later_file(self):
        body = "        first = make()\n        second = first.run()\n        self.assertEqual(second, 3)\n"
        root = git_repo({"tests/test_a.py": "import unittest\n\nclass T(unittest.TestCase):\n    def test_x(self):\n" + body,
                         "tests/test_b.py": "import unittest\n\nclass T(unittest.TestCase):\n    def test_repeat(self):\n" + body})
        self.assertEqual([("duplicate-test", "tests/test_b.py:4", "test_repeat repeats tests/test_a.py:4")], sweep.gate_rows(root, ["tests/test_b.py"]))
        self.assertEqual([], sweep.gate_rows(root, ["tests/test_a.py"]))

    def test_an_accepted_row_drops_its_finding(self):
        root = git_repo({"a.py": "def dead():\n    pass\n", "docs/AUDIT-ACCEPTED.md": "Accepted: unused-def a.py:1 - hook entry point named in settings.json\n"})
        self.assertEqual([], sweep.gate_rows(root, ["a.py"]))

    def test_the_gate_exits_1_with_a_fix_and_seconds_when_it_refuses_and_0_with_only_seconds_when_clean(self):
        cwd = os.getcwd()
        results = []
        for files in ({"a.py": "def dead():\n    pass\n"}, {"a.py": "x = 1\n"}):
            root = git_repo(files)
            out = io.StringIO()
            os.chdir(root)
            try:
                with contextlib.redirect_stdout(out):
                    code = sweep.main(["sweep.py", "--gate", "a.py"])
            finally:
                os.chdir(cwd)
            results.append((code, out.getvalue()))
        (refused, text), (clean, quiet) = results
        self.assertEqual(1, refused)
        self.assertIn("unused-def  a.py:1  dead", text)
        self.assertIn("Fix: ", text)
        self.assertRegex(text.splitlines()[-1], r"^audit sweep: 1 rows in \d+\.\ds$")
        self.assertEqual(0, clean)
        self.assertEqual(1, len(quiet.splitlines()))
        self.assertRegex(quiet, r"^audit sweep: 0 rows in \d+\.\ds\n$")


class CutMeasureTest(unittest.TestCase):
    def test_a_repo_is_measured_and_a_repeated_line_counts_once_after_its_first_use(self):
        rep = "        self.assertEqual(1, 1 + 0)\n"
        body = ("import unittest\nfrom m import f\n\nclass T(unittest.TestCase):\n"
                "    def test_a(self):\n" + rep * 4 +
                "    def test_doc(self):\n        open('a.md').read()\n"
                "    def test_text(self):\n        self.assertEqual('a', 'a')\n")
        root = git_repo({"tests/test_a.py": body, "m.py": "x = 1\n"})
        commit(root)
        for i in range(9):
            (root / "m.py").write_text(f"x = {i + 2}\n")
            subprocess.run(["git", "-C", str(root), "add", "m.py"], check=True)
            commit(root)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            cut_measure.main(["cut_measure.py", str(root)])
        rows = [l.split("\t") for l in out.getvalue().splitlines()]
        self.assertEqual(["test", "tests/test_a.py", str(len(body.splitlines())), "3", "3", "2", "1", "5"], rows[0])
        first = cut_measure.git(root, "rev-parse", "--short", "HEAD~9").strip()
        self.assertEqual(["commit", first, "3"], rows[1])
        self.assertEqual([["burst", "m.py", "10"]], rows[2:])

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
