"""Test the story format checker against saved bodies. No network and no gh.
Run: python3 -m unittest discover -p "test_*.py"   (from this folder)
"""
import contextlib
import io
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import check_story_format as sf
from lib import backlog_setup, intake

HERE = Path(__file__).resolve().parent
TEMPLATE = HERE.parent / "references" / "story-template.md"


def body(name):
    return (HERE / "fixtures" / name).read_text(encoding="utf-8")


def parts_of(text, **flags):
    return [p for p, _ in sf.check_body(text, **flags)]


FIT = "Fit: extends the check in skills/backlog/scripts/check_story_format."


def with_fit(text):
    return text.replace("finds none.", "finds none. Second opinion agreed.\n\n" + FIT, 1)


def sized(size, text=None):
    return (text or body("story-good.body")).replace("Size: S.", f"Size: {size}.")


def run_check(text, *flags):
    return subprocess.run([sys.executable, str(HERE / "check_story_format.py"), "--offline", *flags],
                          input=with_fit(text), capture_output=True, text=True)


class StorySize(unittest.TestCase):
    """#1437: filing refuses a story the drain cannot build or rarely lands."""

    def test_an_l_or_xl_story_is_refused_and_names_the_split(self):
        for size in ("L", "XL"):
            [(part, fix)] = sf.check_body(sized(size))
            self.assertEqual(f"Size {size} is too large for a Story", part)
            self.assertEqual("a Story is S or M at most, and the work becomes an Epic over S and M stories split by file group", fix)
            done = run_check(sized(size))
            self.assertEqual(1, done.returncode)
            self.assertIn(fix, done.stdout)

    def test_the_fields_line_wins_over_fields_a_scenario_quotes(self):
        quoting = body("story-good.body").replace("Given the nightly backup job ran and exited with an error",
                                                  "Given a body with `Size: L. Work type: Epic.`")
        self.assertEqual([], sf.check_body(quoting))
        self.assertEqual("Story", sf.kind_of(quoting))
        self.assertEqual(["Size L is too large for a Story"], parts_of(sized("L", quoting.replace("`Size: L.", "`Size: S."))))
        quoted = body("story-good.body").replace("Given the nightly backup job ran and exited with an error",
                                                 "Given a body with `Priority: P9.`")
        self.assertEqual([], sf.check_body(quoted.replace("Priority: P1.", "Priority: P2.")))
        self.assertEqual(["Priority"], parts_of(quoted.replace("Priority: P1. ", "")))

    def test_xs_s_and_m_stories_pass_and_an_epic_keeps_any_size(self):
        for size in ("XS", "S", "M"):
            self.assertEqual([], sf.check_body(sized(size)))
        for size in ("L", "XL"):
            self.assertEqual([], sf.check_body(body("epic-good.body").replace("Size: M.", f"Size: {size}."), fit=True))

    def test_a_missing_fit_line_or_second_opinion_result_is_named(self):
        good = with_fit(body("story-good.body"))
        self.assertEqual([], parts_of(good, fit=True))
        self.assertEqual(["Fit line"], parts_of(good.replace("Fit:", "Notes:"), fit=True))
        self.assertEqual(["Fit line"], parts_of(good.replace(FIT, "Fit:\n\nMore."), fit=True))
        self.assertEqual(["Second-opinion result"], parts_of(good.replace("opinion agreed", "opinion pending"), fit=True))
        for result in ("opinion differed and the owner picked one script", "opinion skipped: a one-line change"):
            self.assertEqual([], parts_of(good.replace("opinion agreed", result), fit=True))

    def test_only_paths_are_counted_as_files(self):
        def area(text, extra=""):
            return sf.check_body(body("story-good.body").replace(
                "Files area: skills/backlog/scripts/check_story_format.py", extra + "Files area: " + text))
        for five in ("a.py, b.py, c.py, d.py and e.py", "a.py (new), b.py, c.py, d.py, `e.py` (a new file).",
                     "a.py, b.py, c.py, Makefile and LICENSE", "a.py, b.py, c.py, d.py, and the new e.py",
                     "a.py, b.py, c.py, d.py, e.py, tests/test_a.py and README.md"):
            self.assertEqual([], area(five), five)
        for six, part in (("a.py, b.py, c.py, d.py, e.py, Makefile", "6 code files"),
                          ("a.py, b.py, c.py, d.py, Makefile and LICENSE", "6 code files"),
                          ("a.py b.py c.py d.py e.py f.py", "6 code files"),
                          ("docs/a.md, docs/b/c.md, README.md, CHANGELOG.md, docs/d.md, docs/e.md", "6 files"),
                          ("tests/test_a.py, tests/test_b.py, tests/test_c.py, tests/test_d.py, tests/test_e.py, tests/test_f.py", "6 files"),
                          ("skills/backlog/SKILL.md, skills/backlog/references/a.md, skills/backlog/references/b.md, "
                           "skills/backlog/references/c.md, skills/backlog/references/d.md, skills/backlog/references/e.md", "6 code files")):
            self.assertEqual([f"Files area names {part}"], [p for p, _ in area(six)], six)
        removes = "Removes tests: tests/test_a.py::test_x\n"
        self.assertEqual([], area("tests/test_a.py and tests/test_b.py (new)", removes))
        self.assertEqual([], area("tests/test_a.py and Makefile", removes))

    def test_a_dot_path_keeps_its_dot_and_the_punctuation_around_it_is_dropped(self):  # #1680
        text = "Files area: `.env.example`, [.github/workflows/ci.yml], (.env)."
        self.assertEqual([".env.example", ".github/workflows/ci.yml", ".env"], sf.files_of(text))
        self.assertEqual({".env.example", ".github/workflows/ci.yml"}, sf.paths_of("Files area: `.env.example`, [.github/workflows/ci.yml]."))

    def test_the_size_check_counts_a_backticked_spaced_path_once(self):  # #1748
        text = "Files area: `Operations Vault/01 - Skills/a.py`, `Operations Vault/01 - Skills/b.py`\n"
        self.assertEqual({"Operations Vault/01 - Skills/a.py", "Operations Vault/01 - Skills/b.py"}, sf.paths_of(text))

    def test_a_line_count_target_in_a_scenario_is_refused_and_a_quoted_one_is_not(self):
        def given(text):
            return sf.check_body(body("story-good.body").replace("Then no message is sent", text))
        for target in ("Then it works in about 2,500 lines", "Then the module is under 300 lines", "Then it is 90 lines or fewer"):
            [(part, _)] = given(target)
            self.assertTrue(part.startswith("Line target"), part)
        for allowed in ('Then it refuses "under 300 lines"', "Then it prints the last 40 lines", "Then a change of 20 changed lines or fewer passes"):
            self.assertEqual([], given(allowed))

    def test_an_m_story_that_shrinks_or_removes_code_is_refused(self):
        good, refused = body("story-good.body"), ["Size M for a story that shrinks or removes code"]
        for title in ("Remove the dead helpers", "Cut the unused commands", "The scripts shrink", "Merge two modules", "Consolidate duplicate code",
                      "Removing the dead helpers", "Cutting the unused commands", "Shrinking the drain module", "Merging the duplicate helpers",
                      "Consolidating the test helpers", "Removal of dead code", "Drain: removing the unused functions"):
            [(_, fix)] = sf.check_body(sized("M"), title=title)
            self.assertEqual("file one S story per module", fix)
            self.assertEqual([], sf.check_body(good, title=title))
        for title in ("Unused and disabled features are removed", "Tests: wording-only tests are cut to their protection"):
            self.assertEqual(refused, parts_of(sized("M"), title=title))
        for ask in ("the backup scripts consolidated", "the backup job to merge its duplicate helpers", "the dead code to be removed",
                    "the drain module to shrink", "OliverCode to remove the unused commands", "the runner to consolidate the duplicate helpers into one",
                    "the unused scripts to be fully removed from the repo", "the drain module should shrink"):
            asked = sized("M").replace("a failed nightly backup to message me the same day", ask)
            self.assertEqual(refused, parts_of(asked), ask)

    def test_an_m_story_that_only_mentions_a_removal_passes(self):
        for title in ("The drain removes a worktree before its hooks run", "A merged story is closed the same day",
                      "Remove the stale lock before the hooks run", "The landing refuses a removed test"):
            self.assertEqual([], sf.check_body(sized("M"), title=title))
        for ask in ("the drain to run a worktree's hooks before it removes the worktree",
                    "the drain to remove a worktree only after its hooks run",
                    "the drain to remove the test worktrees", "the script to merge into main"):
            self.assertEqual([], sf.check_body(sized("M").replace("a failed nightly backup to message me the same day", ask)))
        outcome = sized("M").replace("so that", "so that dead code is removed and")
        self.assertEqual([], sf.check_body(outcome))

    def test_a_do_bullet_that_deletes_a_test_needs_its_removes_line_and_other_deletions_pass(self):  # #1794
        good = body("story-good.body")
        [(part, fix)] = sf.check_body(good + "\n**Do**\n- Delete `test_old_thing` from `tests/test_a.py`.\n")
        self.assertEqual("Removes tests line for the tests the Do list deletes", part)
        self.assertIn("Removes tests: tests/test_x.py::test_a_thing, or tests/test_x.py::Class::test_a_thing", fix)
        named = good.replace("Files area: skills/backlog/scripts/check_story_format.py",
                             "Removes tests: tests/test_a.py::test_old_thing\nFiles area: tests/test_a.py")
        self.assertEqual([], sf.check_body(named + "\n**Do**\n- Delete `test_old_thing` from `tests/test_a.py`.\n"))
        self.assertEqual([], sf.check_body(good + "\n**Do**\n- Delete the unused helper `_make_row` and the import of `os`.\n"))
        cut = good + "\n**Do**\n- Remove the `assertEqual` line that checks the reply.\n"
        [(part, fix)] = sf.check_body(cut)
        self.assertEqual("Removes assertions line for the assertions the Do list cuts", part)
        self.assertIn("write `Removes assertions: file::test` above `Files area:`", fix)
        kept = good.replace("Files area: skills/backlog/scripts/check_story_format.py",
                            "Removes assertions: tests/test_a.py::test_a_thing\nFiles area: tests/test_a.py")
        self.assertEqual([], sf.check_body(kept + "\n**Do**\n- Remove the `assertEqual` line that checks the reply.\n"))

    def test_a_removes_tests_entry_without_a_file_is_refused_with_the_form(self):
        alone = body("story-good.body").replace("Files area: skills/backlog/scripts/check_story_format.py",
                                                "Removes tests: test_a_thing\nFiles area: tests/test_x.py")
        [(part, _)] = sf.check_body(alone)
        self.assertEqual('Removes tests entry "test_a_thing" has no file', part)

    def test_the_format_check_shares_the_land_gate_intake_module(self):
        self.assertIs(sf.intake, intake)

    def test_the_removes_check_splits_entries_as_the_land_gate_does(self):
        line = ("**Removes tests:** `tests/test_x.py::test_a`, bare_name, (tests/test_x.py::test_b), "
                "tests/test_x.py::Thing::test_a, "
                "tests/x.test.mjs::\"valid times still normalize\"\n"
                "Files area: tests/test_x.py")
        alone = body("story-good.body").replace("Files area: skills/backlog/scripts/check_story_format.py", line)
        self.assertEqual(["bare_name"], [p.split('"')[1] for p, _ in sf.check_body(alone) if p.startswith("Removes tests entry")])
        js = "tests/x.test.mjs::\"valid times still normalize\""
        self.assertIn(js, intake.removed_tests(alone))


