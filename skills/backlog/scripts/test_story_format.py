"""Test the story format checker against saved bodies. No network and no gh.
Run: python3 -m unittest discover -p "test_*.py"   (from this folder)
"""
import contextlib
import io
import json
import re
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


GOOD = body("story-good.body")
GOOD_PATH = str(HERE / "fixtures" / "story-good.body")
ROOT = HERE.parents[2]  # the repo root, where a new story's named checks run
# the complete fixture, with a Fit line, a second-opinion result and a Repeatable line, so every flag passes at once
FULL = with_fit(GOOD) + "\nRepeatable: yes, every nightly job can use this alert.\n"
# a Discovery brief's parts, shared by the rows below and the DiscoveryBrief tests that need the complete brief
DISCOVERY_CREATES = "\nCreates: skills/backlog/scripts/new_check.py\n"
DISCOVERY_BRIEF = "\nDiscovery: a search of the repo and the closed stories for an existing measure check.\n"
DISCOVERY_MEASURE = "\nMeasure: stories with a real measure line, from the closed-story sample, over 30 days, target every one.\n"
DISCOVERY_OPTIONS = ("\nOptions considered: checking line count alone, versus checking the brief's own substance; substance was "
                      "picked because a count can be gamed.\n")
DISCOVERY_CANDIDATES = "\nExisting candidates: skills/backlog/scripts/check_story_format.py, skills/backlog/references/story-template.md.\n"
DISCOVERY_COMPLETE = FULL + DISCOVERY_CREATES + DISCOVERY_BRIEF + DISCOVERY_MEASURE + DISCOVERY_OPTIONS + DISCOVERY_CANDIDATES


