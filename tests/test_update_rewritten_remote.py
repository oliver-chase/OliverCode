"""`olivercode update` saves the old main and realigns when origin rewrote its history (#1032), and moves a
steady copy on the stable tag to the tag it names (#1611)."""

import contextlib
import io
import re
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from _support import load_script

launcher = load_script("scripts/olivercode", "olivercode_rewritten")
from lib import update_state  # noqa: E402


def git(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), "-c", "user.name=t", "-c", "user.email=t@t", *args],
                          capture_output=True, text=True, check=True).stdout.strip()


class RewrittenRemote(unittest.TestCase):
    def setUp(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: subprocess.run(["rm", "-rf", str(tmp)]))
        self.origin, self.clone = tmp / "origin", tmp / "clone"
        subprocess.run(["git", "init", "-q", "-b", "main", str(self.origin)], check=True)
        git(self.origin, "commit", "-q", "--allow-empty", "-m", "base")
        (self.origin / "f").write_text("old")
        git(self.origin, "add", "f")
        git(self.origin, "commit", "-q", "-m", "shared work")
        subprocess.run(["git", "clone", "-q", str(self.origin), str(self.clone)], check=True)
        (self.origin / "f").write_text("rewritten")
        git(self.origin, "commit", "-q", "-a", "--amend", "-m", "shared work")
        git(self.clone, "fetch", "-q")

    def test_a_replaced_commit_upstream_is_a_rewritten_remote(self):
        self.assertTrue(update_state.rewritten(self.clone))

    def test_a_local_commit_beside_a_new_release_is_not_rewritten(self):
        git(self.clone, "reset", "-q", "--hard", "@{u}")
        git(self.clone, "commit", "-q", "--allow-empty", "-m", "my own work")
        git(self.origin, "commit", "-q", "--allow-empty", "-m", "release")
        git(self.clone, "fetch", "-q")
        self.assertFalse(update_state.rewritten(self.clone))

    def test_realign_saves_the_old_main_and_matches_the_upstream(self):
        old = git(self.clone, "rev-parse", "HEAD")
        backup, upstream = update_state.realign(self.clone)
        self.assertEqual((upstream, git(self.clone, "rev-parse", backup)), ("origin/main", old))
        self.assertEqual(git(self.clone, "rev-parse", "HEAD"), git(self.clone, "rev-parse", "@{u}"))

    def test_a_checkout_only_behind_is_not_rewritten(self):
        git(self.clone, "reset", "-q", "--hard", "@{u}")
        self.assertFalse(update_state.rewritten(self.clone))


class StableCheckout(unittest.TestCase):
    """A steady copy checked out at the stable tag, which names no branch (#1611). The setup guide's commands make it."""

    def setUp(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: subprocess.run(["rm", "-rf", str(tmp)]))
        self.origin, self.clone = tmp / "origin", tmp / "clone"
        subprocess.run(["git", "init", "-q", "-b", "main", str(self.origin)], check=True)
        (self.origin / "VERSION").write_text("1.0.0\n")
        git(self.origin, "add", "VERSION")
        git(self.origin, "commit", "-q", "-m", "release one")
        git(self.origin, "tag", "stable")
        (self.origin / "VERSION").write_text("2.0.0\n")
        git(self.origin, "commit", "-q", "-a", "-m", "release two")
        subprocess.run(["git", "clone", "-q", str(self.origin), str(self.clone)], check=True)
        git(self.clone, "checkout", "-q", "--detach", "refs/tags/stable")

    def move_stable_tag_to_main(self):
        git(self.origin, "tag", "-f", "stable", "main")

    def run_update(self):
        """command_update with install and sync-hooks stubbed; the git calls run for real. Returns (exit code, output, commands run)."""
        ran, out = [], io.StringIO()
        real_run = subprocess.run

        def fake_run(argv, **kwargs):
            if argv[0] == "git":
                return real_run(argv, **kwargs)
            ran.append(argv[-1])
            return mock.Mock(returncode=0)
        with mock.patch("lib.update_state.rewritten", return_value=False), \
                mock.patch.object(launcher.subprocess, "run", side_effect=fake_run), \
                contextlib.redirect_stdout(out):
            code = launcher.command_update(oc_root=self.clone)
        return code, out.getvalue(), ran

    def test_the_defect_is_gone_a_stable_checkout_is_not_refused(self):
        self.assertIsNone(update_state.problem(self.clone))

    def test_the_tag_moved_checks_out_the_new_commit_runs_install_and_names_both_versions(self):
        self.move_stable_tag_to_main()
        code, out, ran = self.run_update()
        self.assertEqual(git(self.clone, "rev-parse", "HEAD"), git(self.origin, "rev-parse", "main"))
        self.assertEqual((code, ran), (0, ["install", "sync-hooks"]))
        self.assertIn("v1.0.0", out)
        self.assertIn("v2.0.0", out)

    def test_an_unmoved_tag_says_the_checkout_is_already_current(self):
        code, out, ran = self.run_update()
        self.assertEqual((code, ran), (0, ["install", "sync-hooks"]))
        self.assertIn("already on stable v1.0.0", out)

    def test_a_local_change_refuses_before_anything_changes_and_its_fix_works(self):
        self.move_stable_tag_to_main()
        head = git(self.clone, "rev-parse", "HEAD")
        (self.clone / "VERSION").write_text("local edit\n")
        code, out, ran = self.run_update()
        self.assertEqual((code, ran, git(self.clone, "rev-parse", "HEAD")), (1, [], head))
        fix = re.search(r"Fix: (.*)", out).group(1)
        subprocess.run(fix, shell=True, check=True, capture_output=True)
        self.assertEqual(git(self.clone, "status", "--porcelain", "--untracked-files=no"), "")

    def test_a_branch_checkout_still_pulls(self):
        git(self.clone, "checkout", "-q", "main")
        self.assertFalse(update_state.detached(self.clone))
        self.assertIsNone(update_state.problem(self.clone))


if __name__ == "__main__":
    unittest.main()
