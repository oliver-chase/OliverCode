"""Promote rehearses the update a main user runs before it moves main, and tags main's old head first (#1389)."""

import os
import subprocess
import time
import unittest

from _support import REPO_ROOT, git, temp_dir
import test_land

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

    def test_a_failing_rehearsal_pushes_nothing_and_prints_every_failed_at_line(self):
        main = self.sha("origin/main")
        self.rehearsal_result = (False, "Upgrade rehearsal failed at: olivercode update\n'conform' is not a valid command.\n"
                                  "Upgrade rehearsal failed at: settings.json hooks and launchd jobs\nruns a missing file")
        code, out = self.promote()
        git(self.main, "fetch", "-q", "origin", "--tags")
        self.assertEqual(1, code)
        self.assertIn("failed at: olivercode update", out)
        self.assertIn("'conform' is not a valid command", out)
        self.assertIn("failed at: settings.json hooks and launchd jobs", out)
        self.assertIn("runs a missing file", out)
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


if __name__ == "__main__":
    unittest.main()