class CheckBody(unittest.TestCase):
    """Each row breaks one part check_body must still name, with the flag that requires it."""

    def test_the_complete_fixture_passes_every_flag(self):
        self.assertEqual([], parts_of(FULL, files=True, fit=True, new=True))

    def test_each_missing_or_malformed_part_is_named(self):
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
            "a document change names no check": (FULL.replace("Files area: skills/backlog/scripts/check_story_format.py", "Files area: docs/RULES.md"), {"new": True}, ["Named check for a document change"]),
            "a document change names a grep": (FULL.replace("Files area: skills/backlog/scripts/check_story_format.py", "Files area: docs/RULES.md")
                                               .replace("Then no message is sent", "Then `grep -c old docs/RULES.md` finds no match"), {"new": True}, []),
            "no left out line": (re.sub(r"^Left out:.*\n", "", FULL, flags=re.M), {"new": True}, ["Left out line"]),
            "a bare left out answer": (re.sub(r"^Left out:.*\n", "", FULL, flags=re.M) + "\nLeft out: none.\n", {"new": True}, ["Left out line"]),
            "without --new a missing left out line is not reported": (re.sub(r"^Left out:.*\n", "", GOOD, flags=re.M), {}, []),
            "size L with no unsplittable line": (GOOD.replace("Size: S", "Size: L"), {}, ["Size L with no Unsplittable line"]),
            "size XL with no unsplittable line": (GOOD.replace("Size: S", "Size: XL"), {}, ["Size XL with no Unsplittable line"]),
            "size L with its unsplittable line": (GOOD.replace("Size: S", "Size: L")
                                                   + "\nUnsplittable: one migration that cannot run half-done.\n", {}, []),
            "size M needs no unsplittable line": (GOOD.replace("Size: S", "Size: M"), {}, []),
            "an epic may hold Size L with no unsplittable line": (body("epic-good.body").replace("Size: M", "Size: L"), {}, []),
            "a named check that cannot run": (FULL.replace("Then no message is sent", "Then `git grep -c` prints 2"), {"new": True, "root": ROOT},
                                              ["Named check `git grep -c` does not run"]),
            "a count check with no stated value": (FULL.replace("Then no message is sent", "Then `grep -c old docs/RULES.md` lower than 98 by the number removed"),
                                                   {"new": True}, ["Count check `grep -c old docs/RULES.md` has no fixed answer"]),
            "a search with no stated result": (FULL.replace("Then no message is sent", "Then `grep old docs/RULES.md` shows it is gone"), {"new": True},
                                               ["Count check `grep old docs/RULES.md` has no fixed answer"]),
            "a long analysis in a then line": (FULL.replace("Then no message is sent", "Then overlap.py lists no pair"), {"new": True},
                                               ["Long analysis in a Change, When or Then line"]),
            "a change that edits overlap.py passes": (FULL + "Change: edit skills/audit/scripts/overlap.py::main, one fix\n", {"new": True}, []),
            "a Then line runs validate.sh": (FULL.replace("Then no message is sent", "Then `bash scripts/validate.sh` passes"), {"new": True},
                                             ['Whole-suite run in "Then `bash scripts/validate.sh` passes"']),
            "a Then line asks for the full suite": (FULL.replace("Then no message is sent", "Then the full test suite passes"), {"new": True},
                                                    ['Whole-suite run in "Then the full test suite passes"']),
            "a Then line runs a narrowed smoke test": (FULL.replace("Then no message is sent", "Then `python3 scripts/lib/smoke_runner.py . test_story_format.py` passes"),
                                                       {"new": True}, []),
            "a Change line edits validate.sh": (FULL + "Change: edit `scripts/validate.sh`, so it runs the new check\n", {"new": True}, []),
            "the measure is complete": (DISCOVERY_COMPLETE, {"new": True}, []),
            "a read-kind story with no measure": (FULL + DISCOVERY_CREATES + DISCOVERY_BRIEF + DISCOVERY_OPTIONS + DISCOVERY_CANDIDATES,
                                                   {"new": True}, ["Measure line"]),
            "an epic with no goal measure": (re.sub(r"^Measure:.*\n\n?", "", body("epic-good.body"), flags=re.M), {"new": True}, ["Measure line"]),
            "a new file with no candidates examined": (FULL + DISCOVERY_CREATES + DISCOVERY_BRIEF + DISCOVERY_MEASURE + DISCOVERY_OPTIONS,
                                                        {"new": True}, ["Existing candidates line"]),
        }
        for name, (text, flags, expect) in rows.items():
            with self.subTest(name):
                self.assertEqual(expect, parts_of(text, **flags))

    def test_a_named_check_that_cannot_run_prints_its_error_and_a_well_formed_count_passes(self):
        """A new story's named check that errors prints its output, and a count check that runs in the repo and states its value passes."""
        bad = FULL.replace("Then no message is sent", "Then `git grep -c` prints 2")
        [fix] = [f for p, f in sf.check_body(bad, new=True, root=ROOT) if p.startswith("Named check")]
        self.assertIn("no pattern given", fix)
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "tests").mkdir()
            (Path(tmp) / "tests" / "test_x.py").write_text("def a():\n    pass\ndef b():\n    pass\n", encoding="utf-8")
            good = FULL.replace("Then no message is sent", r'Then `grep -c -E "def (a|b)\(" tests/test_x.py` prints 2')
            self.assertEqual([], parts_of(good, new=True, root=Path(tmp)))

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

        def read_problems(hooks, headless, named):  # the role read: only an interactive chat with the hooks needs one
            with mock.patch.object(sf.claude_settings, "missing", return_value=[] if hooks else ["pretool_guard.py"]), \
                    mock.patch.object(sf.failure_log, "headless", return_value=headless), mock.patch.object(sf, "read_names", return_value=named):
                return sf.read_problems("Add a flag")
        [(part, fix)] = read_problems(True, False, False)
        self.assertIn('read-roles agent with a brief naming "Add a flag"', fix)
        self.assertEqual([], read_problems(True, False, True))  # the read ran
        self.assertEqual([], read_problems(True, True, False))  # a drain or audit session
        self.assertEqual([], read_problems(False, False, False))  # a clone without the hooks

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
    TESTS_LINE = "Tests: add test_story_format.py, one case"

    def parts(self, *lines):
        return [p for p, _ in sf.plan_problems("\n".join(lines), self.ROOT)]

    def setup_spaced_path(self):
        """Create a temporary directory with a spaced folder and file, return root."""
        tmp = tempfile.TemporaryDirectory()
        root = Path(tmp.name)
        spaced_dir = root / "docs" / "My Folder"
        spaced_dir.mkdir(parents=True)
        spaced_file = spaced_dir / "script.py"
        spaced_file.write_text("def run():\n    pass\n", encoding="utf-8")
        return tmp

    def test_each_plan_problem_is_named(self):
        tests = "Tests: add test_story_format.py, one case"
        repair, repro = f"Change: repair {self.FILE}::main, one check", "Reproduced: `python3 check_story_format.py` printed only coverage complaints"
        rows = {
            "no plan at all": (("Look into the checker.",), ["Change line", "Tests line"]),
            "a change that exists passes": ((f"Change: edit {self.FILE}::main, one check", tests), []),
            "a change naming code that is not there": ((f"Change: edit {self.FILE}::no_such_name, one check", tests), [f"Change: edit {self.FILE}"]),
            "new on a file that already exists": ((f"Change: new {self.FILE}::main, one check", tests), [f"Change: new {self.FILE}"]),
            "a repair with no reproduced line": ((repair, tests), ["Reproduced line", "Repairs line"]),
            "a repair with its reproduced line and no repairs line": ((repair, tests, repro), ["Repairs line"]),
            "a repair with its reproduced and repairs lines": ((repair, tests, repro, "Repairs: #3001"), []),
            "a repair that names no story it found the fault in": ((repair, tests, repro,
                                                                    "Repairs: none found, because no commit changed the line"), []),
            "a mention of a story in Blocked by is no repairs line": ((repair, tests, repro, "Blocked by: #3001"), ["Repairs line"]),
        }
        for name, (lines, expect) in rows.items():
            with self.subTest(name), mock.patch.object(sf, "recent_repairs", return_value=[]):
                self.assertEqual(expect, self.parts(*lines))

    def test_a_third_repair_of_one_function_is_a_rewrite(self):
        """A function repaired twice in 30 days is refused a repair, unless the story rewrites the job or is an urgent P0 naming the rewrite."""
        change = (f"Change: repair {self.FILE}::main, one check", self.TESTS_LINE, "Reproduced: `python3 x.py` printed a wrong line", "Repairs: #3001")
        rows = {
            "a third repair": ((), ["Change: repair " + self.FILE + "::main"], ["Fix a", "Fix b"]),
            "a first repair": ((), [], []),
            "a second repair": ((), [], ["Fix a"]),
            "a rewrite of the job": (("Rewrite: the whole job",), [], ["Fix a", "Fix b"]),
            "a P0 with its Temporary line": (("Priority: P0. Size: S. Work type: Story.", "Temporary: guard the call, until #3000"), [], ["Fix a", "Fix b"]),
            "a P0 with no Temporary line": (("Priority: P0. Size: S. Work type: Story.",), ["Change: repair " + self.FILE + "::main"], ["Fix a", "Fix b"]),
        }
        for name, (extra, expect, history) in rows.items():
            with self.subTest(name), mock.patch.object(sf, "recent_repairs", return_value=history):
                self.assertEqual(expect, self.parts(*change, *extra))

    def test_only_repair_commits_count(self):
        """Commits that added a feature do not make a function a repeat repair."""
        log = "Add a check\nFix the wrong refusal\nThe gate no longer drops a line\nRemove the old reader\n"
        with mock.patch.object(sf.gitfiles, "out", return_value=log):
            self.assertEqual(["Fix the wrong refusal", "The gate no longer drops a line"], sf.recent_repairs(self.ROOT, self.FILE, "main"))

    def test_files_area_new_files_require_creates_line(self):
        """A Files area entry that is not in the repo must be named on a Creates line."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "existing_file.py").write_text("pass")
            problems = [p for p, _ in sf.plan_problems(
                f"Change: new skills/backlog/scripts/new_file.py::main, what changes\n"
                f"Files area: existing_file.py, new_file.py\n{self.TESTS_LINE}", root)]
            self.assertTrue(any("new_file.py which is not in the repo" in p for p in problems))

    def test_files_area_new_files_pass_with_creates_line(self):
        """A Files area entry named on a Creates line passes even if it is not in the repo."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "existing_file.py").write_text("pass")
            problems = [p for p, _ in sf.plan_problems(
                f"Change: new skills/backlog/scripts/new_file.py::main, what changes\n"
                f"Files area: existing_file.py, new_file.py\n"
                f"Creates: new_file.py\n"
                f"{self.TESTS_LINE}", root)]
            self.assertFalse(any("new_file.py which is not in the repo" in p for p in problems))

    def test_backticked_path_with_spaces_passes(self):
        """A backticked path with spaces in Change line is read as one path."""
        tmp = self.setup_spaced_path()
        try:
            root = Path(tmp.name)
            problems = [p for p, _ in sf.plan_problems(
                f"Change: edit `docs/My Folder/script.py`::run, what changes\n{self.TESTS_LINE}", root)]
            self.assertEqual([], problems)
        finally:
            tmp.cleanup()

    def test_backticked_path_with_spaces_not_found(self):
        """A backticked path with spaces that is not in the repo is named."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            problems = [p for p, _ in sf.plan_problems(
                f"Change: edit `docs/My Folder/script.py`::run, what changes\n{self.TESTS_LINE}", root)]
            self.assertTrue(any("Change: edit docs/My Folder/script.py" in p for p in problems))

    def test_backticked_path_without_function(self):
        """A backticked path with spaces and no function name is handled."""
        tmp = self.setup_spaced_path()
        try:
            root = Path(tmp.name)
            problems = [p for p, _ in sf.plan_problems(
                f"Change: edit `docs/My Folder/script.py`, what changes\n{self.TESTS_LINE}", root)]
            self.assertEqual([], problems)
        finally:
            tmp.cleanup()


class NoTestsPolicy(unittest.TestCase):
    """A repo whose policy sets `tests.allow` refuses a `Tests: add` or `Tests: new` line naming any other file (#2946)."""

    def root(self, allow):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        path = root / ".olivercode" / "policy.json"
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({"tests": {"allow": allow}}), encoding="utf-8")
        return root

    def test_a_disallowed_file_is_refused_and_the_allowed_one_passes(self):
        allowed = "skills/outreach/scripts/test_send_gate.py"
        root = self.root([allowed])
        self.assertEqual(["Tests line names a file outside tests.allow"],
                          [p for p, _ in sf.no_tests_problems(f"Tests: add tests/test_other.py, a case", root)])
        self.assertEqual([], sf.no_tests_problems(f"Tests: add {allowed}, a case", root))
        self.assertEqual([], sf.no_tests_problems(f"Tests: change {allowed}, a case", root))

    def test_a_repo_with_no_tests_setting_is_unchanged(self):
        root = self.root([])
        (root / ".olivercode" / "policy.json").write_text(json.dumps({}), encoding="utf-8")
        self.assertEqual([], sf.no_tests_problems("Tests: add tests/test_other.py, a case", root))


