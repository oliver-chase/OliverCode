"""Validation throughput (#757): the parallel gate runner, the per-run timeout and retry, and the smoke runner (scripts/lib/validate_gates.py, smoke_runner.py)."""

import io
import os
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))  # so `python3 -m unittest tests.test_validate_gates` finds _support
from _support import REPO_ROOT, git, git_env, scratch_repo, temp_dir

sys.path.insert(0, str(REPO_ROOT / "scripts" / "lib"))
import smoke_runner  # noqa: E402
import validate_gates  # noqa: E402


def run(gates, **kw):
    out, err = io.StringIO(), io.StringIO()
    code = validate_gates.run_gates(gates, out=out, err=err, **kw)
    return code, out.getvalue(), err.getvalue()


def fake_machine(case, memory, cores=8):
    """CORES cores, MEMORY GB available, load 1, no OLIVERCODE_VALIDATE_ setting and an OliverCode home of the test's own.
    Returns the memory reading's mock."""
    env = mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(temp_dir(case)), "OLIVERCODE_VALIDATE_JOBS": "",
                                       "OLIVERCODE_VALIDATE_TIMEOUT": ""})
    patches = [env, mock.patch("os.cpu_count", return_value=cores), mock.patch("os.getloadavg", return_value=(1.0, 0, 0)),
               mock.patch.object(smoke_runner, "available_gb", return_value=memory)]
    mocks = [p.start() for p in patches]
    for p in patches:
        case.addCleanup(p.stop)
    return mocks[-1]


