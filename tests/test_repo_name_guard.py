"""OliverCode's text never names another repo. The checkouts and config are written into a scratch root, so no real name is needed."""

import io
import json
import os
import subprocess
import sys
import unittest
from unittest import mock

from _support import REPO_ROOT, scratch_repo, temp_dir
from test_fleet_name_check import make_worktree, worktree_env

sys.path.insert(0, str(REPO_ROOT / "scripts"))
from lib import repo_name_guard as guard  # noqa: E402
import log_action  # noqa: E402 -- the guard put the backlog scripts on the path

NAMES = ["zz-example-repo"]


class GuardTests(unittest.TestCase):
    def test_a_line_naming_a_registry_repo_is_refused_without_printing_the_name(self):
        reason = guard.refusal("Fix the sync\nSee ZZ-Example-Repo for details\n", NAMES)
        self.assertIn("line 2", reason)
        self.assertIn("another repo", reason)
        self.assertNotIn("zz-example", reason)
        self.assertEqual(guard.scrub("See ZZ-Example-Repo, not zz-example-repository", NAMES), "See another repo, not zz-example-repository")  # #2554

    def test_clean_text_longer_words_and_a_machine_with_no_other_repo_pass(self):
        self.assertEqual(guard.refusal("zz-example-repository is another word", NAMES), "")
        self.assertEqual(guard.refusal("nothing here", NAMES), "")
        self.assertEqual(guard.refusal("zz-example-repo", []), "")

    def test_the_names_come_from_the_checkouts_under_repoRoot_and_privateRepos(self):
        root = temp_dir(self)
        (root / "widget-app" / ".git").mkdir(parents=True)
        config = root / "local.json"
        config.write_text(json.dumps({"repoRoot": str(root), "privateRepos": {"notes-vault": str(root / "notes-vault")}}), encoding="utf-8")
        with mock.patch.dict(os.environ, {"OLIVERCODE_LOCAL_CONFIG": str(config)}):
            self.assertEqual(guard.hits("a widget-app b\nnotes-vault\nOliverCode", root=root), [(1, "widget-app"), (2, "notes-vault")])

    def test_only_olivercode_is_protected(self):
        self.assertTrue(guard.is_olivercode("o/OliverCode"))
        self.assertFalse(guard.is_olivercode("o/zz-example-repo"))

    def test_scan_lists_issues_and_comments_that_name_a_repo_and_skips_pull_requests(self):
        def fetch(path, params):
            if path.endswith("/comments"):
                return [{"issue_url": "https://x/repos/o/r/issues/9", "body": "see zz-example-repo"},
                        {"issue_url": "https://x/repos/o/r/issues/8", "body": "fine"}]
            return [{"number": 3, "title": "t", "body": "uses zz-example-repo"},
                    {"number": 4, "title": "t", "body": "fine"},
                    {"number": 5, "title": "zz-example-repo", "body": "", "pull_request": {}}]
        self.assertEqual(guard.scan_issues("o/r", NAMES, fetch), ([3, 9], ""))
        out, err = io.StringIO(), io.StringIO()
        self.assertEqual(guard.main(["--scan-issues", "--repo", "o/r"], out=out, err=err, fetch=fetch, names=NAMES), 1)
        self.assertEqual(out.getvalue().split(), ["3", "9"])

    def test_a_repo_may_not_name_another_and_the_scrub_rewrites_open_ones_only_on_yes(self):
        with mock.patch.object(guard, "fleet_names", return_value=NAMES):
            self.assertEqual(guard.others("o/ZZ-Example-Repo"), ["olivercode"])
            self.assertEqual(guard.others("o/widget"), ["zz-example-repo", "olivercode"])
            body = temp_dir(self) / "body.md"
            body.write_text("Fix zz-example-repo's own path\n", encoding="utf-8")
            check = lambda repo: guard.main(["--text-file", str(body), "--repo", repo],
                                            io.StringIO(), io.StringIO())
            self.assertEqual(check("o/zz-example-repo"), 0)
            self.assertEqual(check("o/widget"), 1)
        comment = {"id": 7, "issue_url": "https://x/repos/o/r/issues/3", "body": "a\nOliverCode"}
        issue = {"number": 3, "title": "t", "body": "uses OliverCode"}
        fetch = lambda path, params: [comment] if path.endswith("/comments") else [issue]
        out, err = io.StringIO(), io.StringIO()
        scrub = ["--scrub-issues", "--repo", "o/r"]
        refused = mock.patch.object(log_action, "write_refusal", return_value="no push access")
        with refused, mock.patch.object(guard, "_gh_write") as write:
            self.assertEqual(guard.main([*scrub, "--yes"], out, err, fetch, ["olivercode"]), 2)
            self.assertEqual(write.call_args_list, [])
        held = mock.patch.object(guard.gh_budget, "refusal", return_value="held")
        with held, mock.patch.object(log_action.subprocess, "run") as run:
            self.assertIsNone(guard._gh_pages("repos/o/r/issues", []))
            with self.assertRaisesRegex(RuntimeError, "held"):
                guard._gh_write("PATCH", "repos/o/r/issues/3", body="x")
            run.assert_not_called()
        out = io.StringIO()
        allowed = mock.patch.object(log_action, "write_refusal", return_value="")
        with allowed, mock.patch.object(guard, "_gh_write") as write:
            self.assertEqual(guard.main(scrub, out, err, fetch, ["olivercode"]), 0)
            self.assertEqual(out.getvalue().split("\n")[:-1], ["#3 line 2"] * 2)
            self.assertEqual(write.call_args_list, [])
            guard.main([*scrub, "--yes"], out, err, fetch, ["olivercode"])
            self.assertEqual(write.call_args_list, [
                mock.call("PATCH", "repos/o/r/issues/3", title="t", body="uses another repo"),
                mock.call("PATCH", "repos/o/r/issues/comments/7", body="a\nanother repo"),
                mock.call("POST", "repos/o/r/issues/3/comments",
                          body="Scrubbed another repo's name from #3.")])
        with mock.patch.object(guard, "fleet_names", return_value=NAMES):
            self.assertEqual(guard.main(["--scrub-issues", "--repo", "o/w"], out, err, fetch), 0)
        self.assertEqual(guard.main(["--scrub-issues"], out, err, fetch, NAMES), 2)
        self.assertEqual(guard.main(scrub, out, err, lambda *a: None, NAMES), 2)

    def test_a_failed_read_exits_two(self):
        err = io.StringIO()
        self.assertEqual(guard.main(["--scan-issues", "--repo", "o/r"], out=io.StringIO(), err=err, fetch=lambda *a: None, names=NAMES), 2)
        with mock.patch.object(guard.repo_state, "origin", return_value=None): self.assertEqual(guard.main(["--scan-issues"], out=io.StringIO(), err=err, names=NAMES), 2)