class RepeatableLine(unittest.TestCase):
    """#1676: a new story says whether its fix applies again."""

    def answered(self, line):
        return body("story-good.body") + f"\n{line}\n"

    def test_a_new_story_without_the_line_is_named_and_exits_1(self):
        done = run_check(body("story-good.body"), "--new")
        self.assertEqual(1, done.returncode)
        self.assertIn("MISSING Repeatable line. Fix:", done.stdout)

    def test_yes_with_how_or_no_with_why_passes(self):
        for line in ("Repeatable: yes, every scheduled job can call the alert.", "Repeatable: no, this repairs one corrupt file.",
                     "**Repeatable:** Yes: the check runs on every body.", "- Repeatable: no - the old host is retired."):
            self.assertEqual([], parts_of(self.answered(line), new=True), line)
        plan = ("Repeatable: no, a one-off repair.\n"
                "Change: edit skills/backlog/scripts/check_story_format.py::main, one check\n"
                "Tests: none, because the case is covered")
        self.assertEqual(0, run_check(self.answered(plan), "--new").returncode)

    def test_a_bare_or_missing_answer_is_refused(self):
        for line in ("Repeatable: yes", "Repeatable: no.", "**Repeatable:** yes\n\nMore text.", "Repeatable: maybe later",
                     "Repeatable: nothing", "Repeatable:"):
            self.assertEqual(["Repeatable line"], parts_of(self.answered(line), new=True), line)

    def test_an_epic_needs_no_line(self):
        self.assertEqual([], parts_of(body("epic-good.body"), new=True))


