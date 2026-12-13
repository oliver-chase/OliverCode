"""`validate.sh --check-repo`: the bloat and code quality checks, and `repo_checks.py legacy` (#1949), on a scratch repo."""

import subprocess
import sys
import unittest

from _support import REPO_ROOT, git, git_env, load_script, scratch_repo, temp_dir

VALIDATE = REPO_ROOT / "scripts" / "validate.sh"
REPO_CHECKS = load_script("scripts/lib/repo_checks.py").__file__
from lib import gitfiles, quality_checks  # noqa: E402 -- load_script put scripts/ on the path


class ScratchCheck(unittest.TestCase):
    """Runs `validate.sh --check-repo` on a scratch repo."""

    def setUp(self):
        self.repo = scratch_repo(temp_dir(self, "olivercode-check-"))

    def add(self, rel, text):
        path = self.repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        git(self.repo, "add", rel)

    def run_check(self):
        return subprocess.run(["bash", str(VALIDATE), "--check-repo", str(self.repo)],
                              capture_output=True, text=True, env=git_env())


class CheckRepo(ScratchCheck):

    def test_a_clean_repo_passes(self):
        self.add("README.md", "# Fine\n")
        self.add("tool.py", "print('ok')\n")
        # Untracked folders such as a virtualenv or a build output are not the repo's files.
        for rel in (".venv/lib/bad.py", "dist/big.ts"):
            (self.repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (self.repo / ".venv/lib/bad.py").write_text("def (:\n", encoding="utf-8")
        (self.repo / "dist/big.ts").write_text("x\n" * 500, encoding="utf-8")
        self.assertEqual(0, self.run_check().returncode)

    def test_a_folder_that_is_not_a_repo_is_skipped(self):
        plain = temp_dir(self, "olivercode-plain-")
        done = subprocess.run(["bash", str(VALIDATE), "--check-repo", str(plain)], capture_output=True, text=True, env=git_env())
        self.assertEqual(0, done.returncode)
        self.assertEqual(2, done.stdout.count("[SKIP]"))  # code quality skips too, not just bloat
        self.assertNotIn("code quality passed", done.stdout)

    def test_each_failing_file_fails_the_check_and_is_named(self):
        cases = (
            ("archive/old.md", "# Old\n", "archive/old.md"),  # a tracked archive directory
            ("notes.md", "Status: SUPERSEDED\n\nOld text.\n", "notes.md"),  # a file that marks itself historical
            ("broken.py", "def (:\n", "syntax error in"),  # a Python syntax error
            # a hardcoded main, found by lib.quality_checks.hardcoded_main
            (quality_checks.CHECKS_ON_THE_INSTALL[0],
             'gitfiles.run(r, "rev-parse", "origin/main")\n',
             "scripts/lib/maintain.py:1 reads git for main"),
        )
        for rel, text, named in cases:
            with self.subTest(rel=rel):
                self.repo = scratch_repo(temp_dir(self, "olivercode-check-"))
                self.add(rel, text)
                self.add("tests/test_other.py", "import unittest\norphan = 1\n")
                result = self.run_check()
                self.assertEqual(1, result.returncode)
                self.assertIn(named, result.stdout)

    def test_a_removal_call_outside_placement_fails_beyond_its_baseline_and_a_stale_baseline_fails_too(self):
        self.add("scripts/lib/placement.py", 'gitfiles.run(r, "worktree", "remove", p)\n')
        self.add("scripts/lib/other.py", 'gitfiles.run(r, "branch", "-D", b)\ngitfiles.run(r, "push", "origin", "--delete", b)\n')
        self.add("scripts/lib/gitfiles.py", "x = 1\n")  # its baseline lists one call it no longer has
        self.assertEqual(["scripts/lib/gitfiles.py has 0 removal call(s) and its baseline lists 1; lower REMOVAL_BASELINE",
                          "scripts/lib/other.py:1 removes without placement.remove_checkout or remove_branch",
                          "scripts/lib/other.py:2 removes without placement.remove_checkout or remove_branch"],
                         quality_checks.removals(str(self.repo), sorted(git(self.repo, "ls-files").stdout.split())))

    def test_a_home_path_with_no_saved_state_row_fails_and_a_stale_baseline_entry_fails_too(self):
        self.add("scripts/lib/saved_state.py", "x = 1\n")
        self.add("scripts/lib/a.py", 'ok = failure_log.home() / "marks" / "x"\nbad = failure_log.home() / "new-file.json"\nfine = Path.home() / "Documents"\n')
        self.add("scripts/lib/b.py", 'x = home() / "chat-tokens"\n')  # in the baseline; "unscheduled" is not used, so its entry is stale
        self.assertEqual(["scripts/lib/a.py:2 writes new-file.json under the home, which saved_state.FILES does not list",
                          "HOME_BASELINE lists unscheduled, which is now listed or unused; remove it"],
                         quality_checks.home_files(str(self.repo), sorted(git(self.repo, "ls-files").stdout.split())))

    def test_a_direct_gh_call_fails_unless_listed_and_a_stale_baseline_entry_fails_too(self):
        self.add("scripts/lib/gh_budget.py", 'subprocess.run(["gh", "api", "x"])\n')  # the door itself
        self.add("scripts/lib/new.py", 'done = subprocess.run(["gh", "api", "x"])\n')
        self.add("scripts/lib/queued.py", 'gh_budget.enqueue(["gh", "api", "x"])\n')
        self.add("skills/audit/scripts/done_check.py", 'run(["gh", "--version"])\n')  # in the baseline
        self.add("core/hooks/gates/new.sh", 'gh api "repos/$repo"\n')
        self.add("core/hooks/gates/through_door.sh", 'olivercode gh-limit run -- gh api "repos/$repo"\n')
        self.add("scripts/first_run_check.sh", 'newuser gh api user\n')  # exempt for good
        listed = {"skills/audit/scripts/done_check.py", "scripts/lib/gone.py"}
        with unittest.mock.patch.object(quality_checks, "DIRECT_GH_BASELINE", listed):
            found = quality_checks.direct_gh_calls(str(self.repo), sorted(git(self.repo, "ls-files").stdout.split()))
        self.assertEqual(["core/hooks/gates/new.sh", "scripts/lib/new.py"], [line.split(" ")[0] for line in found[:2]])
        self.assertEqual(3, len(found))  # gone.py no longer runs gh, so its entry is stale

    def test_a_temp_worktree_whose_add_failed_removes_nothing(self):
        held = temp_dir(self, "olivercode-held-")
        (held / "keep.txt").write_text("someone else's\n")
        with gitfiles.temp_worktree(self.repo, "no-such-rev", held) as made:
            self.assertFalse(made)
        self.assertEqual("someone else's\n", (held / "keep.txt").read_text())


class UnknownOption(unittest.TestCase):
    def test_an_unknown_flag_exits_2_with_usage_and_runs_no_validation(self):
        done = subprocess.run(["bash", str(VALIDATE), "--nonsense"], capture_output=True, text=True, env=git_env())
        self.assertEqual(2, done.returncode)
        self.assertIn("Unknown option: --nonsense", done.stderr)
        self.assertNotIn("=== validate", done.stdout)


class LegacyScan(ScratchCheck):
    """`repo_checks.py legacy DIR`: code that serves a replaced version, with the story that replaced it (#1949)."""

    def run_scan(self):
        return subprocess.run([sys.executable, str(REPO_CHECKS), "legacy", str(self.repo)], capture_output=True, text=True)

    def test_each_kind_of_replaced_version_is_listed_with_file_line_and_replacement(self):
        rows = [
            ("old format", "parse_old(line)  # legacy record shape\n"),
            ("removed command", "# the sync command was removed in #1944\n"),
            ("deprecated name", "def old_name():  # deprecated, use new_name\n"),
            ("fallback", "# fall back to the old key when the record has no newer one\n"),
            ("previous behavior", "if compat:  # kept for backward compatibility\n"),
        ]
        for i, (_, text) in enumerate(rows):
            self.add(f"code{i}.py", text)
        self.add("notes.md", "legacy text in docs is not code\n")
        self.add("tests/test_old.py", "# legacy record shape\n")
        result = self.run_scan()
        self.assertEqual(1, result.returncode)
        self.assertNotIn("tests/test_old.py", result.stdout)
        for i, (label, _) in enumerate(rows):
            with self.subTest(label=label):
                self.assertIn(f"code{i}.py:1 ({label}) replaced by", result.stdout)
        self.assertIn("replaced by #1944", result.stdout)
        self.assertIn("replaced by none cited", result.stdout)
        self.assertNotIn("notes.md", result.stdout)
        self.assertIn("=== legacy scan: 5 place(s) ===", result.stdout)

    def test_a_clean_repo_prints_a_count_of_0_and_exits_0(self):
        self.add("tool.py", "print('ok')\n")
        result = self.run_scan()
        self.assertEqual(0, result.returncode)
        self.assertIn("=== legacy scan: 0 place(s) ===", result.stdout)


class DocsRatio(ScratchCheck):
    def test_a_ratio_just_over_the_threshold_warns_before_rounding(self):
        self.add("README.md", "x\n" * 604)
        self.add("scripts/lib/big.py", "x = 1\n" * 396)
        (self.repo / "logo.png").write_bytes(b"\n" * 2000)  # a binary's newline bytes are not lines of the repo (#1885)
        git(self.repo, "add", "logo.png")
        self.assertIn("[WARN] docs are 0.60", self.run_check().stdout)
