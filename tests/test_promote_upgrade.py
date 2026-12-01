"""Promote rehearses the update a main user runs before it moves main, and tags main's old head first (#1389). That update
finishes cleanly, removes what the release dropped and names what it no longer syncs (#1595)."""

import json
import os
import subprocess
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

from _support import git, quiet, temp_dir
import test_land
from lib import cmd_fleet, cmd_install

REPO_ROOT = Path(__file__).resolve().parent.parent
setUpModule = test_land.setUpModule  # unittest runs setUpModule only for the module that defines the class, so this file borrows test_land's template


class TestPromoteUpgrade(test_land.TestPromote):
    """The promote fixture of test_land, with its own tests only."""

    def rehearsal(self, repo, wt, head):
        self.rehearsed.append(head)
        return self.rehearsal_result

    def setUp(self):
        self.rehearsed, self.rehearsal_result = [], (True, "")
        super().setUp()

    def test_a_passing_rehearsal_goes_on_to_validation_and_tags_main_before_moving_it(self):
        old, stg = self.sha("origin/main"), self.sha("origin/staging")
        code, out = self.promote()
        git(self.main, "fetch", "-q", "origin", "--tags")
        self.assertEqual(0, code, out)
        self.assertEqual([stg], self.rehearsed)
        self.assertEqual([True, True, True], self.runs)
        self.assertEqual(old, self.sha("refs/tags/archive/main-" + time.strftime("%Y-%m-%d")))
        self.assertEqual(stg, self.sha("origin/main"))

    def test_a_failing_rehearsal_pushes_nothing_and_prints_the_step_and_its_output(self):
        main = self.sha("origin/main")
        self.rehearsal_result = (False, "Upgrade rehearsal failed at: olivercode update\n'conform' is not a valid command.")
        code, out = self.promote()
        git(self.main, "fetch", "-q", "origin", "--tags")
        self.assertEqual(1, code)
        self.assertIn("failed at: olivercode update", out)
        self.assertIn("'conform' is not a valid command", out)
        self.assertEqual([True, True], self.runs)  # the full validation never ran
        self.assertEqual((main, []), (self.sha("origin/main"), self.labels))
        self.assertEqual("", git(self.main, "tag", "-l", "archive/main-*").stdout)

    def test_the_rehearsal_script_passes_when_main_updates_to_itself(self):
        clone = temp_dir(self) / "clone"
        git(clone.parent, "clone", "-q", str(REPO_ROOT), str(clone))
        git(clone, "update-ref", "refs/remotes/origin/main", "HEAD")
        ran = subprocess.run(["bash", str(REPO_ROOT / "scripts/qa/rehearse-upgrade.sh"), str(clone), "HEAD"], capture_output=True, text=True, timeout=600)
        self.assertEqual(0, ran.returncode, ran.stdout + ran.stderr)
        self.assertIn("Upgrade rehearsal passed", ran.stdout)
        self.assertIn("the adopted repo is named by update, left unchanged", ran.stdout)  # the adopted repo was checked (#1729)


class SandboxHome(unittest.TestCase):
    def setUp(self):
        self.home = temp_dir(self, resolve=True)
        self.enterContext(mock.patch.dict(os.environ, {"HOME": str(self.home)}))
        os.environ.pop("OLIVERCODE_FLEET_REGISTRY", None)


class TestOldUpdateFinishes(SandboxHome):
    def test_the_last_command_mains_update_runs_exits_0_with_no_unknown_command_error(self):
        ran = subprocess.run([sys.executable, str(REPO_ROOT / "scripts" / "olivercode"), "conform"], capture_output=True, text=True)
        self.assertEqual(0, ran.returncode, ran.stdout + ran.stderr)
        self.assertNotIn("is not a valid command", ran.stdout)


