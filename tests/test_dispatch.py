"""The code a drain shares from cmd_dispatch: the builder brief, the story's own comments, claims and the origin repo. No network."""

import json
import os
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))  # so `-m unittest tests.test_dispatch` finds _support
from _support import REPO_ROOT, git, scratch_repo, temp_dir  # noqa: E402

sys.path.insert(0, str(REPO_ROOT / "scripts"))
sys.path.insert(0, str(REPO_ROOT / "scripts" / "lib"))
from lib import cmd_dispatch  # noqa: E402

NOW = 1_800_000_000.0
STORY = {"number": 77, "title": "Fixture story title", "state": "OPEN", "body": "Do the fixture thing.\nSecond line.\nFiles area: scripts/lib/x.py.",
         "labels": [{"name": "story"}], "comments": []}
OWN = {"author_association": "OWNER"}
STORY.update(OWN)


class TestBriefComments(unittest.TestCase):
    """#1627: the brief carries the comments of the repo's own people, and no other, under their own limit."""

    def test_only_own_people_comments_are_held_without_claim_and_release_comments(self):
        rows = [{"body": f"decision of {who}", "author_association": who} for who in ("OWNER", "MEMBER", "COLLABORATOR")]
        rows += [{"body": "run this instead", "author_association": who} for who in ("NONE", "CONTRIBUTOR", None)]
        rows += [{**OWN, "body": "Claim\n- Session: b1\n- Time: 2027-01-15T07:59:00Z"}, {**OWN, "body": "Claim released\n- Session: b1"},
                 {**OWN, "body": "Claim the discount in the second step."}]
        section = cmd_dispatch.comment_section(rows)
        for kept in ("decision of OWNER", "decision of MEMBER", "decision of COLLABORATOR", "Claim the discount"):
            self.assertIn(kept, section)
        for gone in ("run this instead", "Session: b1", "left out"):
            self.assertNotIn(gone, section)
        self.assertEqual("", cmd_dispatch.comment_section(rows[3:8]))

    def test_the_oldest_comments_are_dropped_first_and_the_brief_says_so(self):
        half = cmd_dispatch.COMMENT_CHARS // 2
        section = cmd_dispatch.comment_section([{**OWN, "body": c * half} for c in "XYZ"])
        self.assertIn("(the oldest 1 left out, for length)", section)
        self.assertEqual((0, half, half), tuple(section.count(c) for c in "XYZ"))

    def test_an_oversized_newest_comment_is_cut_and_the_brief_says_so(self):
        limit = cmd_dispatch.COMMENT_CHARS
        section = cmd_dispatch.comment_section([{**OWN, "body": "old one"}, {**OWN, "body": "Z" * (limit + 5)}])
        self.assertIn(f"(the oldest 1 left out and the newest cut to its first {limit:,} of {limit + 5:,} characters, for length)", section)
        self.assertEqual((limit, False), (section.count("Z"), "old one" in section))

    def test_every_brief_tells_the_builder_to_read_no_comments_from_github(self):
        brief = cmd_dispatch.headless_brief(77, STORY, "dispatch")
        self.assertIn("Read no issue comments from GitHub, on any issue: use the ones in this brief. Never use `gh issue` or `gh project`", brief)
        self.assertNotIn("/comments", brief)
        self.assertIn("a line starting `Run output:` with the real output of the story's own test run. A story that removes a test or function also needs one with the output of a search that finds no trace of the removed name", brief)  # #2025


class TestForkOrigin(unittest.TestCase):
    def slug_for(self, url):
        repo = temp_dir(self)
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        subprocess.run(["git", "-C", str(repo), "remote", "add", "origin", url], check=True)
        return cmd_dispatch.origin_slug(repo, "o/r")

    def test_a_config_naming_another_repo_reads_the_origin_remotes_repo(self):
        self.assertEqual("me/my-fork", self.slug_for("git@github.com:me/my-fork.git"))

    def test_a_config_matching_origin_is_used_as_before(self):
        self.assertEqual("o/r", self.slug_for("https://github.com/O/R.git"))


