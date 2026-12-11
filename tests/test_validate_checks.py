"""`validate.sh --check-repo`: the bloat and code quality checks, and `repo_checks.py legacy` (#1949), on a scratch repo."""

import subprocess
import sys
import unittest

from _support import REPO_ROOT, git, git_env, load_script, scratch_repo, temp_dir

VALIDATE = REPO_ROOT / "scripts" / "validate.sh"
REPO_CHECKS = load_script("scripts/lib/repo_checks.py").__file__
from lib import quality_checks, validated  # noqa: E402 -- load_script put scripts/ on the path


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


class PickedTests(ScratchCheck):
    """`olivercode validated touching`: the tests a local validation runs."""

    def picked(self, rel, text):
        self.add("scripts/shapes.py", "def area():\n    return 1\n")
        self.add("tests/test_shapes.py", "import shapes\n")
        self.add("tests/test_other.py", "pass\n")
        git(self.repo, "commit", "-qm", "base")
        git(self.repo, "update-ref", "refs/remotes/origin/main", "HEAD")
        self.add(rel, text)
        return validated.touching(self.repo)

    def test_a_low_risk_change_runs_the_tests_that_name_it(self):
        change = "def area():\n    return 2\n"
        self.assertEqual(["tests/test_shapes.py"], self.picked("scripts/shapes.py", change))

    def test_a_change_that_deletes_files_runs_every_test(self):
        self.assertIsNone(self.picked("scripts/shapes.py", "shutil.rmtree(path)\n"))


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
            ("scripts/lib/orphan.py", "X = 1\n", "scripts/lib/orphan.py"),  # a lib module a test names only as a bare word (#2388)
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

    def test_a_typescript_file_over_400_lines_fails_unless_it_is_a_test_file(self):
        self.add("edge.ts", "x\n" * 400)
        self.add("big.ts", "x\n" * 401)
        self.add("big.test.ts", "x\n" * 900)
        done = self.run_check()
        self.assertEqual(1, done.returncode)
        self.assertIn("big.ts has 401 lines (limit 400)", done.stdout)
        self.assertNotIn("edge.ts", done.stdout)
        self.assertNotIn("big.test.ts", done.stdout)
        self.add("docs/LIMITS.json", '{"fileLines": 399}')
        self.assertIn("edge.ts has 400 lines (limit 399)", self.run_check().stdout)

    def test_a_lib_module_a_test_imports_passes_and_a_text_mention_does_not(self):
        rows = (("import covered\n", 0), ("from lib import covered\n", 0),
                ("SOURCE = 'covered.py'\n", 1))  # a text mention with no import is not coverage
        for mention, code in rows:
            with self.subTest(mention=mention):
                self.repo = scratch_repo(temp_dir(self, "olivercode-check-"))
                self.add("scripts/lib/covered.py", "X = 1\n")
                self.add("tests/test_covered.py", mention)
                self.assertEqual(code, self.run_check().returncode)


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