class TestRemovedShim(SandboxHome):
    def shim(self, script):
        path = self.home / ".local" / "bin" / "validate-queue"
        path.parent.mkdir(parents=True)
        path.write_text(f'#!/bin/sh\nexec python3 {script} "$@"\n')
        return path

    def test_the_leftover_shim_goes_and_each_removed_command_is_named_once_with_its_replacement(self):
        shim = self.shim(self.home / "gone" / "validate_queue.py")
        out = quiet(cmd_install._remove_old_shim)[1]
        self.assertFalse(shim.exists())
        for name in ("conform", "fleet-sync", "gated", "init-fleet", "queue", "run"):
            self.assertEqual(1, out.count(f"olivercode {name}: {cmd_install.REMOVED_COMMANDS[name]}"), out)
        self.assertEqual("", quiet(cmd_install._remove_old_shim)[1])

    def test_the_file_the_shim_replaced_comes_back(self):
        shim = self.shim(self.home / "gone" / "validate_queue.py")
        shim.with_name("validate-queue.pre-olivercode").write_text("mine\n")
        quiet(cmd_install._remove_old_shim)
        self.assertEqual("mine\n", shim.read_text())

    def test_a_dead_shim_set_aside_earlier_is_removed_and_never_restored(self):
        shim = self.shim(self.home / "gone" / "validate_queue.py")
        dead = shim.with_name("validate-queue.pre-olivercode")
        dead.write_text(shim.read_text().replace("/gone/", "/moved/"))
        out = quiet(cmd_install._remove_old_shim)[1]
        self.assertEqual([], list(shim.parent.iterdir()))
        self.assertNotIn("is back", out)
        self.assertEqual(1, out.count("olivercode queue: "), out)
        self.assertEqual("", quiet(cmd_install._remove_old_shim)[1])

    def test_the_users_file_comes_back_from_behind_a_newer_dead_shim(self):
        shim = self.shim(self.home / "gone" / "validate_queue.py")
        shim.with_name("validate-queue.pre-olivercode").write_text("mine\n")
        shim.with_name("validate-queue.pre-olivercode.2").write_text(shim.read_text().replace("/gone/", "/moved/"))
        quiet(cmd_install._remove_old_shim)
        self.assertEqual("mine\n", shim.read_text())
        self.assertEqual([shim], list(shim.parent.iterdir()))

    def test_a_shim_that_still_runs_and_a_file_of_the_users_stay(self):
        script = self.home / "validate_queue.py"
        script.write_text("")
        shim = self.shim(script)
        self.assertEqual("", quiet(cmd_install._remove_old_shim)[1])
        self.assertTrue(shim.exists())
        shim.write_text("#!/bin/sh\necho mine\n")
        self.assertEqual("", quiet(cmd_install._remove_old_shim)[1])
        self.assertTrue(shim.exists())


class TestFleetRegistryRepos(SandboxHome):
    def test_a_registry_repo_is_synced_when_private_and_named_as_no_longer_synced_otherwise(self):
        root = self.home / "repos"
        for name in ("listed", "kept"):
            git(self.home, "init", "-q", str(root / name))
        registry = self.home / ".olivercode" / "fleet" / "repo-profiles.json"
        registry.parent.mkdir(parents=True)
        registry.write_text(json.dumps({"profiles": {"listed": {}, "kept": {}, "never-cloned": {}}}))
        git(registry.parent, "init", "-q")
        git(registry.parent, "remote", "add", "origin", "https://github.com/owner/fleet.git")
        with mock.patch.object(cmd_fleet, "_private_repos", return_value={"kept": root / "kept"}):
            out = quiet(cmd_fleet._name_unsynced, root / "OliverCode")[1]
        self.assertIn("[NOT SYNCED] listed:", out)
        self.assertNotIn("kept:", out)
        self.assertNotIn("never-cloned", out)
        self.assertIn("gh repo archive owner/fleet", out)

    def test_an_unreadable_registry_is_named_and_never_stops_the_sync(self):
        registry = self.home / ".olivercode" / "fleet" / "repo-profiles.json"
        registry.parent.mkdir(parents=True)
        registry.write_text("not json")
        out = quiet(cmd_fleet._name_unsynced, self.home / "OliverCode")[1]
        self.assertIn(f"[NOT SYNCED] {registry} could not be read", out)
        self.assertNotIn("gh repo archive", out)  # no git repo in the fleet folder, so no archive line


for _name in [n for n in dir(test_land.TestPromote) if n.startswith("test_")]:
    setattr(TestPromoteUpgrade, _name, None)  # the inherited promote tests run once, in test_land
if __name__ == "__main__":
    unittest.main()