class NamesAnotherRepo(unittest.TestCase):
    def test_a_story_may_name_its_own_repo_and_no_other(self):
        text = "Fix\nSee OliverCode here\n"
        with mock.patch("lib.repo_name_guard.fleet_names", return_value=[]):
            (part, why), = sf.name_problems(text, "o/widget", None)
            self.assertIn("another repo", why)
            self.assertEqual(sf.name_problems(text, "o/OliverCode", None), [])




class HomeAndOrder(unittest.TestCase):
    MAP = "| Job | What | Places | Guarded by |\n|---|---|---|---|\n| Story format | Checks stories | skills/a.py, skills/b.py | tests/t.py |\n"

    def test_a_mapped_repo_needs_a_home_line_and_an_unmapped_one_is_not_asked(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "docs").mkdir()
            (Path(tmp) / "docs" / "SYSTEM-MAP.md").write_text(self.MAP, encoding="utf-8")
            rows = {"": ["Home line"], "Home: Story format.": ["Home line"], "Home: Billing, skills/a.py.": ["Home line"],
                    "Home: Story format, skills/a.py.": [], "Home: new job, because no job checks it.": [], "Home: new job": ["Home line"]}
            for line, parts in rows.items():
                self.assertEqual(parts, [p for p, _ in sf.home_problems(GOOD + line, tmp)], line)
            self.assertEqual("Home: Story format, skills/a.py.", sf.home_for("skills/a.py", tmp))
            self.assertIn("new job", sf.home_for("skills/z.py", tmp))
        with tempfile.TemporaryDirectory() as bare:
            self.assertEqual([], sf.home_problems(GOOD, bare))
            self.assertEqual("", sf.home_for("skills/a.py", bare))

    def test_a_story_on_an_open_redesign_stage_waits_for_it_or_says_why(self):
        stories = {5: {"title": "Redesign the check", "body": "Work type: Epic."},
                   6: {"title": "Stage 1", "body": "Epic: #5\nFiles area: skills/backlog/scripts/check_story_format.py"}}
        self.assertEqual(["Open redesign stage #6 \"Stage 1\" touches the same files"], [p for p, _ in sf.order_problems(GOOD, stories)])
        self.assertEqual([], sf.order_problems(GOOD.replace("Blocked by: none.", "Blocked by: #6."), stories))
        self.assertEqual([], sf.order_problems(GOOD + "Builds first: the stage only renames a flag.\n", stories))
        self.assertEqual([], sf.order_problems(GOOD, {6: {**stories[6], "body": "Epic: #9\nFiles area: skills/backlog/scripts/check_story_format.py"}}))