class CommitMsgHookTests(unittest.TestCase):
    def test_the_hook_blocks_a_message_naming_a_registry_repo_in_an_olivercode_checkout(self):
        repo = scratch_repo(temp_dir(self) / "scratch-checkout")
        (repo / "scripts").mkdir()
        subprocess.run(["cp", "-R", str(REPO_ROOT / "scripts" / "lib"), str(repo / "scripts" / "lib")], check=True)
        root = repo.parent
        (root / "zz-example-repo" / ".git").mkdir(parents=True)
        config = root / "local.json"
        config.write_text(json.dumps({"repoRoot": str(root)}), encoding="utf-8")
        env = {**os.environ, "OLIVERCODE_LOCAL_CONFIG": str(config)}
        hook = REPO_ROOT / "core" / "templates" / "project" / "commit-msg"
        bad, good = repo / "bad.txt", repo / "good.txt"
        bad.write_text("Sync with zz-example-repo (#1)\n", encoding="utf-8")
        good.write_text("Sync with another repo (#1)\n", encoding="utf-8")
        run = lambda f: subprocess.run(["bash", str(hook), str(f)], cwd=repo, capture_output=True, text=True, env=env)
        refused = run(bad)
        self.assertEqual(refused.returncode, 1)
        self.assertIn("another repo", refused.stdout)
        self.assertNotIn("zz-example-repo", refused.stdout + refused.stderr)
        self.assertNotIn("names another repo", run(good).stdout)

    def test_the_hook_in_a_worktree_blocks_a_name_only_its_main_checkout_config_holds(self):
        _, tree = make_worktree(self)
        message = tree / "message.txt"
        message.write_text("Sync with notes-vault (#1)\n", encoding="utf-8")
        hook = REPO_ROOT / "core" / "templates" / "project" / "commit-msg"
        refused = subprocess.run(["bash", str(hook), str(message)], cwd=tree, capture_output=True, text=True, env=worktree_env())
        self.assertEqual(refused.returncode, 1)
        self.assertIn("names another repo", refused.stdout)
        self.assertNotIn("notes-vault", refused.stdout + refused.stderr)


if __name__ == "__main__":
    unittest.main()
