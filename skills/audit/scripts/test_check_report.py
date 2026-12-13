import io
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "tests"))
from _support import scratch_repo, temp_dir

import audit
import check_report

GOOD = """# Audit
## 1. What it is
A thing.
## 2. Map and history
Purpose: read files faster. Output: one report. Journeys: audit this, served by audit.py.
History: the first commits read every file by hand; findings.py now reads it in waves; scripts grew fastest;
due() was patched three times; cut.md's scan superseded leftovers.md's old-version check in place.
## 3. Goal
Smaller.
## 4. Size today
100 lines.
## 5. Findings
Autonomy and user flow: one card needs a mouse, which blocks keyboard users. Next: make every card reachable by keyboard.
Self-containment: nothing found in batch 1, so no fix is needed for this lens.
Accuracy: one comment is stale and misleads the next reader. Next: correct it with the change in #25.
One home per concept: two copies of one rule drift apart. Next: keep one copy and point to it, in #25.
Over-engineering and unused parts: one file is dead. Next: delete it in #24.
Cost in use: a whole file is read on each call. Next: read only the section needed, in #29.
Voice: contrast framing appears in one reply. Next: rewrite it per the voice rules, in #28.
Documentation coverage: two scripts have no docs. Next: document them in #27.
Functionality gaps: nothing found in batch 1, so no story is needed for this lens.
Portability and sharing: a personal email sits in history. Next: remove it, in #30.
Test necessity: three tests duplicate one another. Next: cut the duplicates in #24.
Design: nothing found in batch 1, so no fix is needed for this lens.
Leftovers: nothing found in batch 1, so no fix is needed for this lens.
Script candidates: nothing found in batch 1, so no fix is needed for this lens.
| Lens | Finding | Issue |
|---|---|---|
| Autonomy and user flow | cards need a mouse | #26 |
| Self-containment | Checked, nothing found in batch 1 | |
| Accuracy | stale comment | #25 |
| One home per concept | two copies | #25 |
| Unused parts | dead file | #24 |
| Cost in use | whole file read | #29 |
| Voice | contrast framing | #28 |
| Design | Checked, nothing found in batch 1 | |
| Documentation coverage | two scripts undocumented | #27 |
| Functionality gaps | Checked, nothing found in batch 1 | |
| Portability and sharing | personal email in history | #30 |
| Test necessity | three duplicates | #24 |
| Leftovers | Checked, nothing found in batch 1 | |
| Script candidates | Checked, nothing found in batch 1 | |
## 6. Target design
**Removed**
- old scanner: a duplicate of sweep.py. Evidence: no caller outside its own tests. Loses: nothing, it was
  never wired in. Replaced by: sweep.py, in #24

| Module | Label | Notes |
|---|---|---|
| old scanner | Delete | dead |
| audit script | Keep | still called |
## 7. Cuts and simplifications
| Cut | Lines | Issue |
|---|---|---|
| audit script | 39 | #24 |
Ceiling: 39 lines, 12% of the repo.
## 8. Outcomes
Smaller.
## 9. Added to the board
| Story | Title | Why |
|---|---|---|
| #23 | epic | The audit found waste |
| #24 | cut | Dead files cost reads |
## 10. Read and unknown
Read all files. Not checked: screen widths.
## 11. Coverage
- Stale comment: #25
## 12. Engine parts to cut or merge
| Part | Issue |
|---|---|
| audit script | #24 |
"""
# The same report with a ### heading before each lens's opening sentence under Findings.
HEADED_FINDINGS, RECAP = GOOD.split("## 6.")
HEADED = re.sub(r"(?m)^([^\n|#:]+): ", r"### \1\n\1: ", HEADED_FINDINGS) + "## 6." + RECAP


def problems(text):
    return check_report.check(text)


