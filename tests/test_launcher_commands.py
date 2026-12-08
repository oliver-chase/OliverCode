"""Tests for the launcher's command surface: `install`, `uninstall`, the root flag, argument
handling, `board`, `bootstrap`, and removed jobs.

Argument handling gets tests because an ignored unknown flag is a wrong success:
`sync-hooks --root /somewhere` would sync the default fleet and report that it worked.
"""

import os
import json
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

from _support import REPO_ROOT, load_script, quiet, scratch_repo, temp_dir

LAUNCHER = REPO_ROOT / "scripts" / "olivercode"
launcher = load_script("scripts/olivercode", "olivercode_launcher")
from lib import cmd_ghreplay, cmd_install, health_checks, health_machine, launchd, maintain  # noqa: E402  (load_script put scripts/ on the path)


def _launch(*args, cwd=REPO_ROOT, env=None):
    return subprocess.run([sys.executable, str(LAUNCHER), *args], capture_output=True, text=True, cwd=str(cwd), env=env)


class HomeCase(unittest.TestCase):
    """A test case whose home folder is a fresh temporary folder."""

    def setUp(self):
        self.tmp = temp_dir(self)
        self.enterContext(mock.patch.object(Path, "home", staticmethod(lambda: self.tmp)))
        self.enterContext(mock.patch.dict(os.environ, {"HOME": str(self.tmp), "OLIVERCODE_HOME": str(self.tmp / "oc-home")}))
        self.root = self._make_checkout()

    def _make_checkout(self, path=None, init=True):
        """A throwaway OliverCode checkout with gates and one skill, so no test touches the real clone or its git config.

        init=True makes it a repo of its own; init=False only makes the folder, so it can sit inside another repo.
        """
        root = Path(path) if path else self.tmp / "checkout"
        if init:
            scratch_repo(root)
        else:
            root.mkdir(parents=True, exist_ok=True)
        (root / "skills" / "demo-skill").mkdir(parents=True)
        (root / "skills" / "demo-skill" / "SKILL.md").write_text("---\nname: demo-skill\n---\n")
        (root / "docs").mkdir()
        (root / "CLAUDE.md").write_text("rules\n")
        (root / "docs" / "VOICE.md").write_text("voice\n")
        (root / ".githooks").mkdir()
        (root / ".githooks" / "pre-commit").write_text("#!/bin/sh\n")
        (root / ".githooks" / "pre-commit").chmod(0o755)
        return root

    def _claude(self):
        (self.tmp / ".claude").mkdir(parents=True, exist_ok=True)
        return self.tmp / ".claude"


class TestRootFlag(unittest.TestCase):
    def test_nonexistent_directory_exits(self):
        with self.assertRaises(SystemExit):
            launcher._take_root_flag(["--root", "/definitely/not/a/dir"])

    def test_invalid_command_still_fails(self):
        result = _launch("not-a-command")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("'not-a-command' is not a valid command. Guide: olivercode guide", result.stdout + result.stderr)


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
        self.assertIn('-m "No test: files copied by olivercode bootstrap"', out)  # the printed commit passes the test gate (#1820)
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


class TestRemovedJobs(HomeCase):
    """A job the user unscheduled stays off through install and health, and its schedule command turns it back on (#1609)."""

    def setUp(self):
        super().setUp()
        self.run = self.enterContext(mock.patch.object(launchd.subprocess, "run", return_value=mock.Mock(returncode=0, stderr="")))
        self.enterContext(mock.patch.object(launchd, "supported", return_value=True))
        self.enterContext(mock.patch.object(launchd, "newer_python", return_value="/usr/bin/python3"))
        self.enterContext(mock.patch.object(cmd_install, "real_home", return_value=True))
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
        result, out = quiet(health_checks._check_scheduled_jobs, self.tmp / "agents")
        self.assertEqual(0, result[1])
        self.assertEqual(1, out.count("[INFO]"))
        self.assertNotIn("[FAIL]", out)
        self.assertIn("The daily maintenance job is off, because you removed it. `olivercode maintain --schedule` turns it back on", out)

    def test_the_schedule_command_turns_a_removed_job_back_on_and_later_installs_keep_it_on(self):
        self.assertEqual(0, quiet(maintain.command_maintain, ["--schedule"])[0])
        self.assertFalse(launchd.is_removed(maintain.LABEL))
        self.assertIn(maintain.LABEL, self.loaded_labels())
        self.run.reset_mock()
        quiet(cmd_install._schedule_jobs)
        self.assertIn(maintain.LABEL, self.loaded_labels())
