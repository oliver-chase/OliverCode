"""The main checkout of a fleet repo holds only landed work: the guard refuses edits there and health names its drift (#664).

Installed checkout stays level with origin (#785): an ahead checkout names its commits with their authors and the one command that moves them to a branch.
"""

import subprocess
import unittest
from unittest import mock

from _maintain_case import Base
from _support import REPO_ROOT, git

import sys
sys.path.insert(0, str(REPO_ROOT / "scripts" / "hooks"))
from lib import main_checkout, maintain, repo_state  # noqa: E402


class TestMainCheckout(Base):
    def repo(self):
        self.origin, work = self.origin_and_work("a.txt", "a\n")
        git(work, "fetch", "-q", "origin")
        return work

    def test_a_shell_write_in_a_fleet_main_checkout_is_refused_and_quoted_text_is_not(self):
        work = self.repo()
        with mock.patch.object(main_checkout, "fleet_roots", return_value=[work.resolve()]):
            def why(command):
                return main_checkout.reason({"tool_name": "Bash", "tool_input": {"command": command}, "cwd": str(work)})
            for command in ("sed -i s/a/b/ a.txt", "echo hi > a.txt", "echo hi >> a.txt", "printf x | tee a.txt", "cp /etc/hosts a.txt",
                            "if true\nthen\n  printf x | tee a.txt\nfi", "{ echo hi; } > a.txt", "function f { touch b.txt; }",
                            "cat <<EOF | sh\necho hi > a.txt\nEOF", ". /dev/stdin <<EOF\necho hi > a.txt\nEOF", "cat <<EOF\n$(echo hi > a.txt)\nEOF",
                            "bash <<EOF\necho\ntee a.txt\nEOF",
                            "echo a\n> a.txt", "true;\n>> a.txt", "true\nX=1 > a.txt", "cat <<EOF | sh\n> a.txt\nEOF", "cat <<'EOF' | sh\necho hi > a.txt\nEOF",
                            "python3 - <<EOF\nif a>'2026-12-21': pass\nEOF", "python3 - <<'EOF' | sh\necho hi > a.txt\nEOF",
                            "echo ok # <<EOF\necho hi > a.txt\nEOF",
                            "cat > a.txt <<A\nit's\nA\ncat <<B\ndon't\nB",
                            f"cd /tmp; cd {work}; echo hi > a.txt", "cd sub 2>/dev/null; cd ..; touch b",
                            "bash -c 'echo hi > a.txt'", 'sh -c "touch b.txt"', "eval 'echo hi > a.txt'", "rm -rf ."):
                self.assertIn("git worktree add", why(command), command)
            for command in ("echo 'sed -i x a.txt' | cat", "ls # > a.txt", "cat a.txt > /dev/null", "echo hi > /dev/stderr",
                            'grep ">foo bar" a.txt', 'echo ">= 3 workers"', "cat <<EOF\ntouch is a command\nEOF",
                            "python3 - <<'EOF'\nif a>'2026-12-21': pass\nEOF",
                            "cd /tmp && echo hi > a.txt", "bash -c 'echo hi > /tmp/a.txt'"):
                self.assertEqual("", why(command), command)

    def test_an_edit_or_commit_in_a_fleet_main_checkout_is_refused_and_names_the_fix(self):
        work = self.repo()
        with mock.patch.object(main_checkout, "fleet_roots", return_value=[work.resolve()]), mock.patch.object(repo_state, "load_local", return_value={"repoRoot": str(self.root)}):
            edit = {"tool_name": "Edit", "tool_input": {"file_path": str(work / "a.txt")}, "cwd": str(work)}
            commit = {"tool_name": "Bash", "tool_input": {"command": "git commit -am x"}, "cwd": str(work)}
            for data in (edit, commit):
                why = main_checkout.reason(data)
                self.assertIn(f"git worktree add -b story/N {self.root}/_worktrees.noindex/work-N", why)
                self.assertIn("olivercode land", why)
            self.assertEqual("", main_checkout.reason({"tool_name": "Bash", "tool_input": {"command": "ls"}, "cwd": str(work)}))
        with mock.patch.object(main_checkout, "fleet_roots", return_value=[]):
            self.assertEqual("", main_checkout.reason(edit))

    def test_a_private_repo_and_a_notebook_edit_in_its_main_checkout_are_refused(self):
        work = self.repo()
        with mock.patch.object(main_checkout, "OC_ROOT", self.root), mock.patch.object(main_checkout, "private_repos", return_value={"work": work}):
            for data in ({"tool_name": "Edit", "tool_input": {"file_path": str(work / "a.txt")}},
                         {"tool_name": "NotebookEdit", "tool_input": {"notebook_path": str(work / "n.ipynb")}},
                         {"tool_name": "Bash", "tool_input": {"command": "git commit -am x"}}):
                self.assertIn("git worktree add", main_checkout.reason({**data, "cwd": str(work)}), data)

    def test_reason_loads_its_helpers_with_only_scripts_on_the_path(self):
        code = ("import sys; sys.path.insert(0, sys.argv[1]); from lib import main_checkout; "
                "data = {'tool_input': {'command': 'git commit -m x'}, 'cwd': sys.argv[2]}; "
                "main_checkout.reason(data)")
        argv = [sys.executable, "-c", code, str(REPO_ROOT / "scripts"), str(self.root)]
        done = subprocess.run(argv, capture_output=True, text=True)
        self.assertEqual(0, done.returncode, done.stderr)

    def test_a_git_ignored_state_file_is_not_refused(self):
        """#846: a file under .claude-optimization/memory/state is git ignored and holds no landed work, so it is not refused.

        #3182: any git-ignored file is exempt, not just ones under .claude-optimization."""
        work = self.repo()
        (work / ".gitignore").write_text(".claude-optimization/memory/\nolivercode.local.json\n")
        git(work, "add", "."); git(work, "commit", "-q", "-m", "ignore")
        with mock.patch.object(main_checkout, "fleet_roots", return_value=[work.resolve()]):
            def refused(name):
                return main_checkout.reason({"tool_name": "Write", "tool_input": {"file_path": str(work / name)}, "cwd": str(work)})
            self.assertEqual("", refused(".claude-optimization/memory/state/current_state.md"))
            self.assertEqual("", refused("olivercode.local.json"))  # ignored outside .claude-optimization: #3182
            self.assertIn("git worktree add", refused(".claude-optimization/tracked.md"))
            self.assertIn("git worktree add", refused("a.txt"))
            with mock.patch("lib.gitfiles.default_branch", return_value="staging"):
                self.assertIn("origin/staging", refused("a.txt"))

    def test_a_checkout_ahead_of_origin_is_named_with_the_fix(self):
        work = self.repo()
        (work / "a.txt").write_text("b\n")
        git(work, "commit", "-qam", "local")
        line = main_checkout.drift(work)[0]
        self.assertIn("1 commit(s) that origin/main lacks", line)
        self.assertIn(f"{git(work, 'log', '-1', '--format=%an').stdout.strip()}: local", line)  # the commit's author and subject
        self.assertIn("branch olivercode-local && git -C", line)
        self.assertIn("reset --keep origin/main", line)
        self.assertNotIn("olivercode land", line)

    def _origin_moves_on(self, work):
        other = self.root / "other"
        git(self.root, "clone", "-q", str(self.origin), str(other))
        git(other, "config", "user.email", "test@example.invalid")  # a clone has no identity; the CI runner has no global one
        git(other, "config", "user.name", "Test")
        (other / "b.txt").write_text("b\n")
        git(other, "add", "."); git(other, "commit", "-q", "-m", "fix"); git(other, "push", "-q", "origin", "main")
        git(work, "fetch", "-q", "origin")

    def test_a_diverged_checkout_names_that_it_trails_origin_and_the_fix(self):
        work = self.repo()
        (work / "a.txt").write_text("b\n")
        git(work, "commit", "-qam", "local")
        self._origin_moves_on(work)
        line = main_checkout.ahead_refusal(work)
        self.assertIn("trails it by 1", line)
        self.assertIn("reset --keep origin/main", line)

    def test_an_edited_checkout_behind_origin_is_named_and_a_clean_one_is_not(self):
        work = self.repo()
        self._origin_moves_on(work)
        self.assertEqual("", main_checkout.stale_refusal(work))  # clean: the hook fast-forwards it
        (work / "a.txt").write_text("edited\n")
        line = main_checkout.stale_refusal(work)
        self.assertIn("trails origin/main by 1", line)
        self.assertIn("olivercode update", line)
        self.assertEqual([line], main_checkout.drift(work))

    def test_a_checkout_on_its_engine_branch_is_judged_against_that_branch(self):
        work = self.repo()
        git(work, "push", "-q", "origin", "main:staging")
        git(work, "checkout", "-q", "-B", "staging", "origin/staging")
        self._origin_moves_on(work)  # main moves on, staging does not
        with mock.patch("lib.gitfiles.default_branch", return_value="staging"):
            self.assertEqual("", main_checkout.stale_refusal(work))
            self.assertEqual("", main_checkout.ahead_refusal(work))  # on staging and level with it
            self.assertEqual([], maintain.check_main_checkout(False, work))  # no drift naming main
            (work / "a.txt").write_text("b\n")
            git(work, "commit", "-qam", "local")
            self.assertIn("origin/staging lacks", main_checkout.ahead_refusal(work))
            git(work, "reset", "-q", "--hard", "origin/staging")
            git(work, "checkout", "-q", "-b", "side")
            line = main_checkout.stale_refusal(work)
        self.assertEqual("", line)  # side is level with staging, so nothing trails it

    def test_a_checkout_off_main_behind_origin_names_the_checkout_command(self):
        work = self.repo()
        self._origin_moves_on(work)
        git(work, "checkout", "-qb", "side")
        self.assertIn("checkout main", main_checkout.stale_refusal(work))

    def test_a_linked_story_worktree_behind_origin_is_never_named(self):
        work = self.repo()
        self._origin_moves_on(work)
        tree = work.parent / "linked-wt"
        git(work, "worktree", "add", "-q", "-b", "story/7", str(tree), "HEAD")
        (tree / "a.txt").write_text("edited\n")
        self.assertEqual("", main_checkout.stale_refusal(tree))

    def test_a_story_branch_ahead_of_origin_by_design_is_not_named(self):
        work = self.repo()
        git(work, "checkout", "-qb", "story/9")
        (work / "a.txt").write_text("b\n")
        git(work, "commit", "-qam", "story work")
        self.assertEqual([], main_checkout.drift(work))
        self.assertEqual("", main_checkout.ahead_refusal(work))

    def test_a_rebase_folder_is_paused_without_a_git_process_and_mid_rebase_with_one(self):
        work = self.repo()
        (work / ".git" / "rebase-merge").mkdir()
        with mock.patch.object(main_checkout.subprocess, "run", return_value=subprocess.CompletedProcess([], 1)):
            text = " ".join(main_checkout.drift(work))
            self.assertLess(text.index("rebase --continue"), text.index("rebase --abort"))
            self.assertIn("rebase --abort` discards", text)
        with mock.patch.object(main_checkout.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "", "")):
            self.assertIn("mid-rebase", " ".join(main_checkout.drift(work)))

    def test_conflict_markers_are_named_with_their_file(self):
        work = self.repo()
        (work / "a.txt").write_text("<" * 7 + " HEAD\nx\n" + "=" * 7 + "\ny\n" + ">" * 7 + " b\n")
        found = main_checkout.drift(work)
        self.assertIn("conflict markers in a.txt", found[0])


if __name__ == "__main__":
    unittest.main()