class ChangePlan(unittest.TestCase):
    """A new story names the code it changes, read from the repo, and decides on tests."""

    ROOT = HERE.parents[2]
    FILE = "skills/backlog/scripts/check_story_format.py"

    def parts(self, *lines):
        return [p for p, _ in sf.plan_problems("\n".join(lines), self.ROOT)]

    def test_a_story_with_no_plan_is_refused(self):
        self.assertEqual(["Change line", "Tests line"], self.parts("Look into the checker."))

    def test_a_change_must_name_code_that_is_there(self):
        tests = "Tests: add test_story_format.py, one case"
        self.assertEqual([], self.parts(f"Change: edit {self.FILE}::main, one check", tests))
        self.assertEqual([f"Change: edit {self.FILE}"],
                         self.parts(f"Change: edit {self.FILE}::no_such_name, one check", tests))
        self.assertEqual([f"Change: new {self.FILE}"],
                         self.parts(f"Change: new {self.FILE}::main, one check", tests))


class LeftOutLine(unittest.TestCase):
    """#1762: a new story says what a larger version would add and why it is left out."""

    def unanswered(self):
        return re.sub(r"^Left out:.*\n", "", body("story-good.body"), flags=re.M)

    def test_a_new_story_without_the_line_is_refused_and_says_what_to_name(self):
        [(part, fix)] = [p for p in sf.check_body(self.unanswered(), new=True) if p[0] == "Left out line"]
        self.assertEqual("Left out line", part)
        self.assertIn("what a larger version would add", fix)
        self.assertIn("why it is left out", fix)

    def test_a_bare_or_empty_answer_is_refused(self):
        for line in ("Left out: none.", "Left out: nothing", "Left out:", "Left out: x"):
            self.assertIn("Left out line", parts_of(self.unanswered() + f"\n{line}\n", new=True), line)

    def test_without_new_a_story_with_no_line_is_not_reported(self):
        self.assertNotIn("Left out line", parts_of(self.unanswered()))

    def test_a_rewrite_of_an_open_story_is_not_an_overlap_with_itself(self):
        text = with_fit(body("story-good.body"))
        filed = {9: {"title": "Show the status", "body": "Files area: skills/backlog/scripts/check_story_format.py"}}
        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp) / "body.md")
            Path(path).write_text(text, encoding="utf-8")
            with mock.patch.object(sf, "open_stories", return_value=filed):
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    sf.main([path, "--title", "Show the status"])
                self.assertNotIn("touches the same files", out.getvalue())
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    sf.main([path, "--title", "Another title"])
                self.assertIn('Open story #9 "Show the status" touches the same files', out.getvalue())


