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

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "tests"))
import _support  # noqa: F401  isolates the local config
import check_story_format as sf
from lib import backlog_setup, intake

HERE = Path(__file__).resolve().parent


def body(name):
    return (HERE / "fixtures" / name).read_text(encoding="utf-8")


def parts_of(text, **flags):
    return [p for p, _ in sf.check_body(text, **flags)]


FIT = "Fit: extends the check in skills/backlog/scripts/check_story_format."


def with_fit(text):
    return text.replace("finds none.", "finds none. Second opinion agreed.\n\n" + FIT, 1)


def run_check(text, *flags):
    return subprocess.run([sys.executable, str(HERE / "check_story_format.py"), "--offline", *flags],
                          input=with_fit(text), capture_output=True, text=True)


GOOD = body("story-good.body")
GOOD_PATH = str(HERE / "fixtures" / "story-good.body")
# the complete fixture, with a Fit line, a second-opinion result and a Repeatable line, so every flag passes at once
FULL = with_fit(GOOD) + "\nRepeatable: yes, every nightly job can use this alert.\n"


class CheckBody(unittest.TestCase):
    """Each row breaks one part check_body must still name, with the flag that requires it."""

    def test_the_complete_fixture_passes_every_flag(self):
        self.assertEqual([], parts_of(FULL, files=True, fit=True, new=True))

    def test_each_missing_or_malformed_part_is_named(self):
        tail = "\n**Do**\n- Delete `test_old_thing` from `tests/test_a.py`.\n"
        cut = "\n**Do**\n- Remove the `assertEqual` line that checks the reply.\n"
        rows = {
            "no gherkin": (body("story-no-gherkin.body"), {}, ["Gherkin Feature"]),
            "no story sentence": (body("story-no-sentence.body"), {}, ["User story sentence"]),
            "no epic link": (body("story-no-epic.body"), {}, ["Epic link"]),
            "no blocked by line": (GOOD.replace("Blocked by: none.\n", ""), {}, ["Blocked by line"]),
            "no existing coverage line": (GOOD.replace("Existing coverage checked:", "Searched:"), {}, ["Existing coverage checked line"]),
            "an epic needs no files area": (body("epic-good.body"), {"files": True}, []),
            "no files area, required": (re.sub(r"^Files area:.*\n", "", GOOD, flags=re.M), {"files": True}, ["Files area"]),
            "no files area, not required": (re.sub(r"^Files area:.*\n", "", GOOD, flags=re.M), {}, []),
            "no fit line": (with_fit(GOOD).replace("Fit:", "Notes:"), {"fit": True}, ["Fit line"]),
            "no second-opinion result": (with_fit(GOOD).replace("opinion agreed", "opinion pending"), {"fit": True}, ["Second-opinion result"]),
            "a skipped second opinion still passes": (with_fit(GOOD).replace("opinion agreed", "opinion skipped: a one-line change"), {"fit": True}, []),
            "fit extends code it never names": (with_fit(GOOD).replace(FIT, "Fit: extends the backup job."), {"fit": True}, ["Fit names no code"]),
            "fit extends the code it also names": (with_fit(GOOD).replace("finds none.", "finds `check_body` none.").replace(FIT, "Fit: extends `check_body`."),
                                                    {"fit": True}, []),
            "a creates line with no fit reason": (with_fit(GOOD) + "\nCreates: skills/backlog/scripts/new_check.py\n", {"fit": True}, ["Fit reason for a Creates line"]),
            "a creates line with its reason": ((with_fit(GOOD) + "\nCreates: skills/backlog/scripts/new_check.py\n")
                                                .replace(FIT, "Fit: a new script, because no existing file fits the check."), {"fit": True}, []),
            "a replacing fit with no deletes line": (with_fit(GOOD).replace(FIT, "Fit: replaces the old status table with one view."), {"fit": True}, ["Deletes line"]),
            "a replacing fit that says what goes": (with_fit(GOOD).replace(FIT, "Fit: replaces the old status table with one view.")
                                                     + "\nDeletes: the old status table and its reader.\n", {"fit": True}, []),
            "a replacing fit that says nothing, because": (with_fit(GOOD).replace(FIT, "Fit: replaces nothing: one new script."), {"fit": True}, []),
            "no repeatable line": (FULL.replace("Repeatable: yes, every nightly job can use this alert.\n", ""), {"new": True}, ["Repeatable line"]),
            "a bare repeatable answer": (FULL.replace("Repeatable: yes, every nightly job can use this alert.\n", "Repeatable: yes\n"), {"new": True}, ["Repeatable line"]),
            "an epic needs no repeatable line": (body("epic-good.body"), {"new": True}, []),
            "no left out line": (re.sub(r"^Left out:.*\n", "", FULL, flags=re.M), {"new": True}, ["Left out line"]),
            "a bare left out answer": (re.sub(r"^Left out:.*\n", "", FULL, flags=re.M) + "\nLeft out: none.\n", {"new": True}, ["Left out line"]),
            "without --new a missing left out line is not reported": (re.sub(r"^Left out:.*\n", "", GOOD, flags=re.M), {}, []),
            "a removes tests entry with no file": (GOOD.replace("Files area: skills/backlog/scripts/check_story_format.py",
                                                                 "Removes tests: test_a_thing\nFiles area: tests/test_x.py"),
                                                    {}, ['Removes tests entry "test_a_thing" has no file']),
            "a do bullet that deletes a test with no removes line": (GOOD + tail, {}, ["Removes tests line for the tests the Do list deletes"]),
            "a do bullet that deletes a test, declared": (GOOD.replace("Files area: skills/backlog/scripts/check_story_format.py",
                                                                        "Removes tests: tests/test_a.py::test_old_thing\nFiles area: tests/test_a.py") + tail, {}, []),
            "a do bullet that deletes non-test code needs no removes line": (
                GOOD + "\n**Do**\n- Delete the unused helper `_make_row` and the import of `os`.\n", {}, []),
            "a do bullet that cuts an assertion with no removes-assertions line": (GOOD + cut, {}, ["Removes assertions line for the assertions the Do list cuts"]),
            "a do bullet that cuts an assertion, declared": (GOOD.replace("Files area: skills/backlog/scripts/check_story_format.py",
                                                                          "Removes assertions: tests/test_a.py::test_a_thing\nFiles area: tests/test_a.py") + cut, {}, []),
        }
        for name, (text, flags, expect) in rows.items():
            with self.subTest(name):
                self.assertEqual(expect, parts_of(text, **flags))

    def test_scenario_kind_and_value_checks(self):
        self.assertTrue(any("lacks Then" in p for p in parts_of(body("story-incomplete-scenario.body"))))
        swapped = GOOD.replace("Given the nightly backup job ran and exited with an error", "When X").replace("When the job finishes", "Given Y", 1)
        self.assertTrue(any("out of order" in p for p, _ in sf.check_body(swapped)))
        found = parts_of(body("story-bad-values.body"))
        self.assertEqual(2, len(found))
        self.assertTrue(found[0].startswith("Priority") and found[1].startswith("Size"))
        self.assertTrue(any("checked as a story" in p for p in parts_of(body("epic-good.body"), kind="story")))
        self.assertNotIn("Existing coverage checked line", parts_of(body("epic-good.body")))
        self.assertTrue(any("placeholder" in p for p in parts_of(GOOD + "\nSee <the plan>")))


