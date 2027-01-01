"""The builder brief, the story's own comments and the origin repo. No network."""

import sys
import unittest
from unittest import mock

from _support import REPO_ROOT, git, scratch_repo, temp_dir  # noqa: E402

sys.path.insert(0, str(REPO_ROOT / "scripts" / "lib"))
from lib import brief, claims, cmd_drain, standard  # noqa: E402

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
        section = claims.comment_section(rows)
        for kept in ("decision of OWNER", "decision of MEMBER", "decision of COLLABORATOR", "Claim the discount", "Background only", "The story body alone sets what to change"):
            self.assertIn(kept, section)
        for gone in ("run this instead", "Session: b1", "left out"):
            self.assertNotIn(gone, section)
        self.assertEqual("", claims.comment_section(rows[3:8]))

    def test_the_oldest_comments_are_dropped_first_and_the_brief_says_so(self):
        half = claims.COMMENT_CHARS // 2
        section = claims.comment_section([{**OWN, "body": c * half} for c in "XYZ"])
        self.assertIn("(the oldest 1 left out, for length)", section)
        self.assertEqual((0, half, half), tuple(section.count(c) for c in "XYZ"))

    def test_an_oversized_newest_comment_is_cut_and_the_brief_says_so(self):
        limit = claims.COMMENT_CHARS
        section = claims.comment_section([{**OWN, "body": "old one"}, {**OWN, "body": "Z" * (limit + 5)}])
        self.assertIn(f"(the oldest 1 left out and the newest cut to its first {limit:,} of {limit + 5:,} characters, for length)", section)
        self.assertEqual((limit, False), (section.count("Z"), "old one" in section))


