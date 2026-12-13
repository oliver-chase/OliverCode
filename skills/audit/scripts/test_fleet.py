"""Tests for _fleet.py: the fleet root, the scan-root argument, the shared skill walk, the tracked-file listing,
the test-file naming rules, the validation command and the description word count."""

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _fleet  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "scripts"))
from lib import agent_loop  # noqa: E402


class ScanRoot(unittest.TestCase):
    def test_no_path_argument_returns_the_default(self):
        self.assertEqual(_fleet.scan_root(["--weight"]), _fleet.FLEET_ROOT)
        self.assertEqual(_fleet.scan_root([], Path("fallback")), Path("fallback"))


class FindSkills(unittest.TestCase):
    def make(self, tmp, rels):
        root = Path(tmp)
        for rel in rels:
            (root / rel).mkdir(parents=True)
            (root / rel / "SKILL.md").write_text("x\n", encoding="utf-8")
        return root

    def test_finds_root_level_and_family_level_skills(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = self.make(tmp, ["solo", "fam/a", "fam/b"])
            found = [p.relative_to(root).as_posix() for p in _fleet.find_skills(root)]
        self.assertEqual(found, ["fam/a", "fam/b", "solo"])

    def test_skips_docs_hidden_dirs_and_anything_deeper(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = self.make(tmp, ["fam/a", "docs/c", ".hidden/e", "fam/a/inner", "fam/deep/er/f", "fam/.h/g"])
            found = [p.relative_to(root).as_posix() for p in _fleet.find_skills(root)]
        self.assertEqual(found, ["fam/a"])

    def test_a_single_skill_folder_is_its_own_scan_root(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = self.make(tmp, ["fam/a"])
            self.assertEqual(_fleet.find_skills(root / "fam" / "a"), [root / "fam" / "a"])

    def test_a_missing_root_has_no_skills(self):
        self.assertEqual(_fleet.find_skills(Path("/nonexistent-fleet-root")), [])


class Tracked(unittest.TestCase):
    def test_a_folder_that_is_not_a_git_repo_lists_its_visible_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "skills" / "a").mkdir(parents=True)
            (Path(tmp) / "skills" / "a" / "SKILL.md").write_text("x\n")
            (Path(tmp) / ".hidden").write_text("x\n")
            self.assertEqual(["skills/a/SKILL.md"], _fleet.tracked(tmp))

    def test_a_tracked_file_with_a_space_and_non_ascii_letters_is_listed_whole(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "né a.md").write_text("x\n")
            subprocess.run(["git", "-C", tmp, "init", "-q"], check=True)
            subprocess.run(["git", "-C", tmp, "add", "."], check=True)
            self.assertEqual(["né a.md"], _fleet.tracked(tmp))

    def test_test_files_are_found_by_every_naming_rule(self):
        for rel in ("tests/a.py", "x/test_a.py", "a_test.py", "a.test.js", "a.spec.ts"):
            self.assertTrue(_fleet.is_test(rel), rel)
        self.assertFalse(_fleet.is_test("scripts/latest.py"))

    def test_validation_is_the_claude_md_script_then_validate_or_check_then_none(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)

            def same():  # _fleet's copy and the loop's own
                self.assertEqual(" ".join(agent_loop.validation_command(root) or []) or None, _fleet.validation_command(root))

            same()
            self.assertIsNone(_fleet.validation_command(root))
            (root / "package.json").write_text('{"scripts": {"check": "x", "verify": "y"}}')
            self.assertEqual("npm run check", _fleet.validation_command(root))
            same()
            (root / "CLAUDE.md").write_text("Run `npm run verify` before a commit.\n")
            self.assertEqual("npm run verify", _fleet.validation_command(root))
            same()
            (root / "scripts").mkdir()
            (root / "scripts" / "validate.sh").write_text("true\n")
            same()


class FleetRoot(unittest.TestCase):
    def test_the_environment_variable_points_the_fleet_elsewhere(self):
        with mock.patch.dict(os.environ, {_fleet.ROOT_ENV: "/tmp/elsewhere"}):
            self.assertEqual(_fleet.fleet_root(), Path("/tmp/elsewhere"))


class DescriptionWords(unittest.TestCase):
    def test_quoted_folded_and_missing_descriptions_count_their_words(self):
        quoted = "---\nname: x\ndescription: \"One two three.\"\n---\n"
        folded = "---\nname: x\ndescription: >\n  One two three.\n---\n"
        self.assertEqual(_fleet.description_words(folded), 3)
        self.assertEqual(_fleet.description_words(quoted), 3)
        self.assertEqual(_fleet.description_words("---\nname: x\n---\n"), 0)
