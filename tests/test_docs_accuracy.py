"""The docs state what the code does: listed commands (#854)."""

import unittest

from _support import load_script, temp_dir

docs_check = load_script("core/templates/project/scripts/docs_check.py", "docs_check_module")


class TestDocsAccuracy(unittest.TestCase):
    def test_a_doc_that_names_a_command_the_launcher_lacks_fails_the_docs_check(self):
        root = temp_dir(self)
        (root / "scripts" / "lib").mkdir(parents=True)
        (root / "scripts" / "lib" / "cli.py").write_text('COMMANDS = [\n    ("olivercode land WORKTREE STORY", "Land a story"),\n]\n', encoding="utf-8")
        (root / "README.md").write_text("Run `olivercode land WORKTREE STORY`, then `olivercode frobnicate-widget` to do it.\n", encoding="utf-8")
        misses = docs_check.check_named_commands(root)
        self.assertEqual(1, len(misses))
        self.assertIn("frobnicate-widget", misses[0])


if __name__ == "__main__":
    unittest.main()
