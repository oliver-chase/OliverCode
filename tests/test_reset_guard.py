"""Tests for scripts/hooks/reset_guard.py: a hard reset is refused in a main checkout or a dirty tree and allowed in a clean worktree."""

import sys
import unittest

from _support import REPO_ROOT, git, scratch_repo, temp_dir

sys.path.insert(0, str(REPO_ROOT / "scripts" / "hooks"))
import reset_guard  # noqa: E402


class TestResetGuard(unittest.TestCase):
    def setUp(self):
        base = temp_dir(self)
        self.main = scratch_repo(base / "main")
        (self.main / "f").write_text("a\n", encoding="utf-8")
        git(self.main, "add", "-A")
        git(self.main, "commit", "-q", "-m", "first")
        self.wt = base / "wt"
        git(self.main, "worktree", "add", "-q", "-b", "story/1", str(self.wt))

    def test_main_checkout_is_refused_even_when_clean(self):
        self.assertIn("main checkout", reset_guard.reason("git reset --hard origin/main", self.main))

    def test_clean_worktree_is_allowed(self):
        self.assertEqual("", reset_guard.reason("git reset --hard origin/main", self.wt))

    def test_dirty_worktree_is_refused_and_names_the_safe_route(self):
        self.assertEqual("", reset_guard.reason("git checkout -- .", self.wt))
        self.assertEqual("", reset_guard.reason("git clean -fd", self.wt))
        (self.wt / "f").write_text("b\n", encoding="utf-8")
        why = reset_guard.reason("git reset --hard", self.wt)
        self.assertIn("uncommitted changes", why)
        self.assertIn("olivercode wip", why)
        self.assertNotIn("checkout", why)
        for command in ("git checkout -- .", "git restore .", "git restore -W -S ."):
            self.assertIn("uncommitted changes", reset_guard.reason(command, self.wt), command)
        for command in ("git checkout -- f", "git restore --staged .", "git restore f", "git clean -fd"):
            self.assertEqual("", reset_guard.reason(command, self.wt), command)
        (self.wt / "new.txt").write_text("x\n", encoding="utf-8")
        self.assertIn("olivercode wip", reset_guard.reason("git clean -fd", self.wt))
        self.assertEqual("", reset_guard.reason("git clean -nd", self.wt))

    def test_git_dash_c_and_chained_commands_are_read(self):
        (self.wt / "f").write_text("b\n", encoding="utf-8")
        self.assertIn("uncommitted", reset_guard.reason(f"git -C {self.wt} reset --hard", self.main.parent))
        self.assertIn("uncommitted", reset_guard.reason("echo x && git reset --hard HEAD", self.wt))
        links = " ".join(f"-c alias.a{k}=a{k + 1}" for k in range(250))
        deep = f"git {links} -c alias.a250='reset --hard' a0"
        self.assertIn("too deep", reset_guard.reason(deep, self.wt))

    def test_keywords_and_shortened_flags_are_read(self):
        # A verb split by quoting (git "re""set" --hard) still reaches the guard.
        commands = ("git reset --har", "if true; then git reset --hard; fi", "! git reset --hard",
                    "for f in a; do git reset --hard; done", 'git "re""set" --hard')
        for command in commands:
            self.assertIn("main checkout", reset_guard.reason(command, self.main), command)

    def test_other_resets_and_other_commands_are_allowed(self):
        (self.wt / "f").write_text("b\n", encoding="utf-8")
        for command in ("git reset --soft HEAD~1", "git reset HEAD f", "echo git reset --hard", "git status"):
            self.assertEqual("", reset_guard.reason(command, self.wt), command)
        self.assertEqual("", reset_guard.reason("git reset --soft HEAD~1", self.main))

    def test_a_folder_outside_git_is_allowed(self):
        self.assertEqual("", reset_guard.reason("git reset --hard", temp_dir(self)))