class DiscoveryBrief(unittest.TestCase):
    """discovery_problems: a story that needs the read names its trigger, and once a Discovery line is there, its
    Measure, Options considered, Existing candidates, cited files and open questions carry real substance (#3368)."""

    def test_the_role_read_is_asked_only_of_a_story_that_needs_discovery(self):
        """A small story is filed with no brief; a size of M is refused until a read names its title (#3706)."""
        def new_filing(body):
            with mock.patch.object(sf, "read_problems", return_value=[("Role read", "start the read-roles agent")]), \
                    mock.patch("sys.stdin", io.StringIO(body)):
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    code = sf.main(["-", "--new", "--offline"])
            return code, out.getvalue()
        self.assertNotIn("Role read", new_filing(FULL)[1])
        large_code, large_out = new_filing(FULL.replace("Size: S", "Size: M"))
        self.assertEqual(1, large_code)
        self.assertIn("MISSING Role read.", large_out)

    ROOT = HERE.parents[2]

    def test_a_story_that_needs_the_read_has_none(self):
        """A Creates line, a size of M or more or an epic work type each trigger the read, and the refusal names it."""
        [fix] = [f for p, f in sf.check_body(FULL + DISCOVERY_CREATES, new=True) if p == "Discovery line"]
        self.assertIn("a Creates line", fix)
        [fix] = [f for p, f in sf.check_body(FULL.replace("Size: S", "Size: M"), new=True) if p == "Discovery line"]
        self.assertIn("a size of M", fix)
        as_epic = FULL.replace("Work type: Story", "Work type: Epic").replace("Size: S", "Size: XS")  # isolate the epic trigger from size
        [fix] = [f for p, f in sf.check_body(as_epic, new=True) if p == "Discovery line"]
        self.assertIn("an epic work type", fix)
        def screen_parts(text, files):  # a story names its drawing, parts and controls only where a mockup folder is tracked
            with tempfile.TemporaryDirectory() as tmp:
                _support.scratch_repo(tmp, files=files)
                return [p for p in parts_of(text, new=True, root=Path(tmp)) if p.split()[0] in ("Screens", "Parts", "Controls", "Scenario")]
        drawn, lines = {"mockups/home.png": "x"}, "\nScreens: mockups/home.png\nParts: header\nControls: Open button opens the list\n"
        self.assertEqual(["Screens line", "Parts line", "Controls line"], screen_parts(FULL, drawn))
        self.assertEqual([], screen_parts(FULL + "\nScreens: none, because no screen\nParts: none, because none\nControls: none, because none\n", drawn))
        self.assertEqual([], screen_parts(FULL + lines, drawn))
        self.assertEqual(["Screens drawing mockups/home.png is not a file in the repo"], screen_parts(FULL + lines, {"mockups/other.png": "x"}))
        self.assertEqual(["Parts line", "Controls line"], screen_parts(FULL + "\nScreens: mockups/home.png\n", drawn))
        saves = FULL + lines.replace("opens the list", "saves the name")
        self.assertEqual(["Scenario for a control that saves"], screen_parts(saves, drawn))
        reads = saves.replace("Then no message is sent", "Then no message is sent\n    And the owner opens the app again and reads the saved name")
        self.assertEqual([], screen_parts(reads, drawn))
        self.assertEqual([], screen_parts(FULL, {"docs/a.md": "x"}))
        self.assertEqual(1, len(re.findall(r"^Screens: ", (HERE.parent / "references" / "story-template.md").read_text(encoding="utf-8"), re.M)))

    def test_a_repair_of_a_recently_repaired_function_triggers_the_read(self):
        change = "\nChange: repair skills/backlog/scripts/check_story_format.py::check_body, one fix\n"
        with mock.patch.object(sf, "recent_repairs", return_value=["Fix the gate"]):
            [fix] = [f for p, f in sf.check_body(FULL + change, new=True, root=self.ROOT) if p == "Discovery line"]
        self.assertIn("a repair of check_body", fix)

    def test_an_open_question_with_no_search_or_no_recommendation(self):
        bare = DISCOVERY_COMPLETE + "\nOpen question: which window of days best fits the owner's cadence?\n"
        self.assertTrue(any(p.startswith("Open question") for p in parts_of(bare, new=True)))
        answered = DISCOVERY_COMPLETE + ("\nOpen question: which window fits best? Searched `docs/RULES.md` and the "
                                         "closed-story sample; recommend 30 days.\n")
        self.assertEqual([], parts_of(answered, new=True))

    def test_the_brief_cites_files_that_do_not_exist(self):
        missing = (FULL + DISCOVERY_CREATES + "\nDiscovery: a read of `skills/backlog/scripts/does_not_exist.py` for the "
                   "current check.\n" + DISCOVERY_MEASURE + DISCOVERY_OPTIONS + DISCOVERY_CANDIDATES)
        self.assertTrue(any("does_not_exist.py which is not in the repo" in p for p in parts_of(missing, new=True, root=self.ROOT)))
        real = missing.replace("does_not_exist.py", "check_story_format.py")
        self.assertFalse(any("which is not in the repo" in p for p in parts_of(real, new=True, root=self.ROOT)))
