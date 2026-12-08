"""The context budget: the words the always-loaded files and installed skills may total, and the record that fails growth past it."""

import json
import os
import sys
import unittest
from unittest import mock

from _support import REPO_ROOT, temp_dir

sys.path.insert(0, str(REPO_ROOT / "scripts"))
from lib import context_budget  # noqa: E402


class TestContextBudget(unittest.TestCase):
    def setUp(self):
        self.claude = temp_dir(self)
        self.home = temp_dir(self)
        (self.claude / "CLAUDE.md").write_text("word " * 100)
        (self.claude / "VOICE.md").write_text("word " * 300)
        patcher = mock.patch.object(context_budget, "claude_dir", lambda: self.claude)
        patcher.start()
        self.addCleanup(patcher.stop)
        env = mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(self.home)})
        env.start()
        self.addCleanup(env.stop)

    def record(self):
        return json.loads((self.home / "context-words.json").read_text())["words"]

    def test_installed_skill_descriptions_count_toward_the_total(self):
        skill = self.claude / "skills" / "demo"
        skill.mkdir(parents=True)
        (skill / "SKILL.md").write_text('---\nname: demo\ndescription: "one two three four five"\n---\n\n' + "body " * 500)
        folded = self.claude / "skills" / "folded"
        folded.mkdir()
        (folded / "SKILL.md").write_text("---\nname: folded\ndescription: >\n  six seven\n  eight\n---\nbody\n")
        ok, text = context_budget.report()
        self.assertIn("408 words", text)
        self.assertTrue(ok)

    def test_growth_past_the_record_fails_and_names_the_largest_file_first(self):
        context_budget.report()
        (self.claude / "CLAUDE.md").write_text("word " * 150)
        ok, text = context_budget.report()
        self.assertFalse(ok)
        self.assertIn("50 past the recorded 400", text)
        self.assertLess(text.index("VOICE.md"), text.index("CLAUDE.md"))
        self.assertEqual(400, self.record())
        (self.claude / "CLAUDE.md").write_text("word " * 100)
        self.assertTrue(context_budget.report()[0])

    def test_a_trim_lowers_the_record_and_a_later_regrowth_fails(self):
        context_budget.report()
        (self.claude / "VOICE.md").write_text("word " * 200)
        self.assertTrue(context_budget.report()[0])
        self.assertEqual(300, self.record())
        (self.claude / "VOICE.md").write_text("word " * 250)
        self.assertFalse(context_budget.report()[0])

    def test_a_damaged_record_is_treated_as_a_first_run(self):
        (self.home / "context-words.json").write_text("not json")
        self.assertTrue(context_budget.report()[0])
        self.assertEqual(400, self.record())

    def test_an_installed_checkout_claude_md_is_not_counted_twice(self):
        # ~/.claude/CLAUDE.md links to the staging checkout; the installed checkout holds its own copy (#1495).
        (self.claude / "VOICE.md").unlink()
        staging, installed = temp_dir(self), temp_dir(self)
        (staging / "CLAUDE.md").write_text("word " * 100)
        (installed / "CLAUDE.md").write_text("word " * 50)
        (self.claude / "CLAUDE.md").unlink()
        (self.claude / "CLAUDE.md").symlink_to(staging / "CLAUDE.md")
        self.assertEqual(100, context_budget.measure()[0])
        self.assertTrue(context_budget.report()[0])