class LineNumbers(unittest.TestCase):
    def test_flagged_only_when_asked_and_not_pasted_inside_a_fence(self):
        """Intake's scan of older stories and the generated bodies use the library default, so an old body naming a line is not queued."""
        ref = GOOD + "\nThe call at scripts/hooks/status_hint.py:84 files the story.\n"
        prose = GOOD + "\nSee line 84 of the hook.\n"
        pasted = GOOD + "\nPasted error:\n\n```\nFile \"x.py\", line 84, in run\n```\n"
        for text, flags, flagged in ((ref, {"line_numbers": True}, True), (prose, {"line_numbers": True}, True),
                                     (prose, {}, False), (pasted, {"line_numbers": True}, False)):
            with self.subTest(flags=flags, flagged=flagged):
                self.assertEqual(flagged, any(p.startswith("Line number") for p in parts_of(text, **flags)))


class FilesAreaFolders(unittest.TestCase):
    def test_a_files_area_that_names_a_folder_is_rejected_and_a_file_is_not(self):
        """#1077: a folder in the Files area holds every other story back, so filing names it; a file list passes."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "scripts" / "lib").mkdir(parents=True)
            (root / "scripts" / "olivercode").write_text("#!/bin/sh\n")
            swap = lambda area: GOOD.replace("Files area: skills/backlog/scripts/check_story_format.py", f"Files area: {area}")  # noqa: E731
            self.assertIn("Files area names the folder scripts/lib", [p for p, _ in sf.check_body(swap("scripts/lib, scripts/olivercode"), root=root)])
            self.assertIn("Files area names the folder docs/", [p for p, _ in sf.check_body(swap("docs/"), root=root)])
            self.assertEqual([], sf.check_body(swap("scripts/olivercode, scripts/lib/intake.py"), root=root))


class Overlap(unittest.TestCase):
    """overlap_problems: a shared Files area path holds two stories to one, unless the coverage line already names the other."""

    def test_a_shared_path_is_named_unless_the_coverage_line_already_does(self):
        text = GOOD.replace("skills/backlog/scripts/check_story_format.py", "scripts/lib/cmd_status.py")
        stories = {412: {"title": "Show the status of a run", "body": "Files area: scripts/lib/cmd_status.py, docs/a.md"}}
        [(part, fix)] = sf.overlap_problems(text, stories)
        self.assertEqual('Open story #412 "Show the status of a run" touches the same files', part)
        self.assertIn("add the new scenarios to #412", fix)
        named = text.replace("Existing coverage checked: a search of the repo for this behavior finds none.",
                             "Existing coverage checked: #412 shows the status; this adds the exit code, so it is separate.")
        self.assertEqual([], sf.overlap_problems(named, stories))

    def test_a_folder_holds_every_file_inside_it_and_an_unrelated_file_does_not(self):
        text = "Files area: scripts/lib/cmd_status.py\n"
        self.assertEqual(1, len(sf.overlap_problems(text, {5: {"title": "Folder", "body": "Files area: scripts/lib/"}})))
        self.assertEqual([], sf.overlap_problems(text, {6: {"title": "Other", "body": "Files area: scripts/lib/cmd_groom.py"}}))

    def test_a_rewrite_of_an_open_story_is_not_an_overlap_with_itself(self):
        text = with_fit(GOOD)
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


class OpenStoriesRead(unittest.TestCase):
    def test_a_failed_read_raises_and_offline_is_the_one_flag_that_skips_it(self):
        """sf.open_stories raises on a failed read, main turns that into a missing Overlap check, and --offline skips the read."""
        issues = {7: {"number": 7, "title": "Word", "body": "Files area: a.py", "labels": []}}
        with mock.patch.object(backlog_setup, "origin_owner_name", return_value=("acme", "widget")), \
                mock.patch.object(intake, "open_stories", return_value=issues) as read:
            self.assertEqual({7: "Word"}, {n: o["title"] for n, o in sf.open_stories(".").items()})
            read.assert_called_once_with("acme/widget")
        with mock.patch.object(backlog_setup, "origin_owner_name", return_value=("acme", "widget")), \
                mock.patch.object(intake, "open_stories", side_effect=RuntimeError("GitHub is held")):
            with self.assertRaises(RuntimeError):
                sf.open_stories(".")
        path = GOOD_PATH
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

    def test_config_names_the_repo_the_story_changes(self):
        """#2397: --config names the repo and its checkout, so a read uses that root and slug."""
        path = GOOD_PATH
        with tempfile.TemporaryDirectory() as tmp:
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


