#!/usr/bin/env python3
"""Tests for overlap.py, the audit's overlap screen."""

import contextlib
import io
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import overlap
from overlap import main

HELPER = "def f(x):\n    return x + 1\n\n\ndef g():\n    return 2\n" + "".join(f"\n\ndef k{n}():\n    return {n}\n" for n in range(7))
TESTS = ("import unittest\nimport helper_mod\n\n\nclass Pair(unittest.TestCase):\n"
         "    def test_a(self):\n        self.assertEqual(helper_mod.f(1), 2)\n\n"
         "    def test_b(self):\n        self.assertEqual(helper_mod.f(2), 3)\n\n"
         "    def test_a_leaked_secret_is_refused(self):\n        self.assertEqual(helper_mod.f(3), 4)\n\n"
         "    def test_c(self):\n        self.assertEqual(helper_mod.g(), 2)\n\n"
         "    def test_broken(self):\n        helper_mod.f(0)\n        self.fail()\n"
         + "".join(f"\n    def test_k{n}(self):\n        self.assertEqual(helper_mod.k{n}(), {n})\n" for n in range(7)))
FILES = {"helper_mod.py": HELPER, "test_pair.py": TESTS}


def git_repo(d, files):
    """Writes files into the folder d and stages them in a new git repo there."""
    for name, text in files.items():
        (Path(d) / name).write_text(text)
    subprocess.run(["git", "init", "-q", d], check=True)
    subprocess.run(["git", "-C", d, "add", "."], check=True)


def screen(files, args=("overlap",), mutations=True, repo=None):
    with tempfile.TemporaryDirectory() as d:
        root = Path(repo or d).resolve()
        if not repo:
            git_repo(root, files)
        path = str(root / "test_pair.py")
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()), mock.patch.dict(sys.modules), mock.patch.object(sys, "path", list(sys.path)), mock.patch("overlap.advice", return_value=(1, mutations)):
            sys.modules.pop("helper_mod", None)
            code = main([*args, path])
    return code, out.getvalue().replace(path, "T").splitlines(), root