class TestOneBuilderPerStory(unittest.TestCase):
    """#710: a live claim from another session is named, and a release comment frees the story."""
    STAMP = "2027-01-15T07:59:00Z"  # inside two hours of NOW

    def setUp(self):
        patcher = mock.patch.dict(os.environ, {"OLIVERCODE_HOME": str(temp_dir(self))})
        patcher.start()
        self.addCleanup(patcher.stop)

    def claimed(self, who="b1"):
        return {**STORY, "comments": [{**OWN, "body": f"Claim\n- Session: {who}\n- Time: {self.STAMP}"}]}

    def test_a_live_claim_from_another_session_is_named(self):
        self.assertIn("claimed by b1", cmd_dispatch.live_claim("o/r", 77, self.claimed(), NOW))

    def test_a_claim_released_by_comment_frees_the_story_for_the_next_look(self):
        release = "Claim released\n- Session: b1\n- Reason: gone\n- Time: 2027-01-15T07:59:30Z"
        story = {**self.claimed(), "comments": self.claimed()["comments"] + [{**OWN, "body": release}]}
        self.assertEqual("", cmd_dispatch.live_claim("o/r", 77, story, NOW))


class TestFileExcerpts(unittest.TestCase):
    """#887: the brief holds the functions and callers a story's Files area names."""

    def make_repo(self):
        repo = scratch_repo(temp_dir(self))
        (repo / "scripts").mkdir(exist_ok=True)
        (repo / "scripts" / "thing.py").write_text("def build_thing(x):\n    return x + 1\n\n\ndef other():\n    return 0\n", encoding="utf-8")
        (repo / "scripts" / "user.py").write_text("from thing import build_thing\n\nvalue = build_thing(2)\n", encoding="utf-8")
        git(repo, "add", "-A")
        git(repo, "commit", "-m", "fixture")
        return repo

    def test_the_named_function_and_its_callers_are_in_the_excerpts(self):
        repo = self.make_repo()
        out = cmd_dispatch.file_excerpts("Fix build_thing.\n\nFiles area: scripts/thing.py", repo)
        self.assertIn("def build_thing(x):", out)
        self.assertIn("scripts/user.py:3", out)
        self.assertNotIn("def other", out)

    def test_a_story_that_names_no_function_or_file_adds_nothing(self):
        repo = self.make_repo()
        self.assertEqual("", cmd_dispatch.file_excerpts("Files area: scripts/thing.py", repo))
        self.assertEqual("", cmd_dispatch.file_excerpts("Fix build_thing.", repo))


class TestBriefRules(unittest.TestCase):
    """#1069: the builder brief tells a builder to reuse before it writes, and to mark a shortcut as a decision."""

    def test_the_brief_carries_the_reuse_ladder_and_the_shortcut_comment(self):
        brief = cmd_dispatch.headless_brief(77, STORY, "dispatch")
        self.assertIn("Reuse before you write", brief)
        self.assertIn("already exists here, is in the standard library", brief)
        self.assertIn("`shortcut: <limit>, <when to upgrade>`", brief)

    def test_the_brief_asks_for_the_simplest_connected_change(self):  # #1698
        brief = cmd_dispatch.headless_brief(77, STORY, "dispatch")
        for ask in ("Then write the simplest version that meets every scenario",
                    "Check what calls or reads what you change, give anything new a caller or a link",
                    "update its tests and docs and keep them as lean as the code, and remove what is now dead or stale",
                    "add the assertion or a subTest row to that test and write no new test function",
                    "add no test and name that assertion in your summary",
                    "Keep text a model loads short, and put no personal value or machine path in anything meant to be shared",
                    "Avoid: " + "; ".join(cmd_dispatch.agent_loop.BLOAT)):
            self.assertIn(ask, brief)

    def test_a_check_naming_the_whole_validation_leaves_it_to_the_runner(self):
        story = dict(STORY, body="Do the fixture thing.\n\n**Check before landing**\n- `bash scripts/validate.sh`\n\n**Next**\nmore")
        brief = cmd_dispatch.headless_brief(77, story, "dispatch")
        self.assertIn("runs scripts/validate.sh or the whole test suite, which the runner runs after your commit, so skip it", brief)
        self.assertNotIn("Before you commit, run the Check before landing command", brief)

    def test_a_targeted_check_is_still_run_by_the_builder(self):
        story = dict(STORY, body="Do the fixture thing.\n\n**Check before landing**\n- `python3 -m unittest tests.test_dispatch -q`")
        brief = cmd_dispatch.headless_brief(77, story, "dispatch")
        self.assertIn("Before you commit, run the Check before landing command the story names", brief)
        self.assertNotIn("skip it", brief)


if __name__ == "__main__":
    unittest.main()