class ParallelGates(unittest.TestCase):
    def test_output_replays_in_the_order_given_even_when_a_later_gate_finishes_first(self):
        code, out, _ = run([("slow", "sleep 0.6; echo slow-done"), ("fast", "echo fast-done")], timeout=20)
        self.assertEqual(0, code)
        self.assertLess(out.index("slow-done"), out.index("fast-done"))

    def test_any_failing_gate_fails_the_run_with_its_exit_code_and_every_gate_still_reports(self):
        code, out, _ = run([("a", "echo a-out"), ("b", "echo b-out; exit 3"), ("c", "echo c-out; exit 5")], timeout=20)
        self.assertEqual(3, code)
        for word in ("a-out", "b-out", "c-out"):
            self.assertIn(word, out)

    def test_gates_overlap_in_time(self):
        import time
        began = time.monotonic()
        code, _, _ = run([(f"g{i}", "sleep 1") for i in range(4)], timeout=20)
        self.assertEqual(0, code)
        self.assertLess(time.monotonic() - began, 3.0)

    def test_a_stalled_gate_is_stopped_once_named_and_never_started_again(self):
        """#1072: a gate past the budget fails the run with exit 124 and its name, and no retry starts it a second time."""
        marker = temp_dir(self) / "starts"
        code, out, err = run([("ok", "echo fine"), ("hangs", f'echo x >> "{marker}"; sleep 60')], timeout=0.6)
        self.assertEqual(validate_gates.TIMEOUT_EXIT, code)
        self.assertIn("fine", out)
        self.assertIn("stalled gate 'hangs'", out)
        self.assertIn("'hangs' still running after", err)
        self.assertEqual(1, len(marker.read_text().split()))
        self.assertNotIn("again", err)

    def test_the_timeout_comes_from_the_environment_and_scales_with_load(self):
        fake_machine(self, memory=64)
        with mock.patch.dict(os.environ, {"OLIVERCODE_VALIDATE_TIMEOUT": "123"}):
            self.assertEqual(123, validate_gates.default_timeout())
        with mock.patch.dict(os.environ, {"OLIVERCODE_VALIDATE_TIMEOUT": ""}), mock.patch("os.cpu_count", return_value=8), \
                mock.patch("os.getloadavg", return_value=(1.0, 0, 0)):
            self.assertEqual(validate_gates.BASE_BUDGET, validate_gates.default_timeout())
        with mock.patch.dict(os.environ, {"OLIVERCODE_VALIDATE_TIMEOUT": ""}), mock.patch("os.cpu_count", return_value=8), \
                mock.patch("os.getloadavg", return_value=(40.0, 0, 0)):
            self.assertEqual(validate_gates.BASE_BUDGET * validate_gates.MAX_SCALE, validate_gates.default_timeout())

    def test_a_run_that_memory_or_another_validation_can_bound_gets_the_largest_budget(self):
        memory = fake_machine(self, memory=3)
        largest = validate_gates.BASE_BUDGET * validate_gates.MAX_SCALE
        self.assertEqual(largest, validate_gates.default_timeout())
        memory.return_value = 64
        self.assertEqual(validate_gates.BASE_BUDGET, validate_gates.default_timeout())
        with smoke_runner.share():
            self.assertEqual(largest, validate_gates.default_timeout())
        self.assertEqual(validate_gates.BASE_BUDGET, validate_gates.default_timeout())
        memory.return_value = 3
        with mock.patch.dict(os.environ, {"OLIVERCODE_VALIDATE_JOBS": "8"}):
            self.assertEqual(validate_gates.BASE_BUDGET, validate_gates.default_timeout())

    def test_each_gate_prints_a_line_when_it_starts_and_when_it_finishes_and_its_output_still_replays(self):
        code, out, err = run([("one", "echo one-out"), ("two", "echo two-out; exit 4")], timeout=20)
        self.assertEqual(4, code)
        self.assertIn("=== validate: gate 'one' started", err)
        self.assertRegex(err, r"=== validate: gate 'one' passed in \d+s ===")
        self.assertRegex(err, r"=== validate: gate 'two' failed \(exit 4\) in \d+s ===")
        self.assertLess(out.index("one-out"), out.index("two-out"))
        self.assertNotIn("started", out)

    def test_a_run_past_its_budget_fails_and_names_the_gate_still_running_with_the_load(self):
        code, _, err = run([("quick", "true"), ("slow", "sleep 60")], timeout=1.0)
        self.assertEqual(validate_gates.TIMEOUT_EXIT, code)
        self.assertRegex(err, r"gate 'slow' still running after \d+s at the 1s budget .*load [\d.]+ on \d+ cores")
        self.assertIn("bash scripts/validate.sh --gate slow", err)
        self.assertNotIn("again", err)

    def test_at_most_max_gates_run_at_once_and_the_rest_wait_their_turn(self):
        import time
        began = time.monotonic()
        code, _, err = run([(f"g{i}", "sleep 0.5") for i in range(4)], timeout=20, max_gates=2)
        self.assertEqual(0, code)
        self.assertGreaterEqual(time.monotonic() - began, 1.0)
        self.assertIn("'g1' started (2 running, 2 waiting)", err)
        self.assertNotIn("(3 running", err)
        self.assertIn("at most 2 at once", err)

    def test_gates_the_budget_never_reached_are_named_and_fail_the_run(self):
        code, out, err = run([("hangs", "sleep 60"), ("later", "echo later-out")], timeout=0.6, max_gates=1)
        self.assertEqual(validate_gates.TIMEOUT_EXIT, code)
        self.assertIn("never started before the budget: later", err)
        self.assertIn("stalled gate 'later'", out)

    def test_the_gate_cap_defaults_to_the_core_count(self):
        with mock.patch.dict(os.environ, {"OLIVERCODE_VALIDATE_GATES": ""}), mock.patch("os.cpu_count", return_value=8):
            self.assertEqual(8, validate_gates.default_max_gates())
        with mock.patch.dict(os.environ, {"OLIVERCODE_VALIDATE_GATES": "0.5"}):
            self.assertEqual(1, validate_gates.default_max_gates())  # a cap under one still runs one gate
        with mock.patch.dict(os.environ, {"OLIVERCODE_VALIDATE_GATES": "3"}):
            self.assertEqual(3, validate_gates.default_max_gates())

    def test_validate_sh_lists_each_gate_once_and_runs_one_by_name(self):
        text = (REPO_ROOT / "scripts" / "validate.sh").read_text(encoding="utf-8")
        self.assertIn("GATES=(precommit fleet bloat quality refs docs limits smoke)", text)
        done = subprocess.run(["bash", str(REPO_ROOT / "scripts" / "validate.sh"), "--gate", "nonesuch"], capture_output=True, text=True)
        self.assertEqual(2, done.returncode)