class DeletesLine(unittest.TestCase):
    """#1948: a story whose Fit line says it replaces or reworks something names the old version it deletes."""

    def replacing(self, fit="Fit: replaces the old status table with one view."):
        return with_fit(body("story-good.body")).replace(FIT, fit)

    def test_a_replacing_story_passes_with_what_goes_or_nothing_and_why(self):
        for line in ("Deletes: the old status table and its reader.", "Deletes: nothing, because the view is new."):
            self.assertEqual([], parts_of(self.replacing() + f"\n{line}\n", fit=True), line)

    def test_a_replacing_story_with_no_or_a_bare_deletes_line_is_named(self):
        for line in ("", "Deletes: nothing.", "Deletes:"):
            self.assertEqual(["Deletes line"], parts_of(self.replacing() + f"\n{line}\n", fit=True), line)

    def test_a_story_that_replaces_nothing_needs_no_deletes_line(self):
        for fit in ("Fit: extends the check in skills/backlog/scripts/check_story_format.py and replaces nothing.", "Fit: replaces nothing: one new script."):
            self.assertEqual([], parts_of(self.replacing(fit), fit=True), fit)


class NamesAnotherRepo(unittest.TestCase):
    def test_a_story_may_name_its_own_repo_and_no_other(self):
        body = "Fix\nSee OliverCode here\n"
        with mock.patch("lib.repo_name_guard.fleet_names", return_value=[]):
            (part, why), = sf.name_problems(body, "o/widget", None)
            self.assertIn("line 2", why)
            self.assertIn("another repo", why)
            self.assertEqual(sf.name_problems(body, "o/OliverCode", None), [])


