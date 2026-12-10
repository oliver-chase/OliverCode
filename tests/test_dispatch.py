"""The code a drain shares from cmd_dispatch: the builder brief, the story's own comments, claims and the origin repo. No network."""

import sys
import unittest
from unittest import mock

from _support import REPO_ROOT, git, scratch_repo, temp_dir  # noqa: E402

sys.path.insert(0, str(REPO_ROOT / "scripts"))
sys.path.insert(0, str(REPO_ROOT / "scripts" / "lib"))
from lib import cmd_dispatch  # noqa: E402

NAMED = "tests/test_guide.py::test_the_guide_names_every_command"  # a test the story removes, named on its Removes tests line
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
        for kept in ("decision of OWNER", "decision of MEMBER", "decision of COLLABORATOR", "Claim the discount", "Background only", "The story body alone sets what to change"):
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


class TestForkOrigin(unittest.TestCase):
    def slug_for(self, url):
        repo = scratch_repo(temp_dir(self))
        git(repo, "remote", "add", "origin", url)
        return cmd_dispatch.origin_slug(repo, "o/r")

    def test_the_origin_slug_reads_the_origin_remotes_repo(self):
        for url, slug in (("git@github.com:me/my-fork.git", "me/my-fork"), ("https://github.com/O/R.git", "o/r")):
            with self.subTest(url=url):
                self.assertEqual(slug, self.slug_for(url))


class TestFileExcerpts(unittest.TestCase):
    """#887: the brief holds the functions and callers a story's Files area names."""

    def make_repo(self):
        repo = scratch_repo(temp_dir(self))
        (repo / "scripts").mkdir(exist_ok=True)
        (repo / "scripts" / "thing.py").write_text("def build_thing(x):\n    return x + 1\n\n\ndef other():\n    return 0\n", encoding="utf-8")
        (repo / "scripts" / "user.py").write_text("from thing import build_thing\n\nvalue = build_thing(2)\n", encoding="utf-8")
        long_one = "def long_one():\n" + "".join(f"    x{i} = {i}\n" for i in range(81))
        (repo / "scripts" / "long.py").write_text(long_one + f"y = '{'y' * 100}'\n" * 11, "utf-8")
        (repo / "scripts" / "wide.sh").write_text(f"echo {'x' * 100}  # see #12\n", "utf-8")
        git(repo, "add", "-A")
        git(repo, "commit", "-m", "fixture")
        return repo

    def test_the_named_function_and_its_callers_are_in_the_excerpts(self):
        repo = self.make_repo()
        (repo / "docs").mkdir()
        (repo / "docs" / "SYSTEM-MAP.md").write_text("| Folder | What it does |\n|---|---|\n| scripts | The helper scripts |\n", encoding="utf-8")
        sizes = '{"lineWidth": 100, "functionLines": 40}'
        (repo / "docs" / "LIMITS.json").write_text(sizes, encoding="utf-8")
        body = "Fix build_thing.\n\nFiles area: scripts/thing.py scripts/long.py scripts/wide.sh"
        out = cmd_dispatch.file_excerpts(body, repo)
        self.assertIn("def build_thing(x):", out)
        self.assertIn("scripts/user.py:3", out)
        self.assertNotIn("def other", out)
        self.assertIn("| scripts | The helper scripts |", out)  # the folder's map row beside the code (#2450)
        row = ("scripts/long.py: long_one is 82 lines "
               "(cap 80, twice functionLines in docs/LIMITS.json)")
        self.assertIn(row, out)
        self.assertLess(out.index(row), out.index("Code the story names"))
        self.assertIn("so put added lines in a new or another function", out)
        self.assertIn("lineWidth 100, functionLines 40", out)
        self.assertIn("repo_checks.py style .`", out)
        self.assertIn("scripts/wide.sh:1 line is 116 wide", out)
        self.assertIn("scripts/wide.sh:1 comment names a story (#12)", out)
        self.assertIn("scripts/long.py: 1 more rows not shown", out)
        spy = mock.patch.object(cmd_dispatch, "_callers", wraps=cmd_dispatch._callers)
        body = "Fix build_thing and other.\n\nFiles area: scripts/thing.py"
        with mock.patch.object(cmd_dispatch, "EXCERPT_CHARS", 1), spy as callers:
            cmd_dispatch.file_excerpts(body, repo)
        self.assertEqual(1, callers.call_count)  # a full budget stops the grep for the rest

    def test_a_story_that_names_no_function_or_file_adds_nothing(self):
        repo = self.make_repo()
        self.assertEqual("", cmd_dispatch.file_excerpts("Files area: scripts/thing.py", repo))
        self.assertEqual("", cmd_dispatch.file_excerpts("Fix build_thing.", repo))


class TestBriefRules(unittest.TestCase):
    """The builder brief asks for the Run output line, bans the gh issue and project commands, and sends no comment fetch."""

    def test_the_brief_carries_the_reuse_ladder_the_simplest_change_and_the_shortcut_comment(self):  # #1069, #1698
        brief = cmd_dispatch.headless_brief(77, STORY)
        for phrase in ("a line starting `Run output:` with the real output of the story's own test run",
                       "Never use `gh issue` or `gh project`", "Land lean, per $OC/docs/STYLE.md",
                       "Code comments hold no story numbers; added lines stay within lineWidth"):
            self.assertIn(phrase, brief)
        self.assertNotIn("/comments", brief)

    def test_the_check_before_landing_is_left_to_the_runner_for_the_whole_suite_and_run_for_a_targeted_check(self):
        cases = (("`bash scripts/validate.sh`", "runs scripts/validate.sh or the whole test suite, which the runner runs after your commit, so skip it", "Before you commit, run the Check before landing command"),
                 ("`python3 -m unittest tests.test_dispatch -q`", "Before you commit, run the Check before landing command the story names", "skip it"))
        for check, line, absent in cases:
            with self.subTest(check=check):
                story = dict(STORY, body=f"Do the fixture thing.\n\n**Check before landing**\n- {check}\n\n**Next**\nmore")
                brief = cmd_dispatch.headless_brief(77, story)
                self.assertIn(line, brief)
                self.assertNotIn(absent, brief)

    def test_the_builder_brief_of_a_routine_story_that_removes_tests_names_the_reader(self):
        story = {"title": "Trim", "body": "Files area: docs/RULES.md", "labels": [{"name": "S"}, {"name": "P2"}]}
        with mock.patch.object(cmd_dispatch.agent_loop, "review_mode", return_value="none"):
            self.assertIn("commit gates check the commit", cmd_dispatch.headless_brief(9, story))
            story["body"] += f"\nRemoves tests: {NAMED}"
            self.assertIn("reader reads the commit", cmd_dispatch.headless_brief(9, story))


if __name__ == "__main__":
    unittest.main()