class SmokeRunner(unittest.TestCase):
    def make(self, body):
        root = temp_dir(self, "olivercode-smoke-")
        home = mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(root / "home")})
        home.start()
        self.addCleanup(home.stop)
        (root / "tests").mkdir()
        (root / "tests" / "test_a.py").write_text(
            f"import unittest\nclass T(unittest.TestCase):\n    def test_x(self):\n        {body}\n", encoding="utf-8")
        return root

    def test_a_passing_module_is_counted(self):
        out = io.StringIO()
        self.assertEqual(0, smoke_runner.run(self.make("pass"), out))
        self.assertIn("Ran 1 tests across 1 modules, all passed", out.getvalue())

    def test_a_failing_module_is_replayed_and_fails_the_run(self):
        out = io.StringIO()
        self.assertEqual(1, smoke_runner.run(self.make("self.fail('boom')"), out))
        self.assertIn("--- test_a ---", out.getvalue())
        self.assertIn("boom", out.getvalue())

    def test_a_bootstrapped_repo_runs_its_copy_on_every_module(self):
        root = self.make("self.fail('boom')")
        scratch_repo(root)
        (root / "tests" / "test_b.py").write_text((root / "tests" / "test_a.py").read_text().replace("self.fail('boom')", "pass"))
        env = git_env(OLIVERCODE_HOME=str(root / "home"))
        subprocess.run([sys.executable, str(REPO_ROOT / "scripts" / "olivercode"), "bootstrap", str(root)], env=env, check=True,
                       capture_output=True)
        copy = root / "scripts" / "smoke_runner.py"
        self.assertEqual((REPO_ROOT / "scripts" / "lib" / "smoke_runner.py").read_bytes(), copy.read_bytes())
        # No argument and another working folder: the copy finds the repo that holds it.
        done = subprocess.run([sys.executable, str(copy)], cwd=temp_dir(self), env=env, capture_output=True, text=True)
        self.assertEqual(1, done.returncode, done.stdout + done.stderr)
        self.assertIn("--- test_a ---", done.stdout)
        self.assertIn("boom", done.stdout)
        self.assertIn("Ran 2 tests across 2 modules, 1 failed: test_a", done.stdout)

    def test_named_folders_replace_the_defaults_and_same_named_modules_keep_their_own_timings(self):
        root = self.make("pass")
        for folder in ("a/unit", "b/unit"):
            (root / folder).mkdir(parents=True)
            (root / folder / "test_same.py").write_text("import unittest\nclass T(unittest.TestCase):\n    def test_x(self):\n        pass\n")
        out = io.StringIO()
        with mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(temp_dir(self))}):  # timings are saved only to a home that exists
            self.assertEqual(0, smoke_runner.run(root, out, folders=[root / "a" / "unit", root / "b" / "unit"]))
            self.assertIn("Ran 2 tests across 2 modules, all passed", out.getvalue())
            self.assertEqual({"a-unit-test_same", "b-unit-test_same"}, set(smoke_runner.load_timings(root)))

    def test_a_named_folder_with_no_module_fails_and_says_where(self):
        root = self.make("pass")
        (root / "empty").mkdir()
        out = io.StringIO()
        self.assertEqual(1, smoke_runner.run(root, out, folders=[root / "empty"]))
        self.assertIn(f"No test module found in {root / 'empty'}", out.getvalue())

    def test_a_run_that_finds_no_module_fails_and_says_where_it_looked(self):
        root = temp_dir(self, "olivercode-smoke-")
        out = io.StringIO()
        self.assertEqual(1, smoke_runner.run(root, out))
        self.assertIn("No test module found in", out.getvalue())

    def test_a_module_still_running_is_named_with_its_time_and_left_running(self):
        root = self.make("import time; time.sleep(1.5)")
        out = io.StringIO()
        with mock.patch.object(smoke_runner, "HANG_SECONDS", 0.5):
            self.assertEqual(0, smoke_runner.run(root, out))
        self.assertIn("test_a has run for", out.getvalue())
        self.assertIn("still running", out.getvalue())

    def test_a_run_creates_no_olivercode_home(self):
        root = self.make("pass")
        self.assertEqual(0, smoke_runner.run(root, io.StringIO()))
        self.assertFalse((root / "home").exists())

    def test_two_repos_keep_their_own_timings_and_worktrees_share_them(self):
        first, second = self.make("pass"), self.make("pass")
        for root in (first, second):
            scratch_repo(root)
        with mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(temp_dir(self))}):
            smoke_runner.save_timings({"test_a": 1.0}, first)
            smoke_runner.save_timings({"test_a": 9.0}, second)
            self.assertEqual({"test_a": 1.0}, smoke_runner.load_timings(first))
            self.assertEqual({"test_a": 9.0}, smoke_runner.load_timings(second))
            self.assertEqual(0, smoke_runner.run(first, io.StringIO()))
            self.assertEqual({"test_a": 9.0}, smoke_runner.load_timings(second))
            git(first, "commit", "-q", "--allow-empty", "--no-verify", "-m", "First commit")
            tree = temp_dir(self) / "tree"
            git(first, "worktree", "add", "-q", str(tree))
            self.assertEqual(smoke_runner.timings_file(first), smoke_runner.timings_file(tree))
            with mock.patch.dict(os.environ, {"GIT_DIR": str(second / ".git")}):
                self.assertEqual(smoke_runner.timings_file(tree), smoke_runner.timings_file(first))
                self.assertNotEqual(smoke_runner.timings_file(first), smoke_runner.timings_file(second))

    def test_parallelism_comes_from_the_core_count_and_can_be_overridden(self):
        fake_machine(self, memory=64, cores=12)
        self.assertEqual(12, smoke_runner.jobs())
        with mock.patch.dict(os.environ, {"OLIVERCODE_VALIDATE_JOBS": "3"}):
            self.assertEqual(3, smoke_runner.jobs())