class ChangePlan(unittest.TestCase):
    """A new story's plan names code that is there, read from the repo, with its tests decided."""

    ROOT = HERE.parents[2]
    FILE = "skills/backlog/scripts/check_story_format.py"

    def parts(self, *lines):
        return [p for p, _ in sf.plan_problems("\n".join(lines), self.ROOT)]

    def test_each_plan_problem_is_named(self):
        tests = "Tests: add test_story_format.py, one case"
        rows = {
            "no plan at all": (("Look into the checker.",), ["Change line", "Tests line"]),
            "a change that exists passes": ((f"Change: edit {self.FILE}::main, one check", tests), []),
            "a change naming code that is not there": ((f"Change: edit {self.FILE}::no_such_name, one check", tests), [f"Change: edit {self.FILE}"]),
            "new on a file that already exists": ((f"Change: new {self.FILE}::main, one check", tests), [f"Change: new {self.FILE}"]),
            "a repair with no reproduced line": ((f"Change: repair {self.FILE}::main, one check", tests), ["Reproduced line"]),
            "a repair with its reproduced line": ((f"Change: repair {self.FILE}::main, one check", tests,
                                                   "Reproduced: `python3 check_story_format.py` printed only coverage complaints"), []),
        }
        for name, (lines, expect) in rows.items():
            with self.subTest(name):
                self.assertEqual(expect, self.parts(*lines))


class NamesAnotherRepo(unittest.TestCase):
    def test_a_story_may_name_its_own_repo_and_no_other(self):
        text = "Fix\nSee OliverCode here\n"
        with mock.patch("lib.repo_name_guard.fleet_names", return_value=[]):
            (part, why), = sf.name_problems(text, "o/widget", None)
            self.assertIn("another repo", why)
            self.assertEqual(sf.name_problems(text, "o/OliverCode", None), [])


class FloorLine(unittest.TestCase):
    """A new shrink story states its floor against the owner's 60% target; a story that adds or fixes behavior needs none."""

    def shrink(self):
        return body("story-good.body").replace("a failed nightly backup to message me the same day", "the dead code to be removed")

    def test_a_new_shrink_story_without_a_floor_line_is_refused_and_a_floor_line_passes(self):
        self.assertIn("Floor line", parts_of(self.shrink(), new=True))
        floor = "Floor: 3,525 lines now. The target is 60% fewer, 1,410 lines. The floor is 2,100 lines, because each kept test guards a refusal."
        self.assertNotIn("Floor line", parts_of(self.shrink() + f"\n{floor}\n", new=True))
        for line in ("Floor: 3,525 lines now.", "Floor: 3,525 lines now, 60% fewer, floor 2,100.", "Floor: the floor is 2,100 lines, because x"):
            self.assertIn("Floor line", parts_of(self.shrink() + f"\n{line}\n", new=True), line)

    def test_a_title_that_shrinks_code_needs_the_line_and_a_story_that_adds_behavior_does_not(self):
        self.assertIn("Floor line", parts_of(body("story-good.body"), new=True, title="Remove the stale docs"))
        self.assertNotIn("Floor line", parts_of(body("story-good.body"), new=True, title="Show the status"))
