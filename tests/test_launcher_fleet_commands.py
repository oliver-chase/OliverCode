"""Direct tests for the launcher's discover and repos commands.

Every test runs against a scratch checkout and a scratch HOME. Nothing reaches the network, and
git reads no machine config (tests/_support.py).
"""

import json
import os
import unittest
from unittest import mock

from _fleet_case import ScratchHome
from _support import fake_gh_path, git, load_script, scratch_repo, quiet

launcher = load_script("scripts/olivercode", "olivercode_launcher")
from lib import cmd_repo, repo_state  # noqa: E402


class TestCommandDiscover(ScratchHome):
    def setUp(self):
        super().setUp()
        self.fleet = self.tmp / "fleet"
        self.fleet.mkdir()

    def discover(self, *roots):
        return quiet(launcher.command_discover, self.oc, list(roots))

    def test_reports_each_repo_with_its_rules_file_and_hooks_state(self):
        governed = scratch_repo(self.fleet / "governed")
        (governed / "CLAUDE.md").write_text("rules\n")
        git(governed, "config", "core.hooksPath", ".githooks")
        bare = scratch_repo(self.fleet / "bare")
        (bare / "AGENTS.md").write_text("rules\n")
        code, out = self.discover(self.fleet)
        self.assertEqual(code, 0)
        self.assertRegex(out, r"governed\s+rules=CLAUDE\.md\s+hooksPath=\.githooks")
        self.assertRegex(out, r"bare\s+rules=AGENTS\.md\s+hooksPath=unset\s+<- ungoverned")

    def test_skips_a_linked_worktree(self):
        scratch_repo(self.fleet / "real")
        wt = self.fleet / "real-wt"  # outside _worktrees, which discovery prunes before it reaches a .git file
        wt.mkdir()
        (wt / ".git").write_text("gitdir: ../real/.git/worktrees/real-wt\n")
        _, out = self.discover(self.fleet)
        self.assertNotIn("real-wt", out)

    def test_skips_the_framework_checkout(self):
        scratch_repo(self.oc)
        scratch_repo(self.fleet / "real")
        _, out = self.discover(self.oc.parent)
        self.assertRegex(out, r"(?m)^\s+real\s+rules=")
        self.assertNotRegex(out, r"(?m)^\s+oc\s+rules=")

    def test_never_changes_a_repo(self):
        repo = scratch_repo(self.fleet / "widgets")
        before = git(repo, "status", "--porcelain").stdout
        self.discover(self.fleet)
        self.assertEqual(git(repo, "status", "--porcelain").stdout, before)
        self.assertFalse((repo / ".githooks").exists())


FAKE_GH = """#!/bin/sh
case " $FAKE_GH_OFFLINE " in *" $3 "*) echo "error connecting to api.github.com" >&2; exit 1;; esac
case " $FAKE_GH_ARCHIVED " in *" $3 "*) echo '{"isArchived": true}';; *) echo '{"isArchived": false}';; esac
"""


