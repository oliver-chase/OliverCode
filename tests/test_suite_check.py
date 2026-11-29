"""A repo's suite is read for serial runs, a command run twice and a dead test file, without running or changing anything (#1646).

Each test writes its own small repo into a scratch folder: a validation script, hooks, docs/SUITE-CHECKS.json, workflows and test
files. No real repo is read, and nothing runs, because the check only reads files.
"""

import json
import os
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))  # so `-m unittest tests.test_suite_check` finds _support
from _support import REPO_ROOT, temp_dir  # noqa: E402

sys.path.insert(0, str(REPO_ROOT / "scripts"))
from lib import suite_check  # noqa: E402

UNITTEST_BODY = "import unittest\n\n\nclass T(unittest.TestCase):\n    def test_a(self):\n        self.assertTrue(True)\n"
PYTEST_BODY = "def test_a():\n    assert True\n"


def make_repo(case, files):
    """A scratch repo with each {relative path: text} written in it."""
    root = temp_dir(case)
    for rel, text in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return root


def check(case, files):
    return suite_check.check(make_repo(case, files))


class SerialRuns(unittest.TestCase):
    def test_a_loop_over_test_files_is_serial_and_offers_the_runner(self):
        found = check(self, {
            "scripts/validate.sh": "#!/usr/bin/env bash\nfor f in tests/test_*.py; do\n  python3 -m unittest \"$f\"\ndone\n",
            "tests/test_a.py": UNITTEST_BODY,
        })
        self.assertIsNotNone(found["serial"])
        self.assertTrue(found["serial"]["in_loop"])
        self.assertEqual(found["serial"]["places"], ["scripts/validate.sh:3"])
        self.assertEqual(found["serial"]["offer"], suite_check.PARALLEL_RUNNER)
        self.assertIsNone(found["serial"]["offer_blocked_by"])

    def test_no_runner_is_offered_when_a_test_is_pytest_style(self):
        found = check(self, {
            "scripts/validate.sh": "python3 -m unittest discover -s tests\n",
            "tests/test_a.py": UNITTEST_BODY,
            "tests/test_b.py": PYTEST_BODY,
        })
        self.assertIsNotNone(found["serial"])
        self.assertIsNone(found["serial"]["offer"])
        self.assertIn("tests/test_b.py", found["serial"]["offer_blocked_by"])

    def test_no_runner_is_offered_when_a_test_sits_outside_the_runner_folders(self):
        found = check(self, {
            "scripts/validate.sh": "python3 -m unittest discover -s lib\n",
            "lib/test_a.py": UNITTEST_BODY,
        })
        self.assertIsNone(found["serial"]["offer"])
        self.assertIn("lib/test_a.py", found["serial"]["offer_blocked_by"])

    def test_the_parallel_runner_is_not_serial(self):
        found = check(self, {
            "scripts/validate.sh": "python3 \"${SCRIPT_DIR}/smoke_runner.py\" \"$REPO_ROOT\" || exit 1\n",
            "tests/test_a.py": UNITTEST_BODY,
        })
        self.assertIsNone(found["serial"])


class RepeatedCommands(unittest.TestCase):
    def test_a_command_run_in_two_places_lists_both(self):
        found = check(self, {
            "scripts/validate.sh": "PYTHONPATH=scripts python3 -m lib.engine_only\n",
            "docs/SUITE-CHECKS.json": json.dumps({"checks": [
                {"name": "engine only", "files": ["*"], "command": "PYTHONPATH=scripts python3 -m lib.engine_only"}]}, indent=2),
        })
        self.assertEqual(len(found["repeated"]), 1)
        self.assertEqual(found["repeated"][0]["command"], "python3 -m lib.engine_only")
        self.assertEqual(found["repeated"][0]["places"], ["docs/SUITE-CHECKS.json:8", "scripts/validate.sh:1"])

    def test_one_run_lists_nothing(self):
        found = check(self, {"scripts/validate.sh": "python3 scripts/tool.py\n"})
        self.assertEqual(found["repeated"], [])