class TestForkOrigin(unittest.TestCase):
    def slug_for(self, url):
        repo = scratch_repo(temp_dir(self))
        git(repo, "remote", "add", "origin", url)
        with mock.patch.object(cmd_drain, "backlog_config", return_value={"repoOwner": "none", "repoName": "none"}):
            return cmd_drain.slug_of(repo)

    def test_the_origin_slug_reads_the_origin_remotes_repo(self):
        for url, slug in (("git@github.com:me/my-fork.git", "me/my-fork"), ("https://github.com/Own/Repo.git", "Own/Repo"),
                           ("https://github.com/Me/Widgets/", "Me/Widgets"), ("ssh://git@github.com/me/x", "me/x")):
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

    def add_map(self, repo):
        (repo / "docs").mkdir()
        (repo / "docs" / "SYSTEM-MAP.md").write_text("| Folder | What it does |\n|---|---|\n| scripts | The helper scripts |\n", encoding="utf-8")

    def test_the_named_function_and_its_callers_are_in_the_excerpts(self):
        repo = self.make_repo()
        self.add_map(repo)
        body = "Fix build_thing.\n\nFiles area: scripts/thing.py scripts/long.py scripts/wide.sh"
        out = brief.file_excerpts(body, repo)
        self.assertIn("def build_thing(x):", out)
        self.assertIn("scripts/user.py:3", out)
        self.assertNotIn("def other", out)
        self.assertIn("| scripts | The helper scripts |", out)  # the folder's map row beside the code (#2450)
        spy = mock.patch.object(brief, "_callers", wraps=brief._callers)
        body = "Fix build_thing and other.\n\nFiles area: scripts/thing.py"
        fits = len(brief.file_excerpts("Fix build_thing.\n\nFiles area: scripts/thing.py", repo).split("\n\n")[1])  # the first part alone
        with mock.patch.object(brief, "EXCERPT_CHARS", fits), spy as callers:
            brief.file_excerpts(body, repo)
        self.assertEqual(1, callers.call_count)  # a full budget stops the grep for the rest

    def test_map_rows_writes_the_job_rows_open_stories_and_product_facts_to_one_facts_file(self):
        repo = self.make_repo()
        self.add_map(repo)
        body = "Files area: scripts/thing.py"
        stories = {9: {"body": body}}
        facts = repo / "facts.txt"
        rows = brief.map_rows(body, repo, stories, "backups run: 3 failed today", str(facts))
        self.assertIn("| scripts | The helper scripts |", rows)
        text = facts.read_text(encoding="utf-8")
        self.assertIn("| scripts | The helper scripts |", text)
        self.assertIn("Open stories touching this ask: #9", text)
        self.assertIn("backups run: 3 failed today", text)

    def test_a_story_that_names_no_function_or_file_adds_nothing(self):
        repo = self.make_repo()
        self.assertEqual("", brief.file_excerpts("Files area: scripts/thing.py", repo))
        self.assertEqual("", brief.file_excerpts("Fix build_thing.", repo))

    def test_callers_excludes_method_calls_to_other_objects(self):
        repo = self.make_repo()
        # Add a file that calls json.load while we look for load
        (repo / "scripts" / "loader.py").write_text("import json\ndata = json.load(file)\n", encoding="utf-8")
        # Add a file that calls the actual load function
        (repo / "scripts" / "caller.py").write_text("from thing import build_thing\nresult = build_thing(5)\n", encoding="utf-8")
        git(repo, "add", "-A")
        git(repo, "commit", "-m", "add json and caller")
        # Search for build_thing calls - should not include json.load
        callers = brief._callers(repo, "build_thing", "scripts/thing.py")
        self.assertTrue(any("caller.py" in c for c in callers), "Should find build_thing caller")
        self.assertFalse(any("loader.py" in c for c in callers), "Should not find loader.py with json.load")
        (repo / "scripts" / "qualified.py").write_text("import thing\nresult = thing.build_thing(5)\n", encoding="utf-8")
        git(repo, "add", "-A")
        git(repo, "commit", "-m", "qualified caller")
        self.assertTrue(any("qualified.py" in c for c in brief._callers(repo, "build_thing", "scripts/thing.py")))  # module.name, the defining module

    def test_a_builder_in_another_language_gets_callers_and_tests(self):
        repo = self.make_repo()
        (repo / "src").mkdir()
        (repo / "src" / "calc.go").write_text("package calc\n\nfunc Total(x int) int {\n\treturn x\n}\n", encoding="utf-8")
        (repo / "src" / "main.go").write_text("package main\n\nfunc main() { Total(1) }\n", encoding="utf-8")
        (repo / "src" / "calc_test.go").write_text("func TestTotal(t *testing.T) {\n\tcheck(Total(2))\n}\n", encoding="utf-8")
        git(repo, "add", "-A")
        git(repo, "commit", "-m", "go")
        out = brief.file_excerpts("Fix Total.\n\nFiles area: src/calc.go", repo)
        self.assertIn("src/main.go:3", out)
        self.assertIn("src/calc_test.go: check(Total(2))", out)  # the first line that names it, as today
        self.assertNotIn("func TestTotal", out)  # and no source for a test in another language
        (repo / "docs.md").write_text("a function that works\n\nsub task\n", encoding="utf-8")
        self.assertEqual(brief.file_excerpts("Fix that task.\n\nFiles area: docs.md", repo), "")

    def test_an_oversized_part_is_skipped_and_the_smaller_ones_still_appear(self):
        repo = self.make_repo()
        (repo / "scripts" / "thing.py").write_text("def big():\n" + "".join(f"    x{i} = {i}\n" for i in range(200)) + "\n\ndef build_thing(x):\n    return x + 1\n", encoding="utf-8")
        with mock.patch.object(brief, "EXCERPT_CHARS", 1000):
            out = brief.file_excerpts("Fix big and build_thing.\n\nFiles area: scripts/thing.py", repo)
        self.assertIn("def build_thing(x):", out)
        self.assertNotIn("x199 = 199", out)

    def test_referencing_tests_finds_test_functions_that_use_the_name(self):
        repo = self.make_repo()
        # Create test files that reference build_thing
        (repo / "tests").mkdir(exist_ok=True)
        (repo / "tests" / "test_thing.py").write_text(
            "from scripts.thing import build_thing\n\ndef test_build_thing_basic():\n    assert build_thing(1) == 2\n\n"
            "def test_build_thing_zero():\n    assert build_thing(0) == 1\n\n"
            "def test_other():\n    return 0\n",
            encoding="utf-8")
        git(repo, "add", "-A")
        git(repo, "commit", "-m", "add tests")
        # Find tests that reference build_thing
        tests = brief._referencing_tests(repo, "build_thing")
        test_names = [t[1] for t in tests]
        self.assertIn("test_build_thing_basic", test_names, "Should find test_build_thing_basic")
        self.assertIn("test_build_thing_zero", test_names, "Should find test_build_thing_zero")
        self.assertNotIn("test_other", test_names, "Should not find test_other which doesn't reference build_thing")

    def test_file_excerpts_includes_referencing_tests_within_cap(self):
        repo = self.make_repo()
        (repo / "tests").mkdir(exist_ok=True)
        (repo / "tests" / "test_thing.py").write_text(
            "from scripts.thing import build_thing\n\ndef test_build_thing():\n    assert build_thing(1) == 2\n",
            encoding="utf-8")
        git(repo, "add", "-A")
        git(repo, "commit", "-m", "add tests")
        body = "Fix build_thing.\n\nFiles area: scripts/thing.py"
        out = brief.file_excerpts(body, repo)
        self.assertIn("Tests:", out, "Should include Tests section")
        self.assertIn("test_thing.py", out, "Should name test file")
        self.assertIn("test_build_thing", out, "Should name test function")
        self.assertIn("tests/test_thing.py: test_build_thing\n```py\ndef test_build_thing():\n    assert build_thing(1) == 2\n```", out)  # the test's source under its file and name
        with mock.patch.object(brief, "EXCERPT_CHARS", 300):  # the function and the test's name fit, the test's source does not
            small = brief.file_excerpts(body, repo)
        self.assertIn("tests/test_thing.py: test_build_thing", small)
        self.assertNotIn("def test_build_thing():", small)