class TestCommandRepos(ScratchHome):
    """`olivercode repos`: choose once which repos under repoRoot this machine governs (#3315)."""

    def setUp(self):
        super().setUp()
        self.fleet = self.tmp / "fleet"
        self.fleet.mkdir()
        self.config = self.tmp / "olivercode.local.json"
        env = mock.patch.dict(os.environ, {
            "PATH": fake_gh_path(self, FAKE_GH), "OLIVERCODE_ARCHIVED": "on",
            "OLIVERCODE_HOME": str(self.tmp / "ochome"), "OLIVERCODE_LOCAL_CONFIG": str(self.config),
            "FAKE_GH_ARCHIVED": "", "FAKE_GH_OFFLINE": ""})
        env.start()
        self.addCleanup(env.stop)
        repo_state._said.clear()

    def write_config(self, data):
        self.config.write_text(json.dumps(data))

    def read_config(self):
        return json.loads(self.config.read_text())

    def checkout(self, name, owner="acme"):
        repo = scratch_repo(self.fleet / name)
        git(repo, "remote", "add", "origin", f"https://github.com/{owner}/{name}.git")
        return repo

    def repos(self):
        return quiet(launcher.command_repos, self.oc)

    def test_the_first_run_excludes_an_archived_repo_without_asking_and_saves_every_other_answer(self):
        """Scenario: First adoption asks once."""
        self.checkout("old-app")
        self.checkout("live-app")
        self.write_config({"repoRoot": str(self.fleet), "dailyCapDollars": 50})
        asked = mock.Mock(side_effect=lambda name, default: True)
        with mock.patch.dict(os.environ, {"FAKE_GH_ARCHIVED": "acme/old-app"}), \
                mock.patch.object(cmd_repo, "_ask_include", asked), \
                mock.patch.object(cmd_repo, "_ask_repair", return_value=True) as repair:
            code, out = self.repos()
        self.assertEqual(0, code)
        self.assertIn("skip old-app: archived on GitHub", out)
        self.assertEqual([("live-app", True)], [c.args for c in asked.call_args_list],
                          "the archived repo is excluded with no question; only the other repo is asked")
        repair.assert_called_once()
        saved = self.read_config()
        self.assertEqual(["old-app"], saved["excludedRepos"])
        self.assertEqual(["live-app"], saved["includedRepos"])
        self.assertIs(True, saved["repairIncluded"])
        self.assertEqual(50, saved["dailyCapDollars"], "every other key is kept")

    def test_a_rerun_shows_the_saved_answer_as_the_default_and_asks_once_about_a_new_repo(self):
        """Scenario: Rerun with one command."""
        self.checkout("live-app")
        self.checkout("new-app")
        self.write_config({"repoRoot": str(self.fleet), "includedRepos": [], "excludedRepos": ["live-app"], "repairIncluded": False})
        asked = mock.Mock(side_effect=lambda name, default: name == "new-app")
        with mock.patch.object(cmd_repo, "_ask_include", asked), mock.patch.object(cmd_repo, "_ask_repair", return_value=False):
            code, out = self.repos()
        self.assertEqual(0, code)
        self.assertEqual({("live-app", False), ("new-app", True)}, {c.args for c in asked.call_args_list},
                          "the saved exclude is shown as the default, and the new repo defaults to included")
        saved = self.read_config()
        self.assertEqual(["live-app"], saved["excludedRepos"], "the owner's saved answer for live-app stands unchanged")
        self.assertEqual(["new-app"], saved["includedRepos"], "the new repo's answer is saved")

    def test_a_repo_github_cannot_answer_for_is_left_unlisted_and_asked_about_on_the_next_run(self):
        """Scenario: Update never asks (the GitHub-unreachable case), here for the command that does ask."""
        self.checkout("flaky-app")
        self.write_config({"repoRoot": str(self.fleet)})
        asked = mock.Mock(return_value=True)
        with mock.patch.dict(os.environ, {"FAKE_GH_OFFLINE": "acme/flaky-app"}), \
                mock.patch.object(cmd_repo, "_ask_include", asked), mock.patch.object(cmd_repo, "_ask_repair", return_value=False):
            code, out = self.repos()
        self.assertEqual(0, code)
        asked.assert_not_called()
        self.assertIn("flaky-app", out)
        saved = self.read_config()
        self.assertEqual([], saved["includedRepos"])
        self.assertEqual([], saved["excludedRepos"], "an unreadable answer is never guessed at")

        with mock.patch.object(cmd_repo, "_ask_include", asked), mock.patch.object(cmd_repo, "_ask_repair", return_value=False):
            self.repos()
        asked.assert_called_once_with("flaky-app", True)
        self.assertEqual(["flaky-app"], self.read_config()["includedRepos"], "GitHub answers now, so the next run asks and saves it")


if __name__ == "__main__":
    unittest.main()