class DeadTestFiles(unittest.TestCase):
    def test_a_test_file_no_run_reaches_is_listed_with_where_it_looked(self):
        found = check(self, {
            "scripts/validate.sh": "python3 -m unittest tests.test_a\n",
            "tests/test_a.py": UNITTEST_BODY,
            "tests/test_b.py": UNITTEST_BODY,
        })
        self.assertEqual([d["file"] for d in found["dead"]], ["tests/test_b.py"])
        self.assertEqual(found["dead"][0]["looked_in"], ["scripts/validate.sh"])

    def test_the_parallel_runner_reaches_the_default_folders(self):
        found = check(self, {
            "scripts/validate.sh": "python3 \"${SCRIPT_DIR}/smoke_runner.py\" \"$REPO_ROOT\" || exit 1\n",
            "tests/test_a.py": UNITTEST_BODY,
            "skills/x/scripts/test_b.py": UNITTEST_BODY,
        })
        self.assertEqual(found["dead"], [])

    def test_a_runner_folder_argument_leaves_other_folders_dead(self):
        found = check(self, {
            "scripts/validate.sh": "python3 scripts/lib/smoke_runner.py . tests\n",
            "tests/test_a.py": UNITTEST_BODY,
            "skills/x/scripts/test_b.py": UNITTEST_BODY,
        })
        self.assertEqual([d["file"] for d in found["dead"]], ["skills/x/scripts/test_b.py"])

    def test_a_script_run_by_the_validation_is_read_for_its_test_runs(self):
        found = check(self, {
            "scripts/validate.sh": "bash scripts/run-tests.sh\n",
            "scripts/run-tests.sh": "python3 -m unittest tests.test_a\n",
            "tests/test_a.py": UNITTEST_BODY,
        })
        self.assertEqual(found["dead"], [])
        self.assertIn("scripts/run-tests.sh", found["sources"])


class CannotTell(unittest.TestCase):
    def test_a_test_command_with_a_variable_is_unknown_and_lists_no_dead_file(self):
        found = check(self, {
            "scripts/validate.sh": "python3 -m unittest \"$MODULE\"\n",
            "tests/test_a.py": UNITTEST_BODY,
            "tests/test_b.py": UNITTEST_BODY,
        })
        self.assertEqual(found["unknown"], [{"where": "scripts/validate.sh:1", "command": "python3 -m unittest $MODULE"}])
        self.assertEqual(found["dead"], [])

    def test_an_unmodeled_test_runner_is_unknown(self):
        found = check(self, {
            "scripts/validate.sh": "npm test\n",
            "tests/test_a.py": UNITTEST_BODY,
        })
        self.assertEqual(len(found["unknown"]), 1)
        self.assertEqual(found["dead"], [])

    def test_a_test_run_of_an_unreadable_shell_file_is_unknown(self):
        found = check(self, {
            "scripts/validate.sh": "bash scripts/missing-tests.sh\n",
            "tests/test_a.py": UNITTEST_BODY,
        })
        self.assertEqual(len(found["unknown"]), 1)
        self.assertEqual(found["dead"], [])


class ReadOnly(unittest.TestCase):
    def test_a_check_changes_no_file_and_runs_no_command(self):
        root = make_repo(self, {
            "scripts/validate.sh": "for f in tests/test_*.py; do python3 -m unittest \"$f\"; done\n",
            "tests/test_a.py": UNITTEST_BODY,
            "tests/test_b.py": UNITTEST_BODY,
        })

        def snapshot():
            return {str(p): (p.stat().st_mtime_ns, p.stat().st_size) for p in root.rglob("*") if p.is_file()}

        before = snapshot()
        with mock.patch.object(subprocess, "run", side_effect=AssertionError("no command may run")), \
                mock.patch.object(subprocess, "Popen", side_effect=AssertionError("no command may run")), \
                mock.patch.object(os, "system", side_effect=AssertionError("no command may run")):
            suite_check.check(root)
        self.assertEqual(snapshot(), before)


if __name__ == "__main__":
    unittest.main()
