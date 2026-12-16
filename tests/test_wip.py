"""Work in progress snapshots: `olivercode wip save|list|restore` and the Stop hook that calls save.

Each case builds a real scratch git repo and a temporary OLIVERCODE_HOME, so nothing touches the machine's repos or home.
"""

import io
import json
import os
import subprocess
import sys
import time
import unittest
from unittest import mock

from _support import REPO_ROOT, git, git_env, load_script, quiet, scratch_repo, run_hook, temp_dir

sys.path.insert(0, str(REPO_ROOT / "scripts"))
from lib import wip  # noqa: E402

HOOK = REPO_ROOT / "scripts" / "hooks" / "wip_save.py"


def state(repo):
    """Everything save must leave alone: file bytes, index, branch and HEAD."""
    files = {str(p.relative_to(repo)): p.read_bytes() for p in sorted(repo.rglob("*")) if p.is_file() and ".git" not in p.parts}
    return (files, git(repo, "status", "--porcelain=v2", "--branch").stdout, git(repo, "ls-files", "-s").stdout,
            git(repo, "rev-parse", "HEAD").stdout, git(repo, "branch", "--list").stdout, (repo / ".git" / "index").read_bytes())


class WipCase(unittest.TestCase):
    def setUp(self):
        self.home = temp_dir(self, resolve=True)
        self.enterContext(mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(self.home / "oc")}))
        self.repo = scratch_repo(temp_dir(self, resolve=True) / "repo", branch="main")
        (self.repo / "a.txt").write_text("one\n")
        (self.repo / ".gitignore").write_text("ignored.log\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "init")

    def dirty(self):
        (self.repo / "a.txt").write_text("two\n")
        (self.repo / "new.txt").write_text("fresh\n")
        (self.repo / "ignored.log").write_text("noise\n")

    def refs(self):
        return git(self.repo, "for-each-ref", "refs/wip", "--format=%(refname)").stdout.split()


class TestSave(WipCase):
    def test_a_dirty_repo_is_snapshotted_and_left_byte_identical(self):
        self.dirty()
        (self.repo / "staged.txt").write_text("staged\n")
        git(self.repo, "add", "staged.txt")
        before = state(self.repo)
        made, _ = quiet(wip.save, self.repo, "sess1")
        self.assertEqual(len(made), 1)
        self.assertEqual(state(self.repo), before)
        self.assertRegex(self.refs()[0], r"^refs/wip/sess1/\d{8}T\d{6}")
        subject = git(self.repo, "log", "-1", "--format=%s", self.refs()[0]).stdout.strip()
        self.assertEqual(subject, "wip .")
        self.assertNotIn(str(self.repo), subject)
        files = git(self.repo, "ls-tree", "-r", "--name-only", self.refs()[0]).stdout.split()
        self.assertIn("new.txt", files)
        self.assertNotIn("ignored.log", files)

    def test_a_clean_repo_or_a_held_index_lock_makes_no_ref(self):
        for name, dirty, lock in (("a clean repo", False, False), ("a held index lock", True, True)):
            with self.subTest(name):
                if dirty:
                    self.dirty()
                if lock:
                    (self.repo / ".git" / "index.lock").write_text("")
                made, _ = quiet(wip.save, self.repo, "sess1")
                self.assertEqual(made, [])
                self.assertEqual(self.refs(), [])

    def test_an_unchanged_dirty_repo_does_not_add_a_second_ref_within_the_last_50(self):
        self.dirty()
        for fillers, made in ((0, 0), (49, 0), (50, 1)):
            with self.subTest(fillers=fillers):
                for ref in self.refs():
                    git(self.repo, "update-ref", "-d", ref)
                quiet(wip.save, self.repo, "sess1", now=1_700_000_000)
                other = subprocess.run(["git", "-C", str(self.repo), "commit-tree", "HEAD^{tree}", "-m", "wip other"],
                                       capture_output=True, text=True, check=True,
                                       env=git_env(GIT_COMMITTER_DATE="1700000050 +0000")).stdout.strip()
                for n in range(fillers):
                    git(self.repo, "update-ref", f"refs/wip/sess1/f{n:02}", other)
                self.assertEqual(len(quiet(wip.save, self.repo, "sess1", now=1_700_000_100)[0]), made)

    def test_the_label_is_cut_to_sixty_characters(self):
        for size in (60, 61):
            with self.subTest(size=size):
                self.assertEqual(wip.label_for("x" * size), "x" * 60)

    def test_a_worktree_of_the_repo_is_snapshotted_too(self):
        tree = self.repo.parent / "tree"
        git(self.repo, "worktree", "add", "-q", "-b", "side", str(tree))
        (tree / "wt.txt").write_text("in the worktree\n")
        self.dirty()
        made, _ = quiet(wip.save, tree, "sess1")
        self.assertEqual(len(made), 2)
        subjects = {git(self.repo, "log", "-1", "--format=%s", ref).stdout.strip(): ref for ref in self.refs()}
        self.assertEqual(set(subjects), {"wip .", "wip ../tree"})
        self.assertIn("wt.txt", git(self.repo, "ls-tree", "-r", "--name-only", subjects["wip ../tree"]).stdout)

    def test_refs_older_than_seven_days_are_pruned_on_save(self):
        self.dirty()
        now = time.time()
        quiet(wip.save, self.repo, "old", now=now - 7 * 86400 - 60)
        quiet(wip.save, self.repo, "young", now=now - 7 * 86400 + 60)
        self.assertEqual(len(self.refs()), 2)
        (self.repo / "b.txt").write_text("again\n")
        quiet(wip.save, self.repo, "new", now=now)
        self.assertEqual(sorted(r.split("/")[2] for r in self.refs()), ["new", "young"])


class TestListAndRestore(WipCase):
    def setUp(self):
        super().setUp()
        self.dirty()
        quiet(wip.save, self.repo, "sess1")

    def test_list_shows_the_repo_relative_tree_time_and_file_count(self):
        code, out = quiet(wip.command_wip, ["list"], cwd=self.repo)
        self.assertEqual(code, 0)
        self.assertIn("refs/wip/sess1/", out)
        self.assertIn("  .  ", out)
        stamp = int(git(self.repo, "for-each-ref", self.refs()[0], "--format=%(committerdate:unix)").stdout)
        self.assertIn(f"  {time.strftime('%Y-%m-%d %H:%M', time.localtime(stamp))}  ", out)
        self.assertIn("2 files", out)

    def test_restore_brings_back_a_changed_and_an_untracked_file_into_a_new_folder(self):
        before = state(self.repo)
        target = self.home / "out"
        code, _ = quiet(wip.command_wip, ["restore", self.refs()[0], "--to", str(target)], cwd=self.repo)
        self.assertEqual(code, 0)
        self.assertEqual((target / "a.txt").read_text(), "two\n")
        self.assertEqual((target / "new.txt").read_text(), "fresh\n")
        self.assertEqual(state(self.repo), before)

    def test_restore_defaults_to_a_new_folder_under_the_wip_restore_home(self):
        code, out = quiet(wip.command_wip, ["restore", self.refs()[0]], cwd=self.repo)
        self.assertEqual(code, 0)
        self.assertIn("wip-restore", out)
        self.assertEqual(len(list((self.home / "oc" / "wip-restore").glob("*/new.txt"))), 1)

    def test_restore_refuses_a_folder_that_holds_files_or_sits_in_the_repo(self):
        empty = self.repo / "empty"
        empty.mkdir()
        for target in (self.repo, empty):
            with self.subTest(target=target.name):
                before = state(self.repo)
                code, _ = quiet(wip.command_wip, ["restore", self.refs()[0], "--to", str(target)], cwd=self.repo)
                self.assertEqual(code, 1)
                self.assertEqual(state(self.repo), before)
        self.assertEqual(list(empty.iterdir()), [])


class TestHook(WipCase):
    def run_hook(self, sid="s1"):
        return run_hook(HOOK, {"session_id": sid, "cwd": str(self.repo)}, env=git_env(OLIVERCODE_HOME=str(self.home / "oc"), HOME=str(self.home)))

    def test_the_hook_saves_once_and_then_waits_ten_minutes(self):
        self.dirty()
        first = self.run_hook()
        self.assertEqual((first.returncode, first.stderr), (0, ""))
        self.assertEqual(len(self.refs()), 1)
        (self.repo / "a.txt").write_text("three\n")
        marks_file = self.home / "oc" / "wip-last.json"
        for minutes, refs in ((9, 1), (11, 2)):
            marks = json.loads(marks_file.read_text())
            marks["s1"] = time.time() - minutes * 60
            marks_file.write_text(json.dumps(marks))
            self.run_hook()
            self.assertEqual(len(self.refs()), refs)

    def test_session_marks_older_than_seven_days_are_dropped(self):
        marks_file = self.home / "oc" / "wip-last.json"
        marks_file.parent.mkdir(parents=True)
        now = time.time()
        marks_file.write_text(json.dumps({"old": now - 7 * 86400 - 60, "young": now - 7 * 86400 + 60}))
        self.run_hook()
        self.assertEqual(sorted(json.loads(marks_file.read_text())), ["s1", "v", "young"])

    def test_the_two_second_budget_decides_which_trees_start(self):
        hook = load_script("scripts/hooks/wip_save.py", "wip_save_hook")
        self.dirty()
        tree = self.repo.parent / "tree"
        git(self.repo, "worktree", "add", "-q", "-b", "side", str(tree))
        (tree / "wt.txt").write_text("in the worktree\n")
        for session, elapsed, made in (("b1", 1.0, 2), ("b2", 2.0, 1)):
            with self.subTest(elapsed=elapsed):
                clock = mock.Mock(wraps=time)
                clock.monotonic.side_effect = [0, 0, elapsed]
                payload = io.StringIO(json.dumps({"session_id": session, "cwd": str(self.repo)}))
                with mock.patch.object(wip, "time", clock), mock.patch("sys.stdin", payload), \
                        mock.patch("sys.stderr", new_callable=io.StringIO) as err:
                    self.assertEqual(hook.main(), 0)
                self.assertEqual(len([r for r in self.refs() if r.split("/")[2] == session]), made)
                self.assertEqual(err.getvalue().count("out of time, skipped"), 2 - made)

    def test_a_save_cut_short_starts_with_the_tree_snapshotted_longest_ago(self):
        self.dirty()
        tree = self.repo.parent / "tree"
        git(self.repo, "worktree", "add", "-q", "-b", "side", str(tree))
        (tree / "wt.txt").write_text("in the worktree\n")
        for n, expect in enumerate(("wip .", "wip " + os.path.relpath(tree, self.repo))):
            clock = mock.Mock(wraps=time)
            clock.monotonic.side_effect = [0, 0, 5.0]  # time for one tree only
            with mock.patch.object(wip, "time", clock):
                (made,) = quiet(wip.save, self.repo, "cut", now=1_700_000_000 + n * 100, budget=2.0)[0]
            self.assertEqual(expect, git(self.repo, "log", "-1", "--format=%s", made).stdout.strip())

    def test_the_throttle_is_per_session(self):
        self.dirty()
        self.run_hook("s1")
        (self.repo / "a.txt").write_text("three\n")
        self.run_hook("s2")
        self.assertEqual(len(self.refs()), 2)

    def test_the_hook_fails_open_with_one_stderr_line(self):
        bad = subprocess.run([sys.executable, str(HOOK)], input="not json", capture_output=True, text=True,
                             env=git_env(OLIVERCODE_HOME=str(self.home / "oc"), HOME=str(self.home)))
        self.assertEqual((bad.returncode, bad.stderr), (0, ""))
        (self.home / "oc").write_text("a file where the home folder should be\n")
        raised = self.run_hook()
        self.assertEqual(raised.returncode, 0)
        self.assertRegex(raised.stderr, r"^wip_save failed open: \w+: .*\n$")


if __name__ == "__main__":
    unittest.main()