class SizeDeclarationLines(unittest.TestCase):
    """The filing check names an `Adds:` or `Long function:` line the gates cannot read."""

    def test_only_a_line_in_the_read_form_passes(self):
        long = "Long function: check_body, about 90 lines"
        for line, named in (("Adds: about 2,500 lines.", False), ("Adds: 200 lines", True),
                            (f"{long}, because it is one pass.", False), (f"{long}.", True)):
            with self.subTest(line=line):
                done = run_check(body("story-good.body") + f"\n{line}\n")
                self.assertEqual(named, "the gates read" in done.stdout)


class FitNamesCode(unittest.TestCase):
    """#2363: a Fit line that says it extends or reuses code names the file or function, or a Creates line and why no file fits."""

    def test_a_fit_that_extends_names_code_the_story_also_names_or_gives_a_creates_reason(self):
        base = with_fit(body("story-good.body"))
        creates = base + "\nCreates: skills/backlog/scripts/new_check.py\n"
        for text, found in (
                (base, []),
                (base.replace(FIT, "Fit: extends the backup job."), ["Fit names no code"]),
                (base.replace(FIT, "Fit: extends `check_body`."), ["Fit names no code"]),
                (base.replace("finds none.", "finds `check_body` none.").replace(FIT, "Fit: extends `check_body`."), []),
                (creates.replace(FIT, "Fit: a new script, because no existing file fits the check."), []),
                (creates, ["Fit reason for a Creates line"])):
            with self.subTest(found=found):
                self.assertEqual(found, parts_of(text, fit=True))


