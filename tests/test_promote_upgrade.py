"""Promote rehearses the update a main user runs before it moves main, and tags main's old head first (#1389). That update
finishes cleanly and names what it no longer syncs (#1595)."""

import json
import os
import subprocess
import sys
import time
import unittest
from unittest import mock

from _support import REPO_ROOT, git, quiet, temp_dir
import test_land
from lib import cmd_fleet

setUpModule = test_land.setUpModule  # unittest runs setUpModule only for the module that defines the class, so this file borrows test_land's template


class TestPromoteUpgrade(test_land.PromoteBase):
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
        self.assertEqual([stg], self.runs)
        self.assertEqual(old, self.sha("refs/tags/archive/main-" + time.strftime("%Y-%m-%d")))
        self.assertEqual(self.sha(f"{stg}^{{tree}}"), self.sha("origin/main^{tree}"))

    def test_a_failing_rehearsal_pushes_nothing_and_prints_the_step_and_its_output(self):
        main = self.sha("origin/main")
        self.rehearsal_result = (False, "Upgrade rehearsal failed at: olivercode update\n'conform' is not a valid command.")
        code, out = self.promote()
        git(self.main, "fetch", "-q", "origin", "--tags")
        self.assertEqual(1, code)
        self.assertIn("failed at: olivercode update", out)
        self.assertIn("'conform' is not a valid command", out)
        self.assertEqual([], self.runs)  # no validation ran
        self.assertEqual((main, []), (self.sha("origin/main"), self.labels))
        self.assertEqual("", git(self.main, "tag", "-l", "archive/main-*").stdout)

    def test_the_rehearsal_script_passes_when_main_updates_to_itself(self):
        clone = temp_dir(self) / "clone"
        # main and the ref are this checkout's tree as one commit, so no history is copied
        git(REPO_ROOT, "init", "-q", "--bare", str(clone))
        objects = git(REPO_ROOT, "rev-parse", "--path-format=absolute", "--git-path", "objects")
        (clone / "objects" / "info" / "alternates").write_text(objects.stdout)
        tree = git(REPO_ROOT, "rev-parse", "HEAD^{tree}").stdout.strip()
        made = git(clone, "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                   "commit-tree", "-m", "main", tree).stdout.strip()
        git(clone, "update-ref", "HEAD", made)
        git(clone, "update-ref", "refs/remotes/origin/main", made)
        git(clone, "remote", "add", "origin", str(REPO_ROOT))
        # The rehearsal's git starts `maintenance run --auto --detach` in its sandbox repos, which writes a commit-graph after the git call returns; the script's exit trap removes the sandbox while that write runs (#2368)
        # health would measure this computer's processes and its whole temp folder: it gets an
        # empty folder and a `top` that fails
        fakes = temp_dir(self)
        (fakes / "top").write_text("#!/bin/sh\nexit 1\n")
        (fakes / "top").chmod(0o755)
        no_background = dict(
            os.environ, GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0="maintenance.auto",
            GIT_CONFIG_VALUE_0="false", TMPDIR=str(temp_dir(self)),
            PATH=f"{fakes}{os.pathsep}{os.environ['PATH']}")
        ran = subprocess.run(["bash", str(REPO_ROOT / "scripts/qa/rehearse-upgrade.sh"), str(clone), "HEAD"], capture_output=True, text=True, timeout=600, env=no_background)
        self.assertEqual(0, ran.returncode, ran.stdout + ran.stderr)
        self.assertIn("Upgrade rehearsal passed", ran.stdout)
        self.assertIn("the adopted repo is named by update, left unchanged", ran.stdout)  # the adopted repo was checked (#1729)


class SandboxHome(unittest.TestCase):
    def setUp(self):
        self.home = temp_dir(self, resolve=True)
        self.enterContext(mock.patch.dict(os.environ, {"HOME": str(self.home), "OLIVERCODE_HOME": str(self.home / ".olivercode")}))


class TestOldUpdateFinishes(SandboxHome):
    def test_the_last_command_mains_update_runs_exits_0_with_no_unknown_command_error(self):
        ran = subprocess.run([sys.executable, str(REPO_ROOT / "scripts" / "olivercode"), "conform"], capture_output=True, text=True)
        self.assertEqual(0, ran.returncode, ran.stdout + ran.stderr)
        self.assertNotIn("is not a valid command", ran.stdout)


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


if __name__ == "__main__":
    unittest.main()