class ReportCheckTest(unittest.TestCase):
    def test_a_complete_report_passes(self):
        self.assertEqual(problems(GOOD), [])
        self.assertEqual(problems(HEADED), [])
        # A finding row that quotes "nothing found" in its text is a finding, so it needs no reader batch.
        self.assertEqual(problems(GOOD.replace("| Voice | contrast framing | #28 |", "| Voice | says nothing found when it found one | #28 |")), [])
        # Each lens in references/lenses.md has its own pattern here, so a renamed or added lens fails this test.
        headings = re.findall(r"^## \d+[a-z]?\. (.+)$",(Path(__file__).parent.parent / "references" / "lenses.md").read_text(), re.M)
        for heading in headings:
            self.assertTrue(any(re.search(rx, heading, re.I) for rx in check_report.LENSES.values()), heading)

    def test_each_gap_in_a_report_fails_with_its_reason(self):
        # A missing section or coverage, a finding with no issue, an unstated lens, silence about what
        # was not checked, and coverage that is not the last section.
        voice_opener = "Voice: contrast framing appears in one reply. Next: rewrite it per the voice rules, in #28.\n"
        for reason, report in (("missing section: goal", GOOD.replace("## 3. Goal\nSmaller.\n", "")),
                               ("coverage", GOOD.split("## 11. Coverage")[0]),
                               ("no issue number", GOOD.replace("| #25 |\n| One", "|  |\n| One")),
                               ("lens: voice", GOOD.replace("| Voice | contrast framing | #28 |\n", "")),
                               ("lens has no opening sentence: voice", GOOD.replace(voice_opener, "")),
                               ("lens has no opening sentence: voice", GOOD.replace(voice_opener, "").replace(
                                   "| Voice | contrast framing | #28 |\n", "| Voice | contrast framing | #28 |\n" + voice_opener)),
                               ("read and unknown", GOOD.replace("Not checked: screen widths.", "")),
                               ("not the last", GOOD + "## 13. Extra\ntext\n"),
                               ("no Why column", GOOD.replace(" | Why |", " | Note |")),
                               ("empty Why", GOOD.replace("| The audit found waste |", "|  |")),
                               ("no issue number", GOOD.replace("| #25 |\n| One", "| Dropped |\n| One")),
                               ("no issue number", GOOD.replace("| #25 |\n| One", "| Note, not filed |\n| One")),
                               ("no larger change", GOOD.replace("12%", "4%")),
                               ("no ceiling", GOOD.replace("12%", "many")),
                               ("engine parts", GOOD.split("## 12.")[0]),
                               ("clean lens has no reader batch: leftovers",
                                GOOD.replace("Leftovers | Checked, nothing found in batch 1",
                                             "Leftovers | Checked, nothing found")),
                               ("clean lens has no reader batch: design", GOOD.replace("Design: nothing found in batch 1,", "Design: nothing found,"))):
            with self.subTest(reason=reason):
                self.assertTrue(any(reason in p for p in problems(report)))

    def test_a_dropped_finding_and_a_trim_with_a_named_change_pass(self):
        self.assertEqual(problems(GOOD.replace("| #25 |\n| One", "| Dropped: a rewrite answers it |\n| One")), [])
        self.assertEqual(problems(GOOD.replace("12%", "4%").replace("Ceiling:", "Larger change: #31, ceiling:")), [])

    def test_a_flagged_test_area_needs_its_story_or_a_reason_to_stay(self):
        with mock.patch.object(check_report, "oversized_tests", return_value=["tests/test_big.py"]):
            self.assertTrue(check_report.cut_problems("12%", "r"))
            self.assertEqual(check_report.cut_problems("12%\ntests/test_big.py rewrite in #40", "r"), [])
            self.assertEqual(check_report.cut_problems("12%\ntests/test_big.py: tests stay, each guards a send", "r"), [])
        with mock.patch.object(check_report, "oversized_tests", side_effect=check_report.MeasureFailed("cut_measure.py failed")):
            self.assertTrue(any("cut_measure.py failed" in p for p in check_report.cut_problems("12%", "r")))

    def test_a_report_delivered_as_a_file_fails_and_stdin_passes(self):
        self.assertEqual(1, check_report.main(["check_report.py", "report.md"]))
        for report in (GOOD, HEADED):
            with mock.patch.object(sys, "stdin", io.StringIO(report)):
                self.assertEqual(0, check_report.main(["check_report.py", "-"]))

    def test_an_issue_number_at_the_start_of_a_line_is_not_a_heading(self):
        order, _ = check_report.sections(GOOD.replace("| Voice | contrast framing | #28 |", "#812 holds the voice fix\n| Voice | contrast framing | #28 |"))
        self.assertFalse(any(o.startswith("812") for o in order))

    def test_a_small_route_needs_only_a_findings_list(self):
        for route in ("plan", "docs", "changes"):
            with mock.patch.object(sys, "stdin", io.StringIO("- plan.md:4 step 2 names a missing file. Fix: add it\n")):
                self.assertEqual(0, check_report.main(["check_report.py", "-", "--route", route]))
        with mock.patch.object(sys, "stdin", io.StringIO("  \n")):
            self.assertEqual(1, check_report.main(["check_report.py", "-", "--route", "plan"]))
        with mock.patch.object(sys, "stdin", io.StringIO("- a finding\n")):
            self.assertEqual(1, check_report.main(["check_report.py", "-"]))

    def test_a_whole_target_report_with_no_map_history_or_target_design_section_fails(self):
        no_map = GOOD.replace(GOOD[GOOD.index("## 2. Map and history"):GOOD.index("## 3. Goal")], "")
        self.assertTrue(any("map and history" in p for p in problems(no_map)))
        no_design = GOOD.replace(GOOD[GOOD.index("## 6. Target design"):GOOD.index("## 7. Cuts")], "")
        self.assertTrue(any("target design" in p for p in problems(no_design)))

    def test_a_target_design_with_an_unlabeled_module_or_an_unexplained_delete_fails(self):
        unlabeled = GOOD.replace("| old scanner | Delete | dead |", "| old scanner | ??? | dead |")
        self.assertTrue(any("no single label" in p for p in problems(unlabeled)))
        self.assertFalse(any("no single label" in p for p in problems(GOOD.replace("| old scanner | Delete | dead |", "| old scanner | Delete | deleted, keeps nothing |"))))
        no_removed = GOOD.replace(
            GOOD[GOOD.index("**Removed**"):GOOD.index("| Module | Label | Notes |")], "")
        self.assertTrue(any("no Removed block" in p for p in problems(no_removed)))
        unnamed = GOOD.replace(
            "- old scanner: a duplicate of sweep.py. Evidence: no caller outside its own tests. Loses: nothing, it was\n"
            "  never wired in. Replaced by: sweep.py, in #24\n", "- helper-a: a stub. Evidence: unused. Loses: nothing. Replaced by: core\n")
        self.assertTrue(any("no Removed entry: old scanner" in p for p in problems(unnamed)))

    def test_a_whole_target_report_with_map_history_and_a_labeled_design_passes(self):
        self.assertEqual(problems(GOOD), [])

    def test_a_security_route_report_needs_neither_map_history_nor_target_design(self):
        no_map_design = GOOD.replace(GOOD[GOOD.index("## 2. Map and history"):GOOD.index("## 3. Goal")], "")
        no_map_design = no_map_design.replace(GOOD[GOOD.index("## 6. Target design"):GOOD.index("## 7. Cuts")], "")
        self.assertTrue(problems(no_map_design))  # the full route still needs them
        with mock.patch.object(sys, "stdin", io.StringIO(no_map_design)):
            self.assertEqual(0, check_report.main(["check_report.py", "-", "--route", "security"]))

    def test_a_complete_report_with_a_session_closes_its_open_audit(self):
        with tempfile.TemporaryDirectory() as home:
            with mock.patch.dict("os.environ", {"OLIVERCODE_HOME": home}):
                audit.open_audit("s1")
                with mock.patch.object(sys, "stdin", io.StringIO(GOOD)):
                    self.assertEqual(0, check_report.main(["check_report.py", "-", "--session", "s1"]))
                self.assertFalse(audit.is_open("s1"))

    def test_pending_files_fail_the_whole_repo_report_unless_a_stopped_audit_defers_them_without_a_full_coverage_claim(self):
        import audit_ledger
        root = scratch_repo(temp_dir(self), files={"a.py": "x = 1\n", "b.py": "y = 2\n"})
        audit_ledger.mark(root, ["a.py"])
        self.assertTrue(any("1 files (1 lines)" in p for p in check_report.unread(root)))
        self.assertEqual(check_report.unread(root, "Deferred: b.py, out of budget"), [])
        self.assertTrue(check_report.unread(root, "Deferred: c.py"))
        self.assertTrue(check_report.unread(root, "Deferred: b.py. Full coverage."))
        self.assertTrue(check_report.unread(root, "b.py was not read"))
        self.assertTrue(any("b.py" in p for p in check_report.unread(root, "Deferred: ab.py")))
        audit_ledger.mark(root, ["b.py"])
        self.assertEqual(check_report.unread(root), [])