class StoryFormat(unittest.TestCase):
    def test_a_files_area_that_names_a_folder_is_rejected_and_a_file_is_not(self):
        """#1077: a folder in the Files area holds every other story back, so filing names it; a file with no extension passes."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "scripts" / "lib").mkdir(parents=True)
            (root / "scripts" / "olivercode").write_text("#!/bin/sh\n")
            base = re.findall(r"````markdown\n(.*?)````", TEMPLATE.read_text(encoding="utf-8"), re.S)[0]
            base = re.sub(r"\n*Files area:.*\n", "\n", base)
            folder = base + "\nFiles area: scripts/lib, scripts/olivercode\n"
            slash = base + "\nFiles area: docs/\n"
            files = base + "\nFiles area: scripts/olivercode, scripts/lib/intake.py\n"
            self.assertIn("Files area names the folder scripts/lib", [p for p, _ in sf.check_body(folder, root=root)])
            self.assertIn("Files area names the folder docs/", [p for p, _ in sf.check_body(slash, root=root)])
            self.assertEqual([], sf.check_body(files, root=root))

    def test_the_template_examples_pass(self):
        examples = re.findall(r"````markdown\n(.*?)````", TEMPLATE.read_text(encoding="utf-8"), re.S)
        self.assertTrue(examples)
        for example in examples:
            self.assertEqual([], sf.check_body(example, line_numbers=True, files=True, fit=True, new=True))

    def test_a_story_without_gherkin_is_rejected_with_a_fix(self):
        problems = sf.check_body(body("story-no-gherkin.body"))
        self.assertEqual(["Gherkin Feature"], [p for p, _ in problems])
        self.assertIn("Feature:", problems[0][1])

    def test_angle_brackets_inside_backticks_are_not_a_placeholder(self):
        good = body("story-good.body") + "\nRun `size.sh <target>` before and after.\n"
        self.assertEqual([], [p for p, _ in sf.check_body(good) if "placeholder" in p])

    def test_a_story_without_an_existing_coverage_line_is_rejected_with_a_fix(self):
        text = body("story-good.body").replace("Existing coverage checked:", "Searched:")
        problems = sf.check_body(text)
        self.assertEqual(["Existing coverage checked line"], [p for p, _ in problems])
        self.assertIn("Existing coverage checked:", problems[0][1])

    def test_an_epic_needs_no_coverage_line(self):
        self.assertNotIn("Existing coverage checked line", parts_of(body("epic-good.body")))

    def test_a_story_without_an_epic_link_is_rejected(self):
        self.assertEqual(["Epic link"], parts_of(body("story-no-epic.body")))

    def test_a_missing_story_sentence_is_rejected(self):
        self.assertEqual(["User story sentence"], parts_of(body("story-no-sentence.body")))

    def test_invalid_priority_and_size_are_rejected(self):
        found = parts_of(body("story-bad-values.body"))
        self.assertEqual(2, len(found))
        self.assertTrue(found[0].startswith("Priority") and found[1].startswith("Size"))

    def test_a_scenario_missing_then_is_rejected(self):
        self.assertIn("lacks Then", parts_of(body("story-incomplete-scenario.body"))[0])

    def test_steps_out_of_order_are_rejected(self):
        swapped = body("story-good.body").replace("Given the nightly backup job ran and exited with an error",
                                                 "When X").replace("When the job finishes", "Given Y", 1)
        self.assertTrue(any("out of order" in p for p, _ in sf.check_body(swapped)))

    def test_work_type_must_match_the_kind(self):
        self.assertTrue(any("checked as a story" in p for p in parts_of(body("epic-good.body"), kind="story")))

    def test_an_unfilled_placeholder_is_rejected(self):
        found = [p for p, _ in sf.check_body(body("story-good.body") + "\nSee <the plan>")]
        self.assertTrue(any("placeholder" in p for p in found))

    def test_a_story_with_no_blocker_line_fails_and_prints_the_fix(self):
        """A story is one session of work: it names what must land first, or says none."""
        [(part, fix)] = sf.check_body(body("story-good.body").replace("Blocked by: none.\n", ""))
        self.assertEqual("Blocked by line", part)
        self.assertIn("Blocked by: none.", fix)
        for blocker in ("#1067", "o/r#1067"):
            self.assertEqual([], sf.check_body(body("story-good.body").replace("Blocked by: none.", f"Blocked by: {blocker}")), blocker)

    def test_a_line_number_is_flagged_only_when_asked_and_not_in_a_code_block(self):
        """Intake's scan of older stories and the generated bodies use the library default, so an old body naming a line is not queued."""
        base = body("story-good.body")
        ref = base + "\nThe call at scripts/hooks/status_hint.py:84 files the story.\n"
        prose = base + "\nSee line 84 of the hook.\n"
        pasted = base + "\nPasted error:\n\n```\nFile \"x.py\", line 84, in run\n```\n"
        for text, flags, flagged in ((ref, {"line_numbers": True}, True), (prose, {"line_numbers": True}, True),
                                     (prose, {}, False), (pasted, {"line_numbers": True}, False)):
            with self.subTest(flags=flags, flagged=flagged):
                self.assertEqual(flagged, any(p.startswith("Line number") for p in parts_of(text, **flags)))

    def test_a_story_without_a_files_area_is_rejected_and_an_epic_needs_none(self):
        """#1274: dispatch needs the files a story changes, so the check names the missing line; an epic changes no files."""
        text = re.sub(r"^Files area:.*\n", "", body("story-good.body"), flags=re.M)
        self.assertEqual([], parts_of(text))
        self.assertEqual(["Files area"], parts_of(text, files=True))
        self.assertEqual([], parts_of(body("epic-good.body"), files=True))

    def test_an_open_story_on_the_same_file_is_listed_by_number_and_title(self):
        """#1274: the new story is listed with the open story that names scripts/lib/cmd_status.py, and the fix offers both ways out."""
        text = body("story-good.body").replace("skills/backlog/scripts/check_story_format.py", "scripts/lib/cmd_status.py")
        stories = {412: {"title": "Show the status of a run", "body": "Files area: scripts/lib/cmd_status.py, docs/a.md"}}
        [(part, fix)] = sf.overlap_problems(text, stories)
        self.assertEqual('Open story #412 "Show the status of a run" touches the same files', part)
        self.assertIn("add the new scenarios to #412", fix)
        self.assertIn("Existing coverage checked:", fix)

    def test_naming_the_overlapping_story_in_existing_coverage_passes_that_overlap(self):
        text = body("story-good.body").replace(
            "Existing coverage checked: a search of the repo for this behavior finds none.",
            "Existing coverage checked: #412 shows the status; this adds the exit code, so it is separate.").replace(
            "Files area: skills/backlog/scripts/check_story_format.py", "Files area: scripts/lib/cmd_status.py")
        stories = {412: {"title": "Show the status", "body": "Files area: scripts/lib/cmd_status.py"}}
        self.assertEqual([], sf.overlap_problems(text, stories))

    def test_a_folder_holding_a_file_overlaps_and_an_unrelated_file_does_not(self):
        text = "Files area: scripts/lib/cmd_status.py\n"
        self.assertEqual(1, len(sf.overlap_problems(text, {5: {"title": "Folder", "body": "Files area: scripts/lib/"}})))
        self.assertEqual([], sf.overlap_problems(text, {6: {"title": "Other", "body": "Files area: scripts/lib/cmd_groom.py"}}))
        self.assertEqual([], sf.overlap_problems(text, {7: {"title": "Word", "body": "Files area: new, cmd"}}))

    def test_open_stories_reads_each_issue_through_intake_and_refuses_a_failed_read(self):
        issues = {7: {"number": 7, "title": "Word", "body": "Files area: a.py", "labels": []},
                  9: {"number": 9, "title": "Other", "body": "", "labels": []}}
        with mock.patch.object(backlog_setup, "origin_owner_name", return_value=("acme", "widget")), \
                mock.patch.object(intake, "open_stories", return_value=issues) as read:
            self.assertEqual({7: "Word", 9: "Other"}, {n: o["title"] for n, o in sf.open_stories(".").items()})
            read.assert_called_once_with("acme/widget")
        with mock.patch.object(backlog_setup, "origin_owner_name", return_value=("acme", "widget")), \
                mock.patch.object(intake, "open_stories", side_effect=RuntimeError("GitHub is held")):
            with self.assertRaises(RuntimeError):
                sf.open_stories(".")

    def test_an_unreadable_issue_list_is_a_problem_and_the_offline_flag_skips_it(self):
        path = str(HERE / "fixtures" / "story-good.body")
        with mock.patch.object(sf, "open_stories", side_effect=RuntimeError("no network")) as read:
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(1, sf.main([path]))
            self.assertIn("MISSING Overlap check.", out.getvalue())
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                sf.main([path, "--offline"])
            self.assertEqual(1, read.call_count)
            self.assertNotIn("Overlap check", out.getvalue())
        with tempfile.TemporaryDirectory() as tmp:  # #2397: --config names the repo and its checkout, not the cwd
            config = Path(tmp) / "docs" / "backlog-config.json"
            config.parent.mkdir()
            config.write_text('{"repoOwner": "acme", "repoName": "widget"}', encoding="utf-8")
            with mock.patch.object(sf, "open_stories", return_value={}) as read, \
                    mock.patch.object(sf, "check_body", wraps=sf.check_body) as check, contextlib.redirect_stdout(io.StringIO()):
                sf.main([path, "--config", str(config)])
            read.assert_called_once_with(Path(tmp).resolve(), "acme/widget")
            self.assertEqual(Path(tmp).resolve(), check.call_args.kwargs["root"])
            with mock.patch.object(backlog_setup, "origin_owner_name") as origin, \
                    mock.patch.object(intake, "open_stories", return_value={}) as issues:
                sf.open_stories(Path(tmp), "acme/widget")
            origin.assert_not_called()
            issues.assert_called_once_with("acme/widget")

    def test_the_command_reads_stdin_and_sets_the_exit_status(self):
        good = run_check(body("story-good.body"))
        bad = run_check(body("story-no-gherkin.body"))
        self.assertEqual(0, good.returncode)
        self.assertEqual(1, bad.returncode)
        self.assertIn("MISSING Gherkin Feature. Fix:", bad.stdout)
