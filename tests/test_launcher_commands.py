"""Tests for the launcher's root flag, an invalid command, `board`, `bootstrap`, and removed jobs.
"""

import contextlib
import io
import os
import json
import sys
import unittest
from pathlib import Path
from unittest import mock

from _fleet_case import CheckoutHomeCase, _launch
from _support import REPO_ROOT, load_script, looked, quiet, scratch_repo, temp_dir

launcher = load_script("scripts/olivercode", "olivercode_launcher")
from lib import cli, cmd_ghreplay, cmd_install, health_machine, launchd, maintain  # noqa: E402  (load_script put scripts/ on the path)


class TestRootFlag(unittest.TestCase):
    def test_nonexistent_directory_exits(self):
        with self.assertRaises(SystemExit):
            launcher._take_root_flag(["--root", "/definitely/not/a/dir"])

    def test_retired_conform_command_exits_cleanly(self):
        result = _launch("conform")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("'conform' is retired", result.stdout + result.stderr)
        self.assertIn("olivercode health", result.stdout + result.stderr)
        self.assertIn("docs/CONTRACT.md", result.stdout + result.stderr)

    def test_invalid_command_still_fails(self):
        result = _launch("not-a-command")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("'not-a-command' is not a valid command. Guide: olivercode guide", result.stdout + result.stderr)


class TestUsed(unittest.TestCase):
    """A command is counted by name and date only, and a record that cannot be written changes nothing the command returns (#3258)."""

    def run_cmd(self, *argv):
        with mock.patch.object(sys, "argv", ["olivercode", *argv]), contextlib.redirect_stdout(io.StringIO()):
            return launcher.main()

    def test_a_command_is_counted_by_name_and_a_damaged_record_does_not_stop_it(self):
        home = temp_dir(self)
        with mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(home)}):
            self.assertEqual(0, self.run_cmd("never-ship"))
            self.assertEqual(1, self.run_cmd("not-a-command"))
            used = json.loads((home / "used.json").read_text())
            self.assertEqual(1, used["command:never-ship"]["n"])
            self.assertEqual({"v", "since", "command:never-ship"}, set(used))  # a typo is not kept
            (home / "used.json").unlink()
            (home / "used.json").mkdir()  # cannot be written or read as a file
            self.assertEqual(0, self.run_cmd("never-ship"))


class TestBoard(unittest.TestCase):
    """`board fit` reaches intake with its own flags, and any other job prints the usage (#676, #1772)."""

    def test_board_fit_gets_its_own_flags(self):
        with mock.patch.object(sys, "argv", ["olivercode", "board", "fit", "--schedule"]), mock.patch("lib.intake.command_fit", return_value=7) as run:
            self.assertEqual(launcher.main(), 7)
        run.assert_called_once_with(["--schedule"])

    def test_an_unknown_job_prints_the_usage(self):
        for argv in ([], ["sync"]):
            with mock.patch.object(sys, "argv", ["olivercode", "board", *argv]), mock.patch("builtins.print") as out:
                self.assertEqual(launcher.main(), 1)
            out.assert_called_once_with("Usage: olivercode board fit [FLAGS]   (fit takes BODY_FILE --title TITLE --config FILE)")


class TestBootstrap(unittest.TestCase):
    """`bootstrap` executes the project bootstrap manifest: a dry run writes nothing, a run stamps the manifest and makes its folders,
    and a missing template source or a folder with no git repo is refused. Presence is tested in test_bootstrap_output.py."""

    def setUp(self):
        self.tmp = scratch_repo(temp_dir(self, "olivercode-bootstrap-"))

    def _run(self, dry=False, oc=REPO_ROOT):
        return quiet(launcher.command_bootstrap, oc, self.tmp, dry)

    def test_dry_run_writes_nothing(self):
        rc, out = self._run(dry=True)
        self.assertEqual(rc, 0)
        self.assertIn("[NEW      ] .olivercode/policy.json", out)  # #1802
        written = [p for p in self.tmp.rglob("*") if p.is_file() and ".git" not in p.parts]
        self.assertEqual(written, [], "dry run must not write")

    def test_stamps_the_manifest(self):
        rc, out = self._run()
        self.assertEqual(rc, 0)
        self.assertTrue((self.tmp / "QUALITY_BASELINE.md").is_file())
        self.assertTrue((self.tmp / "docs" / "repo-structure-contract.md").is_file())
        for hook in ("pre-commit", "commit-msg"):
            self.assertTrue(os.access(self.tmp / ".githooks" / hook, os.X_OK), hook)

    def _fake_checkout(self, manifest: dict) -> Path:
        """An OliverCode root holding only a bootstrap manifest, so one rule is tested alone."""
        root = temp_dir(self, "olivercode-fakeoc-")
        (root / "shared").mkdir()
        (root / "shared" / "project-bootstrap-manifest.json").write_text(json.dumps(manifest))
        return root

    def test_required_directories_are_made_even_when_no_file_lands_in_them(self):
        oc = self._fake_checkout({"requiredDirectories": ["empty/dir", ".github/workflows"]})
        rc, _ = self._run(oc=oc)
        self.assertEqual(rc, 0)
        self.assertTrue((self.tmp / "empty" / "dir").is_dir())
        self.assertTrue((self.tmp / ".github" / "workflows").is_dir())

    def test_a_template_source_missing_from_the_checkout_fails(self):
        oc = self._fake_checkout({"templatedFiles": [{"source": "core/gone.md", "target": "gone.md"}]})
        rc, out = self._run(oc=oc)
        self.assertEqual(rc, 1)
        self.assertIn("core/gone.md", out)

    def test_refuses_a_non_git_directory(self):
        plain = temp_dir(self, "olivercode-nongit-")
        self.assertEqual(quiet(launcher.command_bootstrap, REPO_ROOT, plain, False)[0], 1, "must refuse a directory with no .git")