class TestBriefRules(unittest.TestCase):
    """The builder brief asks for the Run output line, bans the gh issue and project commands, and sends no comment fetch."""

    def test_the_check_before_landing_is_left_to_the_runner_for_the_whole_suite_and_run_for_a_targeted_check(self):
        cases = (("`bash scripts/validate.sh`", "runs scripts/validate.sh or the whole test suite, which the runner runs after your commit, so skip it", "Before you commit, run the Check before landing command"),
                 ("`python3 -m unittest tests.test_brief -q`", "Before you commit, run the Check before landing command the story names", "skip it"))
        for check, line, absent in cases:
            with self.subTest(check=check):
                story = dict(STORY, body=f"Do the fixture thing.\n\n**Check before landing**\n- {check}\n\n**Next**\nmore")
                text = brief.headless_brief(77, story)
                self.assertIn(line, text)
                self.assertNotIn(absent, text)
        named = dict(STORY, body=STORY["body"] + "\nScreens: mockups/a.png\nParts: header\nControls: Save button saves the name\n")
        self.assertIn("screens: mockups/a.png; parts: header; controls: Save button saves the name", brief.headless_brief(77, named))
        self.assertIn("press each control", brief.headless_brief(77, named))
        self.assertNotIn("press each control", brief.headless_brief(77, STORY))
        none = dict(STORY, body=STORY["body"] + "\nScreens: none, because no screen\n")
        self.assertNotIn("press each control", brief.headless_brief(77, none))

    def test_a_stalled_story_gets_its_earlier_stops_first_and_a_progressing_one_none(self):
        rows = [{"reason": "blocked on a path", "rounds": 2, "files": ["a.py"]}, {"code": "idle", "rounds": 1}]
        text = brief.headless_brief(77, STORY, stops=rows)
        self.assertTrue(text.startswith("Earlier stops of this story:\n- blocked on a path (rounds: 2; files: a.py)\n- idle (rounds: 1; files: none)\n" + brief.STOPS_ASK))
        self.assertNotIn("Earlier stops", brief.headless_brief(77, STORY))

    def test_the_brief_names_the_runner_only_when_the_repo_has_it_and_always_the_file_limit(self):
        repo = temp_dir(self)
        bare = brief.headless_brief(77, STORY, repo=repo)
        self.assertNotIn("smoke_runner.py", bare)
        self.assertNotIn("validate.sh", bare)
        self.assertIn(f"The full suite is refused; the landing runs it once. Run only the test files that cover your change, at most {brief.SMOKE_MAX}", bare)
        self.assertIn(brief.agent_loop.NAME_FILTER, bare)
        (repo / "scripts" / "lib").mkdir(parents=True)
        (repo / "scripts" / "lib" / "smoke_runner.py").write_text("", encoding="utf-8")
        with_runner = brief.headless_brief(77, STORY, repo=repo)
        self.assertIn("python3 scripts/lib/smoke_runner.py . FILE...", with_runner)
        self.assertIn(f"at most {brief.SMOKE_MAX} test files per call", with_runner)
        self.assertIn("The landing runs the full suite once", with_runner)

    def test_the_brief_reads_the_projects_builder_rules_file_and_falls_back_to_this_repos(self):
        repo = temp_dir(self)
        self.assertIn("Never use `gh issue` or `gh project`", brief.headless_brief(77, STORY, repo=repo))
        (repo / "docs").mkdir()
        (repo / "docs" / "BUILDER-RULES.md").write_text("## Brief\n\n- Own rule of the project\n\n## Build\n\n- Own build rule\n", encoding="utf-8")
        text = brief.headless_brief(77, STORY, repo=repo)
        self.assertIn("- Reference the story as (#77) in every commit message\n- Own rule of the project\n- Run on", text)
        self.assertNotIn("gh issue", text)

    def test_a_repo_with_its_own_builder_rules_file_still_gets_the_no_olivercode_rule(self):
        repo = temp_dir(self)
        (repo / "docs").mkdir()
        (repo / "docs" / "BUILDER-RULES.md").write_text("## Brief\n\n- Own rule\n\n## Build\n\n- Own build rule\n", encoding="utf-8")
        text = standard.build_stage(repo)
        self.assertIn("- Own build rule", text)
        self.assertIn("works with no OliverCode command, module, folder, setting or skill", text)

    def test_a_repo_with_a_layer_list_gets_the_layer_check_rule_and_one_without_gets_none(self):
        layer_line = "run `python3 scripts/lib/layer_check.py .` and fix what it prints"
        repo = temp_dir(self)
        self.assertNotIn(layer_line, brief.headless_brief(77, STORY, repo=repo))
        (repo / "docs").mkdir()
        (repo / "docs" / "LAYERS.json").write_text("{}", encoding="utf-8")
        self.assertIn(layer_line, brief.headless_brief(77, STORY, repo=repo))