class JobsFollowMemoryAndSharing(unittest.TestCase):
    """#1639: one runner starts no more test processes than the cores, the available memory and the other runners leave."""

    def run_two_modules(self):
        """Run a two module repo and return (what the run printed, the pool sizes it used)."""
        root = temp_dir(self)
        (root / "tests").mkdir()
        for name in ("test_a", "test_b"):
            (root / "tests" / f"{name}.py").write_text("import unittest\nclass T(unittest.TestCase):\n    def test_x(self):\n        pass\n")
        out = io.StringIO()
        with mock.patch.object(smoke_runner, "ThreadPoolExecutor", wraps=smoke_runner.ThreadPoolExecutor) as pool:
            self.assertEqual(0, smoke_runner.run(root, out))
        return out.getvalue(), [c.kwargs["max_workers"] for c in pool.call_args_list]

    def test_little_memory_sets_the_number_which_is_read_once_and_said(self):
        memory = fake_machine(self, memory=3)
        out, sizes = self.run_two_modules()
        self.assertIn("Test processes at once: 3, set by available memory", out)
        self.assertEqual([3], sizes)
        self.assertEqual(1, memory.call_count)

    def test_plenty_of_memory_runs_one_process_per_core(self):
        memory = fake_machine(self, memory=8)
        out, sizes = self.run_two_modules()
        self.assertIn("Test processes at once: 8, set by the core count", out)
        self.assertEqual([8], sizes)
        memory.return_value = 64
        self.assertEqual(8, smoke_runner.jobs())

    def test_almost_no_memory_still_runs_two_and_one_on_a_single_core(self):
        memory = fake_machine(self, memory=1)
        self.assertEqual(2, smoke_runner.jobs())
        memory.return_value = 0
        self.assertEqual(2, smoke_runner.jobs())
        with mock.patch("os.cpu_count", return_value=1):
            self.assertEqual(1, smoke_runner.jobs())

    def test_the_users_number_is_used_whatever_the_memory_and_whatever_else_runs(self):
        fake_machine(self, memory=1)
        with smoke_runner.share(), mock.patch.dict(os.environ, {"OLIVERCODE_VALIDATE_JOBS": "11"}):
            out, sizes = self.run_two_modules()
        self.assertIn("Test processes at once: 11, set by OLIVERCODE_VALIDATE_JOBS", out)
        self.assertEqual([11], sizes)

    def test_memory_that_cannot_be_read_runs_one_process_per_core(self):
        fake_machine(self, memory=None)
        self.assertEqual(8, smoke_runner.jobs())

    def test_each_system_gives_whole_gb_and_a_failed_read_gives_none(self):
        done = subprocess.CompletedProcess([], 0, stdout=f"50\n{7 * 2**30}\n")
        with mock.patch.object(smoke_runner.sys, "platform", "darwin"), \
                mock.patch.object(smoke_runner.subprocess, "run", return_value=done) as call:
            self.assertEqual(3, smoke_runner.available_gb())
            self.assertEqual(["kern.memorystatus_level", "hw.memsize"], call.call_args.args[0][-2:])
            call.side_effect = subprocess.CalledProcessError(1, "sysctl")
            self.assertIsNone(smoke_runner.available_gb())
        meminfo = f"MemTotal: 9999999 kB\nMemAvailable:    {3 * 2**20 + 5} kB\n"
        with mock.patch.object(smoke_runner.sys, "platform", "linux"), \
                mock.patch.object(smoke_runner.Path, "read_text", return_value=meminfo) as read:
            self.assertEqual(3, smoke_runner.available_gb())
            read.return_value = "MemTotal: 9999999 kB\n"
            self.assertIsNone(smoke_runner.available_gb())
            read.side_effect = FileNotFoundError
            self.assertIsNone(smoke_runner.available_gb())

    def test_a_runner_takes_only_what_the_running_ones_leave_and_at_least_one(self):
        memory = fake_machine(self, memory=64)
        with mock.patch.dict(os.environ, {"OLIVERCODE_VALIDATE_JOBS": "5"}):
            first = smoke_runner.share()
            first.__enter__()
        self.addCleanup(first.__exit__, None, None, None)
        out, sizes = self.run_two_modules()
        self.assertIn("Test processes at once: 3, set by what other validations leave", out)
        self.assertEqual([3], sizes)
        memory.return_value = 6
        with smoke_runner.share() as second:
            self.assertEqual((1, 5), second)
            with smoke_runner.share() as nested:  # every slot is taken, and it still starts at once
                self.assertEqual((1, 6), nested)
        memory.return_value = None
        with smoke_runner.share() as unread:
            self.assertEqual((3, 5), unread)

    def test_a_runner_that_ended_or_was_killed_holds_nothing(self):
        fake_machine(self, memory=64)
        with smoke_runner.share() as ended:
            self.assertEqual((8, 0), ended)
        code = ("import sys, time; sys.path.insert(0, sys.argv[1]); import smoke_runner\n"
                "with smoke_runner.share():\n    print('held', flush=True)\n    time.sleep(60)\n")
        runner = subprocess.Popen([sys.executable, "-c", code, str(REPO_ROOT / "scripts" / "lib")], stdout=subprocess.PIPE, text=True,
                                  env={**os.environ, "OLIVERCODE_VALIDATE_JOBS": "5"})
        self.addCleanup(runner.stdout.close)
        self.addCleanup(runner.wait)
        self.addCleanup(runner.kill)
        self.assertEqual("held\n", runner.stdout.readline())
        with smoke_runner.share() as beside:
            self.assertEqual((3, 5), beside)
        runner.kill()
        runner.wait()
        with smoke_runner.share() as after:
            self.assertEqual((8, 0), after)

    def test_with_no_home_nothing_is_shared_and_none_is_created(self):
        fake_machine(self, memory=64)
        absent = temp_dir(self) / "absent"
        with mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(absent)}), smoke_runner.share() as first, smoke_runner.share() as second:
            self.assertEqual([(8, 0), (8, 0)], [first, second])
            self.assertFalse(smoke_runner.bounded())
        self.assertFalse(absent.exists())


if __name__ == "__main__":
    unittest.main()
