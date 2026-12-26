"""A suite's docs/VOICE.md copy drifting from OliverCode's must fail health."""
import sys
import unittest

import _support  # noqa: E402  keeps this machine's olivercode.local.json out of the check
sys.path.insert(0, str(_support.REPO_ROOT / "scripts"))
from lib.health_checks import _check_voice_copies  # noqa: E402


class TestVoiceCopies(unittest.TestCase):
    def setUp(self):
        self.tmp = _support.temp_dir(self, "voice-copies-")
        self.oc = self.tmp / "OliverCode"
        (self.oc / "docs").mkdir(parents=True)
        (self.oc / "docs" / "VOICE.md").write_text("voice\n")
        self.suite = self.tmp / "suite"
        (self.suite / "skills" / "one").mkdir(parents=True)
        (self.suite / "docs").mkdir()
        self.skills = self.tmp / "home-skills"
        self.skills.mkdir()
        (self.skills / "one").symlink_to(self.suite / "skills" / "one")

    def check(self, skills=None):
        return _support.looked(_check_voice_copies, self.oc, skills or self.skills)[0]

    def test_a_copy_may_add_sections_and_a_drifted_copy_fails(self):
        (self.suite / "docs" / "VOICE.md").write_text("voice\n")
        self.assertEqual(self.check(), (1, 0, 0, 0))
        (self.suite / "docs" / "VOICE.md").write_text("voice\n\n## The dashboard\n")
        self.assertEqual(self.check(), (1, 0, 0, 0))
        (self.suite / "docs" / "VOICE.md").write_text("old voice\n")
        self.assertEqual(self.check(), (0, 1, 0, 0))

    def test_a_copy_of_an_earlier_release_warns(self):
        _support.scratch_repo(self.oc)
        (self.oc / "docs" / "VOICE.md").write_text("voice v1\n")
        _support.commit_paths(self.oc, "Ship voice v1")
        (self.oc / "docs" / "VOICE.md").write_text("voice v2\n")
        _support.commit_paths(self.oc, "Ship voice v2")
        (self.suite / "docs" / "VOICE.md").write_text("voice v1\n\n## The dashboard\n")
        result, out = _support.looked(_check_voice_copies, self.oc, self.skills)
        self.assertEqual(result, (0, 0, 0, 1))
        self.assertIn("[WARN]", out)
        self.assertIn("older release", out)

    def test_only_a_linked_suite_with_a_copy_is_checked(self):
        with self.subTest("suite without a copy"):
            self.assertEqual(self.check(), (0, 0, 0, 0))
        with self.subTest("OliverCode's own skills"):
            (self.oc / "skills" / "own").mkdir(parents=True)
            (self.skills / "own").symlink_to(self.oc / "skills" / "own")
            self.assertEqual(self.check(), (0, 0, 0, 0))
        with self.subTest("broken link into a drifted suite"):
            stale = self.tmp / "stale-suite"
            (stale / "docs").mkdir(parents=True)
            (stale / "docs" / "VOICE.md").write_text("old voice\n")
            (stale / "skills").mkdir()
            (self.skills / "gone").symlink_to(stale / "skills" / "gone")
            self.assertEqual(self.check(), (0, 0, 0, 0))
        with self.subTest("real folder in the skills directory"):
            # ~/.claude/skills holds real, untracked folders beside the symlinks; only a link
            # names an installed suite.
            home = self.tmp / "claude"
            (home / "skills" / "local-skill").mkdir(parents=True)
            (home / "docs").mkdir()
            (home / "docs" / "VOICE.md").write_text("old voice\n")
            self.assertEqual(self.check(home / "skills"), (0, 0, 0, 0))

    def test_a_missing_canonical_voice_fails(self):
        (self.oc / "docs" / "VOICE.md").unlink()
        (self.suite / "docs" / "VOICE.md").write_text("voice\n")
        self.assertEqual(self.check(), (0, 1, 0, 0))
        (self.suite / "docs" / "VOICE.md").unlink()
        self.assertEqual(self.check(), (0, 1, 0, 0))