class ScreenTest(unittest.TestCase):
    def test_a_spare_test_is_listed_with_its_kept_cover_and_a_sole_catcher_an_erroring_and_a_harm_test_are_kept(self):
        code, rows, _ = screen({"helper_mod.py": HELPER, "test_pair.py": TESTS})
        self.assertEqual(0, code)
        self.assertEqual(["T::Pair.test_a\tcovered by T::Pair.test_a_leaked_secret_is_refused",
                          "T::Pair.test_b\tcovered by T::Pair.test_a_leaked_secret_is_refused",
                          "tests 12 to 10, test lines 25 to 21, 16% removed; 1 erroring tests kept, 0 failing unbroken, 0 not judged"], rows)
        head = "import unittest\nimport helper_mod\n\n\nclass P(unittest.TestCase):\n"
        due = "def due(items, now):\n    return sorted(i for i in items if i <= now)\n"
        rules = head + ("    def test_a_later_item_is_left_out(self):\n        self.assertEqual([], helper_mod.due([5], 3))\n\n"
                        "    def test_an_item_due_now_is_returned(self):\n        self.assertEqual([2, 3], helper_mod.due([3, 2], 3))\n")
        self.assertEqual(["tests 2 to 2, test lines 4 to 4, 0% removed; 0 erroring tests kept, 0 failing unbroken, 0 not judged"],
                         screen({"helper_mod.py": due, "test_pair.py": rules})[1])
        same = head + "    def test_one(self):\n        self.assertTrue(helper_mod.pos(1))\n\n    def test_two(self):\n        self.assertTrue(helper_mod.pos(2))\n"
        self.assertEqual("T::P.test_one\tcovered by T::P.test_two", screen({"helper_mod.py": "def pos(x):\n    return x > 0\n", "test_pair.py": same})[1][0])
        child = head.replace("import unittest", "import subprocess, sys, unittest") + (
            "    def test_one(self):\n        self.assertEqual(2, helper_mod.g())\n\n"
            "    def test_two(self):\n        self.assertEqual(2, helper_mod.g())\n"
            "        subprocess.run([sys.executable, __file__.replace('test_pair', 'helper_mod')], check=True)\n")
        self.assertTrue(screen({"helper_mod.py": HELPER, "test_pair.py": child})[1][-1].endswith("1 not judged"))

    def test_a_test_outside_the_candidate_set_is_never_declared_spare(self):
        outside = ("import unittest\nimport helper_mod\n\n\nclass Outside(unittest.TestCase):\n"
                   "    def test_a_reads_f_and_g(self):\n        self.assertEqual(helper_mod.f(0) + helper_mod.g(), 3)\n\n"
                   "    def test_z_reads_f(self):\n        self.assertEqual(helper_mod.f(1), 2)\n")
        _, rows, _ = screen({"helper_mod.py": HELPER, "test_pair.py": outside})
        self.assertEqual(["T::Outside.test_z_reads_f\tcovered by T::Outside.test_a_reads_f_and_g",
                          "tests 2 to 1, test lines 4 to 2, 50% removed; 0 erroring tests kept, 0 failing unbroken, 0 not judged"], rows)

    def test_a_test_that_fails_in_the_unbroken_copy_is_kept_and_catches_no_break(self):
        needs_file = "\n    def test_reads_a_file_git_does_not_track(self):\n        import pathlib\n        pathlib.Path(__file__).with_name('data.txt').read_text()\n        self.assertEqual(helper_mod.f(1), 2)\n"
        with tempfile.TemporaryDirectory() as d:
            git_repo(d, {"helper_mod.py": HELPER, "test_pair.py": TESTS + needs_file})
            Path(d, "data.txt").write_text("x")  # written after git add, so the scratch copy lacks it
            _, rows, _ = screen({}, repo=d)
        self.assertEqual(["T::Pair.test_a", "T::Pair.test_b"], [r.split("\t")[0] for r in rows[:-1]])

    def test_a_run_stopped_after_two_breaks_resumes_with_only_the_rest(self):
        resume_tests = ("import unittest\nimport helper_mod\n\n\nclass Resume(unittest.TestCase):\n"
                        "    def test_f_once(self):\n        self.assertEqual(helper_mod.f(1), 2)\n\n"
                        "    def test_f_twice(self):\n        self.assertEqual(helper_mod.f(2), 3)\n\n"
                        "    def test_g_once(self):\n        self.assertEqual(helper_mod.g(), 2)\n\n"
                        "    def test_g_twice(self):\n        self.assertEqual(helper_mod.g(), 2)\n\n"
                        "    def test_k0_once(self):\n        self.assertEqual(helper_mod.k0(), 0)\n\n"
                        "    def test_k0_twice(self):\n        self.assertEqual(helper_mod.k0(), 0)\n")
        real, ran, lock = overlap.run_break, [], threading.Lock()

        def run_break_up_to(limit):
            def run(*args, **kwargs):
                with lock:
                    if len(ran) >= limit:
                        raise RuntimeError("stopped early")
                    ran.append(args[3])
                return real(*args, **kwargs)
            return run

        with tempfile.TemporaryDirectory() as d:
            git_repo(d, {"helper_mod.py": HELPER, "test_pair.py": resume_tests})
            with mock.patch("overlap.run_break", run_break_up_to(2)), self.assertRaises(RuntimeError):
                screen({}, repo=d)
            saved = list(ran)
            ran.clear()
            with mock.patch("overlap.run_break", run_break_up_to(10 ** 9)):
                resumed_rows = screen({}, repo=d)[1]
            fresh_rows = screen({}, repo=d)[1]  # the resumed run removed its scratch, so this one runs every break
        self.assertEqual(2, len(saved))
        self.assertEqual(1, len(ran))  # three breaks in all: the saved two are not run again
        self.assertFalse(set(saved) & set(ran))
        self.assertEqual(fresh_rows, resumed_rows)

    def kill_run(self, d, tmp):
        """Runs screen on the test file of the repo d with the temp folder tmp, stopped at its first break as a killed run ends."""
        with mock.patch.dict(sys.modules), mock.patch("tempfile.gettempdir", return_value=tmp), mock.patch("overlap.advice", return_value=(1, True)), \
                mock.patch("overlap.run_break", side_effect=RuntimeError("stopped")), self.assertRaises(RuntimeError):
            sys.modules.pop("helper_mod", None)  # an earlier test's helper must not stand in for this repo's
            overlap.screen(str(Path(d, "test_pair.py")))

    def test_a_run_that_raises_leaves_no_scratch_folder(self):
        with tempfile.TemporaryDirectory() as d, tempfile.TemporaryDirectory() as tmp:
            git_repo(d, FILES)
            self.kill_run(d, tmp)
            self.assertEqual([], [p.name for p in Path(tmp).iterdir() if p.is_dir()])

    def test_a_killed_run_untouched_for_a_day_is_cleared_when_a_run_starts_and_a_run_changed_within_a_day_stays(self):
        d, tmp = tempfile.mkdtemp(), tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d)
        self.addCleanup(shutil.rmtree, tmp)
        git_repo(d, FILES)
        killed, working = Path(tmp, "overlap-" + "a" * 12), Path(tmp, "overlap-" + "b" * 12)
        killed_results = Path(tmp, "overlap-" + "a" * 12 + ".jsonl")
        for folder in (killed, working):
            (folder / "w0").mkdir(parents=True)
            (folder / "w0" / "x.py").write_text("")
        killed_results.write_text("")
        day_ago = time.time() - 2 * 86400
        for p in (killed, killed / "w0", killed / "w0" / "x.py", killed_results):
            os.utime(p, (day_ago, day_ago))
        self.kill_run(d, tmp)
        self.assertFalse(killed.exists())
        self.assertFalse(killed_results.exists())
        self.assertTrue(working.exists())

    def test_two_breaks_of_equal_size_in_one_second_each_run_their_own_source(self):
        root = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, root)
        (root / "test_pair.py").write_text("import unittest\nimport helper_mod\n\n\nclass Same(unittest.TestCase):\n"
                                           "    def test_v(self):\n        self.assertEqual(helper_mod.v, 222)\n")
        helper = root / "helper_mod.py"
        codes = []
        for text in ("v = 111\n", "v = 222\n"):  # same size, same mtime: a stale .pyc would be reused
            helper.write_text(text)
            os.utime(helper, (1000, 1000))
            codes.append(overlap.run_tests(root, root, root / "test_pair.py", ["test_pair.Same.test_v"]).returncode)
        self.assertEqual([1, 0], codes)

    def test_a_parent_killed_during_a_hanging_test_leaves_no_test_running_after_the_limit(self):
        root = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, root)
        pid_file = root / "pid.txt"
        (root / "test_pair.py").write_text("import os, time, unittest\n\n\nclass Hang(unittest.TestCase):\n"
                                           "    def test_hang(self):\n"
                                           f"        with open({str(pid_file)!r}, 'w') as f:\n            f.write(str(os.getpid()))\n"
                                           "        time.sleep(600)\n")
        script = ("import sys\nfrom pathlib import Path\nsys.path.insert(0, sys.argv[1])\nimport overlap\n"
                  "root = Path(sys.argv[2])\noverlap.run_tests(root, root, root / 'test_pair.py', ['test_pair.Hang.test_hang'], timeout=2)\n")
        parent = subprocess.Popen([sys.executable, "-c", script, str(Path(overlap.__file__).parent), str(root)])
        deadline = time.monotonic() + 30
        while not pid_file.exists() and time.monotonic() < deadline:
            time.sleep(0.1)
        pid = int(pid_file.read_text())
        parent.kill()
        parent.wait()
        gone = False
        for _ in range(100):  # the time limit is 2 seconds: the test must end well within this wait
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                gone = True
                break
            time.sleep(0.1)
        if not gone:
            os.kill(pid, 9)
        self.assertTrue(gone)

    def test_above_a_tenth_of_the_file_erroring_gives_no_result(self):
        code, rows, _ = screen({"helper_mod.py": HELPER, "test_pair.py": TESTS.split("    def test_k0")[0]})
        self.assertEqual((1, ["no result: 1 of 5 tests error before any break"]), (code, rows))

    def test_no_break_runs_while_the_machine_is_loaded(self):
        for args in (("overlap",), ("overlap", "--story")):
            code, rows, _ = screen({"helper_mod.py": HELPER, "test_pair.py": TESTS}, args, mutations=False)
            self.assertEqual((1, ["no result: load_guard.py does not allow mutations now"]), (code, rows))

    def test_the_map_lists_each_test_and_module(self):
        code, rows, root = screen({"helper_mod.py": HELPER, "test_pair.py": TESTS}, ("overlap", "--map"))
        self.assertEqual(0, code)
        self.assertIn(f"test\tT::Pair.test_c\t{root / 'helper_mod.py'}", rows)
        self.assertIn(f"module\t{root / 'helper_mod.py'}\t22\t18", rows)

    def test_a_break_with_a_stuck_child_finishes_within_timeout(self):
        pids = Path(tempfile.mkdtemp()).resolve() / "pids.txt"
        self.addCleanup(shutil.rmtree, pids.parent)
        stuck_helper = ("import subprocess\n\ndef f(x):\n    p = subprocess.Popen(['sleep', '100'])\n"
                        f"    with open({str(pids)!r}, 'a') as out:\n        out.write(str(p.pid) + '\\n')\n"
                        "    return x + 1\n\ndef g():\n    return 2\n")
        stuck_tests = ("import unittest\nimport helper_mod\n\n\nclass Stuck(unittest.TestCase):\n"
                       "    def test_hangs_with_child(self):\n        self.assertEqual(helper_mod.f(1), 2)\n\n"
                       "    def test_covers_same(self):\n        self.assertEqual(helper_mod.f(2), 3)\n")
        start = time.monotonic()
        code, rows, _ = screen({"helper_mod.py": stuck_helper, "test_pair.py": stuck_tests}, mutations=True)
        elapsed = time.monotonic() - start
        self.assertEqual(0, code)
        self.assertLess(elapsed, 100, "the run must end before the child's 100-second sleep")  # the child would hold the run open until then
        spawned = pids.read_text().split()
        self.assertTrue(spawned, "the helper never started its child")
        for pid in spawned:
            with self.assertRaises(ProcessLookupError):
                os.kill(int(pid), 0)

    def test_story_prints_a_story_body_with_spare_tests_and_their_covers(self):
        code, rows, _ = screen({"helper_mod.py": HELPER, "test_pair.py": TESTS}, ("overlap", "--story"))
        self.assertEqual(0, code)
        body = "\n".join(rows)
        self.assertIn("Summary", body)
        self.assertIn("Spare test", body)
        self.assertIn("test_a", body)
        self.assertIn("test_b", body)
        self.assertIn("test_a_leaked_secret_is_refused", body)
        self.assertIn("Steps", body)
        self.assertIn("Then", body)
        self.assertIn("Files area: T", body)
        self.assertIn("grep -c -E", body)

    def test_story_then_line_runs_as_a_named_check(self):
        with tempfile.TemporaryDirectory() as d:
            git_repo(d, {"helper_mod.py": HELPER, "test_pair.py": TESTS})
            _, rows, _ = screen({}, ("overlap", "--story"), repo=d)
            [then] = [line for line in rows if line.startswith("Then `")]
            command = then.split("`")[1].replace(" T", f" {d}/test_pair.py")
            ran = subprocess.run(shlex.split(command), capture_output=True, text=True)
        self.assertEqual(0, ran.returncode)
        self.assertEqual("1", ran.stdout.strip())

    def test_story_prints_no_spare_tests_for_a_file_with_none(self):
        simple_tests = "import unittest\nimport helper_mod\n\n\nclass Simple(unittest.TestCase):\n    def test_only(self):\n        self.assertEqual(helper_mod.f(1), 2)\n"
        code, rows, _ = screen({"helper_mod.py": HELPER, "test_pair.py": simple_tests}, ("overlap", "--story"))
        self.assertEqual(0, code)
        self.assertEqual(["no spare tests"], rows)