class TestOldPython(unittest.TestCase):
    """A command run directly under a python3 older than the minimum re-runs under a newer one, or prints the fix and exits 1 with no traceback (#3248)."""

    def setUp(self):
        self.enterContext(mock.patch.object(cli.sys, "version_info", (3, 9, 6)))
        self.enterContext(mock.patch.dict(os.environ, {}, clear=False))
        os.environ.pop("OLIVERCODE_REEXEC", None)

    def test_a_newer_interpreter_runs_the_same_arguments(self):
        with mock.patch.object(cli, "newer_python", return_value="/new/python3"), mock.patch.object(cli.os, "execv", side_effect=SystemExit(0)) as execv, self.assertRaises(SystemExit):  # a real execv never returns
            cli.use_newer_python(["-m", "lib.cmd_headsdown", "start"], required=True)
        execv.assert_called_once_with("/new/python3", ["/new/python3", "-m", "lib.cmd_headsdown", "start"])

    def test_a_current_interpreter_clears_the_flag_so_a_child_under_an_old_python_switches_too(self):
        os.environ["OLIVERCODE_REEXEC"] = "1"  # inherited from the run's launcher
        with mock.patch.object(cli.sys, "version_info", (3, 12, 4)):
            cli.use_newer_python(["-m", "lib.cmd_headsdown", "start"])
        self.assertNotIn("OLIVERCODE_REEXEC", os.environ)
        with mock.patch.object(cli, "newer_python", return_value="/new/python3"), mock.patch.object(cli.os, "execv", side_effect=SystemExit(0)) as execv, self.assertRaises(SystemExit):
            cli.use_newer_python(["-m", "lib.cmd_headsdown", "start"], required=True)  # the child, now under 3.9 with no flag
        execv.assert_called_once()

    def test_no_newer_interpreter_names_the_version_the_minimum_and_the_fix_for_a_command_and_not_for_the_launcher(self):
        with mock.patch.object(cli, "newer_python", return_value=None):
            cli.use_newer_python(["x"])
            with self.assertRaises(SystemExit) as stop:
                cli.use_newer_python(["x"], required=True)
        for part in ("3.9", cli.MIN_PYTHON_TEXT, cli.PYTHON_FIX):
            self.assertIn(part, str(stop.exception.code))


class TestRemovedJobs(CheckoutHomeCase):
    """A job the user unscheduled stays off through install and health, and its schedule command turns it back on (#1609)."""

    def setUp(self):
        super().setUp()
        self.run = self.enterContext(mock.patch.object(launchd.subprocess, "run", return_value=mock.Mock(returncode=0, stderr="")))
        self.enterContext(mock.patch.object(launchd, "supported", return_value=True))
        self.enterContext(mock.patch.object(launchd, "newer_python", return_value="/usr/bin/python3"))
        self.enterContext(mock.patch.object(launchd, "real_home", return_value=True))
        quiet(maintain.schedule, False)  # the daily job starts removed in every test

    def loaded_labels(self):
        """The labels launchctl was asked to bootstrap since the last reset."""
        return [Path(c.args[0][3]).stem for c in self.run.call_args_list if c.args and c.args[0][:2] == ["launchctl", "bootstrap"]]

    def test_install_leaves_a_removed_job_off_and_names_the_command_that_turns_it_back_on(self):
        self.run.reset_mock()
        _, out = quiet(cmd_install._schedule_jobs)
        self.assertEqual([cmd_ghreplay.LABEL], self.loaded_labels())
        self.assertIn("daily maintenance job is off, because you removed it. Turn it back on with `olivercode maintain --schedule`", out)

    def test_health_prints_one_information_line_and_no_failure_for_a_removed_job(self):
        self.enterContext(mock.patch.object(health_machine, "install_linked", return_value=True))
        self.enterContext(mock.patch.object(launchd, "loaded", side_effect=lambda label: label != maintain.LABEL))
        result, out = looked(health_machine._check_scheduled_jobs, self.tmp / "agents")
        self.assertEqual(0, result[1])
        self.assertEqual(1, out.count("[INFO]"))
        self.assertNotIn("[FAIL]", out)
        self.assertIn("The daily maintenance job is off, because you removed it. `olivercode maintain --schedule` turns it back on", out)

    def test_the_schedule_command_turns_a_removed_job_back_on_and_later_installs_keep_it_on(self):
        self.assertEqual(0, quiet(maintain.command_maintain, ["--schedule"], None, None)[0])
        self.assertFalse(launchd.is_removed(maintain.LABEL))
        self.assertIn(maintain.LABEL, self.loaded_labels())
        self.run.reset_mock()
        quiet(cmd_install._schedule_jobs)
        self.assertIn(maintain.LABEL, self.loaded_labels())
